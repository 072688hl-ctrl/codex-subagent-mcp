"""Offline regression suite and opt-in live MCP stdio smoke test."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import queue
import secrets
import shlex
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
from datetime import timedelta
from pathlib import Path
from threading import Barrier, Thread, get_ident
from unittest.mock import AsyncMock, Mock, patch

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

try:
    import tomllib
except ModuleNotFoundError:
    import tomli as tomllib

SERVER_SCRIPT = Path(__file__).resolve().with_name("server.py")
TOOLS = (
    "codex_list_models", "codex_spawn", "codex_send", "codex_fork", "codex_review",
    "codex_poll", "codex_wait", "codex_cancel", "codex_list_subagents",
    "codex_get_subagent", "codex_delete_subagent",
    "codex_open_monitor", "codex_ui_snapshot", "codex_ui_subagent_detail",
    "codex_ui_resolve_file", "codex_ui_state", "codex_ui_rename_subagent",
)
PARENT_THREAD = "11a11111-1111-4111-8111-1111111111ab"
BRANCH_THREAD = "22222222-2222-4222-8222-222222222222"
LIVE_MODEL = os.environ.get("CODEX_SUBAGENT_LIVE_MODEL")
LIVE_TIMEOUT = 300

@contextmanager
def temporary_directory(prefix: str):
    root = Path(tempfile.gettempdir()).resolve()
    directory = root / f"{prefix}{secrets.token_hex(12)}"
    # Inherit the system temp ACL on Windows so restricted test processes can use it.
    directory.mkdir(mode=0o777 if os.name == "nt" else 0o700)
    try:
        yield directory
    finally:
        if directory.resolve() != directory:
            raise RuntimeError(f"Temporary directory moved outside its original path: {directory}")
        shutil.rmtree(directory)


def mcp_environment(**overrides: str) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith("CODEX_SUBAGENT_")}
    env.update(overrides)
    return env


async def block_execution(**_) -> None:
    await asyncio.Event().wait()


def byte_stream(data: bytes) -> asyncio.StreamReader:
    reader = asyncio.StreamReader(limit=64 * 1024)
    reader.feed_data(data)
    reader.feed_eof()
    return reader


class StdioPeer:
    """Raw, time-bounded JSON-RPC client for concurrent calls and cancellation notifications."""

    def __init__(self, env: dict[str, str]):
        self.proc = subprocess.Popen([sys.executable, "-u", "-B", str(SERVER_SCRIPT)], env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.responses = queue.Queue()
        self.reader = Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for line in self.proc.stdout:
            self.responses.put(json.loads(line))
        self.responses.put(None)

    def send(self, method, params=None, *, request_id=None):
        msg = {"jsonrpc": "2.0", "method": method, "params": params or {}}
        if request_id is not None:
            msg["id"] = request_id
        self.proc.stdin.write((json.dumps(msg) + "\n").encode())
        self.proc.stdin.flush()

    def call(self, request_id, name, **arguments):
        self.send("tools/call", {"name": name, "arguments": arguments}, request_id=request_id)

    def receive(self, timeout=10):
        msg = self.responses.get(timeout=timeout)
        if msg is None:
            raise AssertionError(self.proc.stderr.read().decode(errors="replace"))
        return msg

    def close(self):
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=8)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
            raise
        finally:
            self.reader.join(timeout=2)
            self.proc.stdout.close()
            self.proc.stderr.close()


class OfflineRegression(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        contexts = ExitStack()
        cls.addClassCleanup(contexts.close)
        cls.temp = contexts.enter_context(temporary_directory("codex-subagent-offline-"))
        contexts.enter_context(patch.dict(os.environ, mcp_environment(
            CODEX_HOME=str(cls.temp / "codex"),
            CODEX_BINARY=sys.executable,
            CODEX_SUBAGENT_STATE_DIR=str(cls.temp / "state"),
            PYTHONDONTWRITEBYTECODE="1",
        ), clear=True))
        contexts.enter_context(patch.object(tempfile, "tempdir", str(cls.temp)))
        contexts.enter_context(patch.object(sys, "dont_write_bytecode", True))

        # The server opens its registry and reads deployment defaults on import.
        import codex_runner
        import server
        import state_store

        cls.runner = codex_runner
        cls.server = server
        cls.store = state_store
        cls.find_binary = staticmethod(codex_runner.find_codex_binary)
        contexts.enter_context(patch.object(codex_runner, "find_codex_binary", return_value=sys.executable))

    def setUp(self) -> None:
        self.case_dir = self.temp / self._testMethodName
        self.workspace = self.case_dir / "workspace"
        self.workspace.mkdir(parents=True)
        contexts = ExitStack()
        self.addCleanup(contexts.close)
        contexts.callback(os.chdir, Path.cwd())
        os.chdir(self.case_dir)
        contexts.enter_context(patch.dict(os.environ, {"CODEX_HOME": str(self.case_dir / "codex")}))
        self.registry = self.store.SubagentRegistry(self.case_dir / "state" / "registry.db")
        contexts.enter_context(patch.object(self.server, "registry", self.registry))
        contexts.enter_context(patch.object(self.server, "_runs", {}))
        self.cli_events = None
        contexts.enter_context(patch.object(asyncio, "create_subprocess_exec", new=self.start_fixture_process))

    def slow_peer(self) -> StdioPeer:
        worker = self.case_dir / "fixture worker.py"
        worker.write_text(
            "import json, os, socket, subprocess, sys, time\n"
            "from pathlib import Path\n"
            "port_file = Path(__file__).with_suffix('.port')\n"
            "if sys.argv[1:] == ['child']:\n"
            "    sock = socket.socket(); sock.bind(('127.0.0.1', 0)); sock.listen()\n"
            "    port_file.write_text(str(sock.getsockname()[1]))\n"
            "else:\n"
            "    subprocess.Popen([sys.executable, '-B', __file__, 'child'])\n"
            "    while not port_file.exists(): time.sleep(0.01)\n"
            f"    print(json.dumps({{'type': 'thread.started', 'thread_id': '{PARENT_THREAD}'}}), flush=True)\n"
            "time.sleep(30)\n", encoding="utf-8")
        if os.name == "nt":
            binary = self.case_dir / "fake-codex.cmd"
            binary.write_text(f'@echo off\n"{sys.executable}" -u -B "{worker}"\n', encoding="utf-8")
        else:
            binary = self.case_dir / "fake-codex.sh"
            binary.write_text(f'#!/bin/sh\nexec {shlex.quote(sys.executable)} -u -B {shlex.quote(str(worker))}\n', encoding="utf-8")
            binary.chmod(0o755)
        peer = StdioPeer(mcp_environment(CODEX_SUBAGENT_STATE_DIR=str(self.registry.path.parent),
                                         CODEX_BINARY=str(binary), PYTHONUTF8="1"))
        self.addCleanup(peer.close)
        peer.send("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                "clientInfo": {"name": "regression", "version": "1"}}, request_id=1)
        self.assertIn("result", peer.receive())
        peer.send("notifications/initialized")
        return peer

    async def wait_for_owner(self) -> dict:
        for _ in range(160):
            for snap in self.registry.list_active_runs():
                if snap.get("thread_id") == PARENT_THREAD:
                    return snap
            await asyncio.sleep(0.05)
        self.fail("Owner did not publish thread.started")

    def assert_child_reaped(self):
        port = int((self.case_dir / "fixture worker.port").read_text())
        with socket.socket() as sock:
            sock.settimeout(0.5)
            self.assertNotEqual(sock.connect_ex(("127.0.0.1", port)), 0, "CLI grandchild still listening")

    async def start_fixture_process(self, *argv, **options):
        """Supply only the CLI transport. The runner builds argv, sends stdin and parses stdout."""
        self.assertEqual(argv[0], sys.executable)
        self.cli_argv = argv[1:]
        if argv[1] == "delete":
            self.assertEqual(self.cli_argv, ("delete", "--force", PARENT_THREAD))
            return Mock(
                stdin=None, returncode=7, wait=AsyncMock(return_value=7),
                communicate=AsyncMock(return_value=(b"", b"fixture deletion failed\n")),
            )

        self.assertEqual(argv[1], "exec")
        self.assertEqual(options["cwd"], str(self.workspace))
        self.assertIsNotNone(self.cli_events, "unexpected Codex execution")
        if "--output-schema" in argv:
            self.schema_path = Path(argv[argv.index("--output-schema") + 1])
            self.assertTrue(self.schema_path.is_relative_to(self.temp))
            self.cli_schema = json.loads(self.schema_path.read_text(encoding="utf-8"))
        self.cli_stdin = Mock(drain=AsyncMock(), wait_closed=AsyncMock())
        return Mock(
            stdin=self.cli_stdin, stdout=byte_stream(self.cli_events), stderr=byte_stream(getattr(self, "cli_stderr", b"")),
            returncode=0, wait=AsyncMock(return_value=0),
        )

    def cli_reply(
        self, text: str = "fixture reply", *, thread_id: str | None = PARENT_THREAD, completed: bool = True,
    ) -> None:
        events = []
        if thread_id is not None:
            events.append({"type": "thread.started", "thread_id": thread_id})
        events.append({"type": "item.completed", "item": {"type": "agent_message", "text": text}})
        if completed:
            events.append({"type": "turn.completed", "usage": {"input_tokens": 3}})
        self.cli_events = "\n".join(json.dumps(event, ensure_ascii=False) for event in events).encode("utf-8")

    def cli_call(self) -> dict:
        prompt = b"".join(call.args[0] for call in self.cli_stdin.write.call_args_list).decode("utf-8")
        return {"argv": self.cli_argv[1:], "prompt": prompt}

    def create_parent(self) -> dict:
        return self.registry.create_or_update(
            subagent_id="cx_parent", thread_id=PARENT_THREAD, name="parent", cwd=str(self.workspace),
            turn_record={"final_message": "parent reply", "usage": {"input_tokens": 1}},
        )

    async def test_mcp_tool_registration(self) -> None:
        tools = await self.server.mcp.list_tools()
        self.assertCountEqual([tool.name for tool in tools], TOOLS)

    async def test_default_model_precedence_and_empty_codex_home(self):
        self.cli_reply()
        for model in (None, "", " "):
            spawned = await self.server.codex_spawn("default", cwd=str(self.workspace), model=model)
            self.assertIsNone(spawned["model"])
            self.assertNotIn("-m", self.cli_call()["argv"])
            sent = await self.server.codex_send(spawned["subagent_id"], "continue", model=model)
            self.assertTrue(sent["ok"], sent)
            self.assertNotIn("-m", self.cli_call()["argv"])
        home = self.runner.get_codex_home()
        home.mkdir()
        (home / "config.toml").write_text('model = "from-config"', encoding="utf-8")
        self.assertEqual((await self.server.codex_send(spawned["subagent_id"], "next"))["model"], "from-config")
        with patch.dict(os.environ, {"CODEX_SUBAGENT_DEFAULT_MODEL": "from-env"}):
            self.assertEqual(self.runner.list_available_models()["mcp_default_model"], "from-env")
            self.assertEqual((await self.server.codex_send(spawned["subagent_id"], "next", model=""))["model"], "from-env")
            explicit = await self.server.codex_spawn("override", cwd=str(self.workspace), model="explicit")
            self.assertEqual(explicit["model"], "explicit")
        if os.name == "posix":
            binary = self.case_dir / "no-execute"
            binary.touch(mode=0o600)
            with patch.dict(os.environ, {"CODEX_BINARY": str(binary)}), self.assertRaisesRegex(OSError, "executable"):
                self.find_binary()
        review = await self.server.codex_review(str(self.workspace), worktree=True)
        self.assertFalse(review["ok"])
        self.assertIn("worktree", review["error"])

    def test_model_and_html_file_caches_invalidate(self):
        import mcp_app_bridge as bridge
        home = self.runner.get_codex_home()
        home.mkdir()
        config = home / "config.toml"
        catalog = home / "models.json"
        config.write_text('model_catalog_json="models.json"', encoding="utf-8")
        catalog.write_text('[{"slug":"one"}]', encoding="utf-8")
        with (patch.object(tomllib, "load", wraps=tomllib.load) as toml_read,
              patch.object(json, "loads", wraps=json.loads) as json_read):
            self.assertEqual(self.runner.list_available_models()["total_matched"], 1)
            self.assertEqual(self.runner.list_available_models("missing")["models"], [])
            self.assertEqual((toml_read.call_count, json_read.call_count), (1, 1))
            catalog.write_text('[{"slug":"second"}]', encoding="utf-8")
            self.assertEqual(self.runner.list_available_models()["models"][0]["slug"], "second")
            config.write_text('model="new"\nmodel_catalog_json="models.json"', encoding="utf-8")
            self.assertEqual(self.runner.list_available_models()["mcp_default_model"], "new")
            self.assertEqual((toml_read.call_count, json_read.call_count), (2, 3))
        html = self.case_dir / "custom.html"
        html.write_text("first", encoding="utf-8")
        with patch.dict(os.environ, {bridge.APP_HTML_ENV_VAR: str(html)}), patch.object(bridge, "_read_html", wraps=bridge._read_html) as read:
            self.assertEqual((bridge.load_monitor_html(), bridge.load_monitor_html()), ("first", "first"))
            html.write_text("second", encoding="utf-8")
            self.assertEqual(bridge.load_monitor_html(), "second")
            self.assertEqual(read.call_count, 2)

    async def test_secret_redaction_in_previews_stderr_and_recovery(self):
        values = ("BearerSecret123", "sk-abcdefghijklmn", "ghp_abcdefghijklmn", "github_pat_abcdefghijklmn", "ApiKeySecret123", "me:pass123")
        text = (f"Authorization: Bearer {values[0]}\n{values[1]} {values[2]} {values[3]}\n"
                f"x-api-key: {values[4]}\nhttps://{values[5]}@example.org/file\n/src/task-run/a.py")
        self.cli_events = json.dumps({"type": "item.completed", "item": {"type": "command_execution", "id": "c",
                                     "command": "show", "aggregated_output": text}}).encode()
        self.cli_stderr = text.encode()
        result = await self.runner.execute_codex(mode="exec", cwd=str(self.workspace), prompt="test")
        recovery = self.server._build_pending_recovery(prev_recovery=None, prompt=text, result=result, status="failed")
        for preview in (self.runner.redact_secrets(text), result.commands[0]["output_preview"], result.stderr_tail,
                        json.dumps(recovery), self.server._prepend_recovery_context("continue", recovery)):
            self.assertTrue(all(v not in preview for v in values), preview)
            self.assertIn("example.org/file", preview)
            self.assertIn("/src/task-run/a.py", preview)

    async def test_unterminated_jsonl_line_has_a_byte_limit(self):
        self.cli_events = b"{" + b"x" * 200_000
        with (patch.object(self.runner, "_MAX_JSONL_LINE_BYTES", 131072),
              patch.object(os, "killpg", side_effect=ProcessLookupError, create=True)):
            result = await self.runner.execute_codex(mode="exec", cwd=str(self.workspace), prompt="bounded stream")
        self.assertFalse(result.ok)
        self.assertTrue(any("JSONL line exceeds" in e for e in result.errors))

    def test_v2_migration_and_readers_during_write(self):
        parent = self.create_parent()
        now = self.store.utc_now()
        snap = dict(run_id="legacy", status="running", mode="resume", pid=os.getpid(), started_at=now, updated_at=now)
        self.registry.upsert_active_run(snap)
        with sqlite3.connect(self.registry.path) as db:
            before = db.execute("PRAGMA table_info(active_runs)").fetchall()
            db.executescript("DROP TABLE ui_state; DROP TABLE cancel_requests; DROP INDEX active_runs_order; PRAGMA user_version=2;")
        reopened = self.store.SubagentRegistry(self.registry.path)
        with sqlite3.connect(self.registry.path) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(db.execute("PRAGMA table_info(active_runs)").fetchall(), before)
            plan = db.execute("EXPLAIN QUERY PLAN SELECT run_id,data FROM active_runs ORDER BY (status='running') DESC, updated_at DESC, rowid DESC LIMIT 5").fetchall()
            self.assertNotIn("TEMP B-TREE", str(plan))
            db.execute("BEGIN IMMEDIATE")
            self.assertEqual(reopened.get_active_run("legacy"), snap)
            self.assertEqual(reopened.list_active_runs(), [snap])
        self.assertEqual(reopened.resolve(PARENT_THREAD), parent)

    async def test_zombie_reconciliation_and_remote_cancel(self):
        with subprocess.Popen([sys.executable, "-B", "-c", "pass"]) as gone:
            gone.wait(timeout=4)
            pid = gone.pid
        now = self.store.utc_now()
        base = dict(status="running", mode="exec", owner_id="fixture", started_at=now, updated_at=now, pid=pid)
        for rid, overrides in (("crash", {}), ("foreign", {"owner_host": "different-host"}), ("unknown", {"pid": None})):
            self.registry.upsert_active_run({**base, **overrides, "run_id": rid})
        reopened = self.store.SubagentRegistry(self.registry.path)
        self.assertEqual(reopened.get_active_run("crash")["status"], "failed")
        self.assertEqual([r["status"] for r in reopened.list_active_runs()].count("running"), 2)
        self.registry.upsert_active_run(dict(base, run_id="cancel-after-crash"))
        self.assertEqual((await self.server.codex_cancel("cancel-after-crash"))["status"], "cancelled")
        self.assertEqual(reopened.get_active_run("cancel-after-crash")["status"], "cancelled")

    async def test_progress_coalesces_off_loop_and_cannot_overwrite_terminal(self):
        main_thread = get_ident()
        writes = []
        upsert = self.registry.upsert_active_run

        def save(snap, **kwargs):
            writes.append((get_ident(), snap))
            upsert(snap, **kwargs)

        async def burst(*, accumulator, on_event, **kwargs):
            for event in [{"type": "thread.started", "thread_id": PARENT_THREAD}] + [{"type": "item.started"}] * 200:
                accumulator.feed_line(json.dumps(event))
                on_event(accumulator)
            await asyncio.sleep(0.08)
            return self.runner.CodexRunResult(ok=True, exit_code=0, thread_id=PARENT_THREAD)

        with patch.object(self.registry, "upsert_active_run", side_effect=save), patch.object(self.server, "execute_codex", new=burst):
            result = await self.server.codex_spawn("events", cwd=str(self.workspace))
        self.assertTrue(result["ok"])
        self.assertLess(len(writes), 8)
        self.assertTrue(all(tid != main_thread for tid, _ in writes))
        self.assertTrue(any(s["thread_id"] == PARENT_THREAD and s["status"] == "running" for _, s in writes))
        self.assertEqual([s["sequence"] for _, s in writes], sorted({s["sequence"] for _, s in writes}))
        self.registry.upsert_active_run(writes[0][1])
        self.assertEqual(self.registry.get_active_run(result["run_id"])["status"], "completed")

    async def test_deleted_run_stays_deleted_after_reopening(self):
        self.cli_reply()
        result = await self.server.codex_spawn("record", cwd=str(self.workspace))
        sid, rid = result["subagent_id"], result["run_id"]
        retained = self.server._runs[rid]
        self.assertIsNotNone(self.registry.get_active_run(rid))
        self.assertTrue((await self.server.codex_delete_subagent(sid))["removed_from_registry"])
        reopened = self.store.SubagentRegistry(self.registry.path)
        self.assertIsNone(reopened.get_active_run(rid))
        self.assertIsNone(reopened.resolve(sid))
        with patch.object(self.server, "_runs", {rid: retained}):  # a second long-lived monitor
            self.assertEqual((await self.server.codex_open_monitor())["active_runs"], [])

    async def test_delete_busy_session_checks_before_native_delete(self):
        sid = self.create_parent()["subagent_id"]
        now = self.store.utc_now()
        self.registry.upsert_active_run(dict(run_id="other", subagent_id=sid, mode="resume", status="running",
                                             pid=os.getpid(), started_at=now, updated_at=now))
        with patch.object(self.server, "delete_codex_session", new=AsyncMock(return_value={"ok": True})) as delete:
            result = await self.server.codex_delete_subagent(sid, delete_codex_session_on_disk=True)
            self.assertFalse(result["ok"])
            delete.assert_not_awaited()
        self.assertIsNotNone(self.registry.resolve(sid))

    def test_ui_file_roots_traversal_and_links(self):
        shared = self.case_dir / "shared"
        outside = self.case_dir / "outside"
        shared.mkdir()
        outside.mkdir()
        for folder in (self.workspace, shared, outside):
            (folder / "file.txt").write_text("ok", encoding="utf-8")
        sid = self.registry.create_or_update(thread_id=PARENT_THREAD, cwd=str(self.workspace), add_dirs=[str(shared)])["subagent_id"]
        resolve = self.server.codex_ui_resolve_file
        valid = resolve("file.txt", subagent_id=sid)
        self.assertEqual(valid, {"ok": True, "uri": (self.workspace / "file.txt").as_uri(), "resolved_path": str(self.workspace / "file.txt")})
        self.assertTrue(resolve("file.txt", cwd="workspace")["ok"])
        self.assertTrue(resolve(str(shared / "file.txt"), subagent_id=sid)["ok"])
        self.assertFalse(resolve("../outside/file.txt", subagent_id=sid)["ok"])
        self.assertFalse(resolve("file.txt", cwd=str(outside), subagent_id=sid)["ok"])
        self.assertFalse(resolve(".", subagent_id=sid)["ok"])
        with patch.object(self.runner, "ALLOWED_ROOTS", (self.workspace,)):
            self.assertFalse(resolve(str(shared / "file.txt"), subagent_id=sid)["ok"])
        link = self.workspace / "link"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                raise
            import _winapi
            _winapi.CreateJunction(str(outside), str(link))
        self.assertFalse(resolve("link/file.txt", subagent_id=sid)["ok"])

    def test_ui_state_size_and_stable_id_rename(self):
        state, rename = self.server.codex_ui_state, self.server.codex_ui_rename_subagent
        self.assertEqual(state(), {"ok": True, "state": {}})
        prefs = {"expanded": ["项目"], "filter": "running"}
        self.assertEqual(state("set", prefs), {"ok": True, "state": prefs})
        self.assertEqual(self.store.SubagentRegistry(self.registry.path).monitor_state(), prefs)
        for bad in (None, [], {"text": "中" * 5500}):
            self.assertFalse(state("set", bad)["ok"])
        self.assertEqual(state()["state"], prefs)
        sid = self.create_parent()["subagent_id"]
        other = self.registry.create_or_update(thread_id=BRANCH_THREAD, name="parent")["subagent_id"]
        for key, name in (("parent", "new"), (PARENT_THREAD, "new"), (sid, " "), (sid, "x" * 121)):
            self.assertFalse(rename(key, name)["ok"])
        self.assertEqual(rename(sid, "  新名称  "), {"ok": True, "subagent_id": sid, "name": "新名称"})
        self.assertEqual(self.registry.resolve(sid)["name"], "新名称")
        self.assertEqual(self.registry.resolve(other)["name"], "parent")

    async def test_ui_detail_pagination_and_utf8_wire_budget(self):
        peer = self.slow_peer()
        sid = "cx_budget"
        for i in range(1, 24):
            self.registry.create_or_update(subagent_id=sid, thread_id=PARENT_THREAD, turn_record={
                "number": i, "final_message": "轨道🚄" * 6000,
                "commands_run": [{"command": "show", "output_preview": "输出" * 3000}],
            })
        peer.call(2, "codex_ui_subagent_detail", subagent_id=sid)
        msg = peer.receive()
        self.assertLess(len(json.dumps(msg, ensure_ascii=False).encode()), 1024 * 1024)
        detail = json.loads(msg["result"]["content"][0]["text"])
        self.assertLessEqual(len(json.dumps(detail, ensure_ascii=False).encode()), 700 * 1024)
        self.assertEqual((detail["total_turns"], detail["oldest_turn_ordinal"], detail["has_more_turns"]), (23, 4, True))
        self.assertEqual([t["number"] for t in detail["subagent"]["turns"]], list(range(4, 24)))
        earlier = await self.server.codex_ui_subagent_detail(sid, before_turn=4, include_command_outputs=False)
        self.assertEqual([t["number"] for t in earlier["subagent"]["turns"]], [1, 2, 3])
        self.assertFalse(earlier["has_more_turns"])
        self.assertNotIn("output_preview", earlier["subagent"]["turns"][0]["commands_run"][0])
        empty = await self.server.codex_ui_subagent_detail(sid, before_turn=1)
        self.assertEqual((empty["oldest_turn_ordinal"], empty["has_more_turns"], empty["subagent"]["turns"]), (None, False, []))

    async def test_sandbox_and_config_overrides(self) -> None:
        cwd = str(self.workspace)
        self.assertEqual(self.runner.MAX_SANDBOX, "workspace-write")
        with patch.object(self.server, "execute_codex", new_callable=AsyncMock) as execute:
            for options, error in (
                ({"sandbox": "danger-full-access"}, "exceeds CODEX_SUBAGENT_MAX_SANDBOX"),
                ({"config_overrides": {"sandbox_mode": "danger-full-access"}}, "ALLOW_UNSAFE_OVERRIDES"),
                ({"config_overrides": {"mcp_servers.sample.command": "fixture"}}, "ALLOW_UNSAFE_OVERRIDES"),
                ({"profile": "custom"}, "profile requires CODEX_SUBAGENT_ALLOW_UNSAFE_OVERRIDES"),
            ):
                with self.subTest(options=options):
                    result = await self.server.codex_spawn("validate options", cwd=cwd, **options)
                    self.assertIs(result["ok"], False)
                    self.assertIn(error, result["error"])
            execute.assert_not_awaited()

        self.cli_reply()
        table = {"enabled": True, "nested": {"quoted.key": ['"literal"', "中文\ntext", 3]}}
        result = await self.server.codex_spawn("valid override", cwd=cwd, config_overrides={"fixture": table})
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["sandbox"], "read-only")
        argv = self.cli_call()["argv"]
        self.assertEqual(argv[argv.index("-s") + 1], "read-only")
        argument = next(value for flag, value in zip(argv, argv[1:]) if flag == "-c" and value.startswith("fixture="))
        self.assertTrue(argument.startswith("fixture={"), argument)
        self.assertEqual(tomllib.loads(argument), {"fixture": table})

    async def test_inline_files_use_cwd_and_byte_budgets(self) -> None:
        self.assertEqual(self.runner.MAX_INLINE_FILE_BYTES, 32768)
        self.assertEqual(self.runner.MAX_TOTAL_INLINE_BYTES, 131072)
        self.cli_reply()
        (self.workspace / "first.txt").write_text("ééééfirst-tail", encoding="utf-8")
        (self.workspace / "second.txt").write_text("12345second-tail", encoding="utf-8")
        (self.workspace / "third.txt").write_text("third-secret", encoding="utf-8")
        with (
            patch.object(self.runner, "MAX_INLINE_FILE_BYTES", 8),
            patch.object(self.runner, "MAX_TOTAL_INLINE_BYTES", 13),
        ):
            result = await self.server.codex_spawn(
                "read supplied context", cwd=str(self.workspace),
                context_files=["first.txt", "second.txt", "third.txt"], inline_context_files=True,
            )
        self.assertTrue(result["ok"], result)
        prompt = self.cli_call()["prompt"]
        for name, contents in (
            ("first.txt", "éééé\n[...file truncated...]"),
            ("second.txt", "12345\n[...file truncated: total inline byte budget exhausted...]"),
            ("third.txt", "[...file skipped: inline byte budget exhausted...]"),
        ):
            self.assertIn(f'<file path="{self.workspace / name}">\n{contents}\n</file>', prompt)
        for omitted in ("first-tail", "second-tail", "third-secret"):
            self.assertNotIn(omitted, prompt)

    async def test_context_files_cannot_escape_handoff_or_deployment_roots(self) -> None:
        self.assertIsNone(self.runner.ALLOWED_ROOTS)
        outside = self.case_dir / "outside.txt"
        outside.write_text("outside workspace", encoding="utf-8")
        with patch.object(self.server, "execute_codex", new_callable=AsyncMock) as execute:
            for roots, error in (
                (None, "outside the handoff roots"),
                ((self.workspace,), "outside CODEX_SUBAGENT_ALLOWED_ROOTS"),
            ):
                with self.subTest(roots=roots), patch.object(self.runner, "ALLOWED_ROOTS", roots):
                    result = await self.server.codex_spawn(
                        "read supplied context", cwd=str(self.workspace),
                        context_files=["../outside.txt"], inline_context_files=True,
                    )
                    self.assertIs(result["ok"], False)
                    self.assertIn(error, result["error"])
            execute.assert_not_awaited()

    async def test_native_access_requires_opt_in_and_full_uuid(self) -> None:
        rollout = self.case_dir / "codex" / "sessions" / f"rollout-fixture-{PARENT_THREAD}.jsonl"
        rollout.parent.mkdir(parents=True)
        rollout.write_text("\n".join(map(json.dumps, [
            {"type": "session_meta", "payload": {"id": PARENT_THREAD, "cwd": str(self.workspace), "model": "fixture"}},
            {"type": "event_msg", "payload": {"type": "user_message", "message": "private user text"}},
            {"type": "event_msg", "payload": {"type": "agent_message", "message": "private assistant text"}},
        ])), encoding="utf-8")

        async def assert_rejected(identifier: str) -> None:
            sent = await self.server.codex_send(identifier, "continue")
            forked = await self.server.codex_fork(identifier, "branch")
            deleted = await self.server.codex_delete_subagent(identifier, delete_codex_session_on_disk=True)
            for result in (sent, forked, deleted):
                self.assertIs(result["ok"], False, result)
                self.assertIn("No managed", result["error"])
            self.assertIs(self.server.codex_get_subagent(identifier, include_turns=False)["found"], False)

        with (
            patch.object(self.server, "execute_codex", new_callable=AsyncMock) as execute,
            patch.object(self.server, "delete_codex_session", new_callable=AsyncMock) as delete,
        ):
            await assert_rejected(PARENT_THREAD)
            listed = self.server.codex_list_subagents(include_native_sessions=True)
            self.assertIs(listed["native_sessions_disabled"], True)
            self.assertEqual(listed["native_sessions"], [])
            with patch.object(self.server, "ALLOW_NATIVE_SESSIONS", True):
                for malformed in (f"{PARENT_THREAD}\n", f"prefix-{PARENT_THREAD}", PARENT_THREAD.replace("-", "")):
                    with self.subTest(identifier=malformed):
                        await assert_rejected(malformed)
                self.assertEqual(self.server.codex_get_subagent(PARENT_THREAD, include_turns=False), {
                    "found": True, "source": "native_codex_session", "thread_id": PARENT_THREAD,
                    "cwd": str(self.workspace), "model": "fixture", "file": str(rollout),
                })
                messages = self.server.codex_get_subagent(PARENT_THREAD)["messages"]
                self.assertEqual([message["role"] for message in messages], ["user", "assistant"])
                self.assertEqual(self.server.codex_get_subagent(PARENT_THREAD, max_turns=0)["messages"], [])
            execute.assert_not_awaited()
            delete.assert_not_awaited()
        self.assertTrue(rollout.is_file())

    def test_sqlite_concurrent_writes_preserve_turns_and_entries(self) -> None:
        parent = self.create_parent()
        workers, writes = 4, 5
        start = Barrier(workers, timeout=10)

        def write(worker: int) -> None:
            registry = self.store.SubagentRegistry(self.registry.path)
            start.wait()
            registry.create_or_update(subagent_id=f"cx_writer_{worker}", thread_id=None)
            for index in range(writes):
                registry.create_or_update(
                    subagent_id=parent["subagent_id"], thread_id=PARENT_THREAD,
                    turn_record={"turn": (worker, index), "usage": {"input_tokens": 1}},
                )

        with ThreadPoolExecutor(max_workers=workers) as pool:
            list(pool.map(write, range(workers)))

        reopened = self.store.SubagentRegistry(self.registry.path)
        saved = reopened.resolve(PARENT_THREAD)
        self.assertEqual(saved["turn_count"], 1 + workers * writes)
        self.assertEqual(saved["total_usage"]["input_tokens"], 1 + workers * writes)
        self.assertEqual(saved["turns"][0], parent["turns"][0])
        self.assertCountEqual(
            [tuple(turn["turn"]) for turn in saved["turns"][1:]],
            [(worker, index) for worker in range(workers) for index in range(writes)],
        )
        self.assertCountEqual(
            [entry["subagent_id"] for entry in reopened.list_all()],
            [parent["subagent_id"], *(f"cx_writer_{worker}" for worker in range(workers))],
        )

    def test_corrupt_sqlite_raises_and_preserves_the_file(self) -> None:
        path = self.case_dir / "damaged.db"
        damaged = b"corrupt SQLite contents\0" * 20
        path.write_bytes(damaged)
        with self.assertRaises(sqlite3.DatabaseError):
            self.store.SubagentRegistry(path)
        self.assertEqual(path.read_bytes(), damaged)

    async def test_fork_keeps_parent_intact_and_sends_explicit_role(self) -> None:
        parent = self.create_parent()
        for thread_id, completed, error in (
            (PARENT_THREAD.upper(), True, "source thread_id"),
            (None, True, "did not report a new thread_id"),
            (BRANCH_THREAD, False, "turn.completed"),
        ):
            with self.subTest(thread_id=thread_id, completed=completed):
                self.cli_reply(thread_id=thread_id, completed=completed)
                failed = await self.server.codex_fork(parent["subagent_id"], "failed branch", name="failed-fork")
                self.assertIs(failed["ok"], False, failed)
                self.assertTrue(any(error in message for message in failed["errors"]), failed)
                self.assertEqual(self.registry.resolve(PARENT_THREAD), parent)
                self.assertIsNone(self.registry.resolve("failed-fork"))
                self.assertEqual(len(self.registry.list_all()), 1)

        self.cli_reply(thread_id=BRANCH_THREAD)
        result = await self.server.codex_fork(
            parent["subagent_id"], "branch task", name="branch", role="Independent Reviewer",
            system_instructions="Review the supplied evidence.",
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["thread_id"], BRANCH_THREAD)
        actual = self.cli_call()
        self.assertEqual(actual["argv"][0], "fork")
        self.assertIn(PARENT_THREAD, actual["argv"])
        self.assertIn("<subagent_brief>\nRole: Independent Reviewer\n", actual["prompt"])
        self.assertIn("Instructions:\nReview the supplied evidence.", actual["prompt"])
        self.assertIn("<task>\nbranch task\n</task>", actual["prompt"])
        self.assertEqual(self.registry.resolve(BRANCH_THREAD)["parent_subagent_id"], parent["subagent_id"])
        self.assertEqual(self.registry.resolve(PARENT_THREAD), parent)

    async def test_completed_run_with_real_stdin_pipe(self) -> None:
        # Wait for EOF so the prompt writer closes its pipe before process cleanup.
        self.cli_reply()
        script = f"import sys\nsys.stdin.buffer.read()\nsys.stdout.buffer.write({self.cli_events!r})"

        async def start_fixture(*_argv, **kwargs):
            return await asyncio.subprocess.create_subprocess_exec(
                sys.executable, "-c", f"{script}\nsys.exit({exit_code})", **kwargs,
            )

        for exit_code in (0, 7):
            with (
                self.subTest(exit_code=exit_code),
                patch.object(asyncio, "create_subprocess_exec", start_fixture),
                patch.object(self.runner, "_reap_process", wraps=self.runner._reap_process) as reap,
            ):
                result = await self.runner.execute_codex(
                    mode="exec", prompt="hello", cwd=str(self.workspace), timeout_seconds=5,
                )
                reap.assert_not_awaited()
                self.assertIs(result.ok, exit_code == 0, result.errors)
                self.assertEqual(result.exit_code, exit_code)
                self.assertEqual(result.final_message, "fixture reply")

    async def test_interrupted_cleanup_aborts_open_or_buffered_stdin(self) -> None:
        for closing, buffered, should_abort in ((False, 0, True), (True, 4096, True), (True, 0, False)):
            with self.subTest(closing=closing, buffered=buffered):
                stdin = Mock(wait_closed=AsyncMock())
                stdin.is_closing.return_value = closing
                stdin.transport.get_write_buffer_size.return_value = buffered
                proc = Mock(stdin=stdin, returncode=0, wait=AsyncMock(return_value=0))
                with patch.object(os, "killpg", create=True, side_effect=ProcessLookupError):
                    await self.runner._close_process(proc, interrupted=True)
                self.assertEqual(stdin.transport.abort.call_count, int(should_abort))
                proc.wait.assert_awaited_once()
                stdin.wait_closed.assert_awaited_once()

    async def test_jsonl_long_line_and_required_completion(self) -> None:
        message = "x" * (128 * 1024) + "é"
        self.cli_reply(message)
        result = await self.runner.execute_codex(mode="exec", prompt="long line", cwd=str(self.workspace))
        self.assertTrue(result.ok, result.errors)
        self.assertEqual(result.final_message, message)
        self.assertEqual(result.usage, {"input_tokens": 3})

        self.cli_reply(completed=False)
        result = await self.runner.execute_codex(mode="exec", prompt="missing completion", cwd=str(self.workspace))
        self.assertEqual(result.exit_code, 0)
        self.assertFalse(result.ok)
        self.assertTrue(any("turn.completed" in error for error in result.errors), result.errors)

    async def test_output_schema_validates_type_and_structure(self) -> None:
        schema = {
            "type": "object", "properties": {"answer": {"type": "string"}},
            "required": ["answer"], "additionalProperties": False,
        }
        for value, valid in (({"answer": "ready"}, True), ({"answer": 3}, False),
                             ({}, False), ({"answer": "ready", "extra": 1}, False)):
            with self.subTest(value=value):
                self.cli_reply(json.dumps(value))
                result = await self.runner.execute_codex(
                    mode="exec", prompt="structured reply", cwd=str(self.workspace), output_schema=schema,
                )
                self.assertEqual(result.exit_code, 0)
                self.assertIs(result.ok, valid, result.errors)
                self.assertEqual(result.structured_output, value if valid else None)
                self.assertEqual(self.cli_schema, schema)
                self.assertFalse(self.schema_path.exists())
                if not valid:
                    self.assertTrue(any("does not match output_schema" in error for error in result.errors), result.errors)

    async def test_wait_first_returns_already_completed_run(self) -> None:
        self.cli_reply()
        completed = await self.server.codex_spawn("finish first", cwd=str(self.workspace))
        self.assertTrue(completed["ok"], completed)
        with patch.object(self.server, "execute_codex", new=block_execution):
            pending = await self.server.codex_spawn("hold open", cwd=str(self.workspace), background=True)
            try:
                ids = [pending["run_id"], completed["run_id"]]
                with patch.object(asyncio, "wait", side_effect=AssertionError("wait must return without blocking")):
                    result = await self.server.codex_wait(ids, return_when="first")
                self.assertEqual(result["completed"], {completed["run_id"]: completed})
                self.assertEqual([run["run_id"] for run in result["still_running"]], [pending["run_id"]])
                self.assertEqual(result["missing_run_ids"], [])
                for options, error in (
                    ({"return_when": "any"}, "return_when"),
                    ({"timeout_seconds": 0}, "timeout_seconds"),
                    ({"timeout_seconds": -1}, "timeout_seconds"),
                ):
                    rejected = await self.server.codex_wait(ids, **options)
                    self.assertIs(rejected["ok"], False)
                    self.assertIn(error, rejected["error"])
            finally:
                await self.server.codex_cancel(pending["run_id"])

    async def test_cancel_before_background_task_starts(self) -> None:
        with patch.object(self.server, "execute_codex", new_callable=AsyncMock) as execute:
            # Remove the launcher's scheduling yield so cancellation precedes the first task step.
            with patch.object(asyncio, "sleep", new_callable=AsyncMock):
                launched = await self.server.codex_spawn("cancel at launch", cwd=str(self.workspace), background=True)
            run_id = launched["run_id"]
            result = await self.server.codex_cancel(run_id)
            self.assertIs(result["ok"], True)
            self.assertEqual(result["status"], "cancelled")
            self.assertEqual(self.server.codex_poll(run_id)["status"], "cancelled")
            self.assertEqual((await self.server.codex_wait([run_id]))["completed"][run_id]["status"], "cancelled")
            execute.assert_not_awaited()

    async def test_disk_delete_failure_keeps_registry_entry(self) -> None:
        parent = self.create_parent()
        result = await self.server.codex_delete_subagent(parent["subagent_id"], delete_codex_session_on_disk=True)
        self.assertIs(result["ok"], False)
        self.assertIs(result["removed_from_registry"], False)
        self.assertEqual(result["disk_delete"].get("exit_code"), 7, result)
        self.assertIn("fixture deletion failed", result["disk_delete"]["stderr"])
        self.assertEqual(self.registry.resolve(parent["subagent_id"]), parent)

    async def test_invalid_cwd_review_selectors_and_empty_turn_limit(self) -> None:
        not_a_directory = self.workspace / "file.txt"
        not_a_directory.touch()
        with patch.object(self.server, "execute_codex", new_callable=AsyncMock) as execute:
            for cwd in (self.workspace / "missing", not_a_directory):
                rejected = await self.server.codex_spawn("invalid cwd", cwd=str(cwd))
                self.assertIs(rejected["ok"], False)
                self.assertIn("cwd", rejected["error"])
            for options in ({"uncommitted": True, "base": "main"}, {"uncommitted": True, "commit": "abc"},
                            {"base": "main", "commit": "abc"}):
                with self.subTest(options=options):
                    rejected = await self.server.codex_review(cwd=str(self.workspace), **options)
                    self.assertIs(rejected["ok"], False)
                    self.assertIn("mutually exclusive", rejected["error"])
            execute.assert_not_awaited()
        parent = self.create_parent()
        result = self.server.codex_get_subagent(parent["subagent_id"], max_turns=0)
        self.assertIs(result["found"], True)
        self.assertEqual(result["subagent"]["turn_count"], 1)
        self.assertEqual(result["subagent"]["turns"], [])

    async def test_ephemeral_run_retains_only_redacted_status(self) -> None:
        self.cli_reply("ephemeral-output-sentinel")
        result = await self.server.codex_spawn(
            "ephemeral-prompt-sentinel", cwd=str(self.workspace), name="ephemeral-name-sentinel", ephemeral=True,
        )
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["final_message"], "ephemeral-output-sentinel")
        self.assertIn("--ephemeral", self.cli_call()["argv"])
        self.assertEqual(self.registry.list_all(), [])

        run_id = result["run_id"]
        run = self.server._runs[run_id]
        self.assertEqual(run.details, {})
        self.assertIsNone(run.accumulator)
        self.assertIsNone(run.task)
        self.assertIsNone(run.process)
        poll = self.server.codex_poll(run_id)
        retained = poll["result"]
        self.assertIs(retained["ephemeral"], True)
        self.assertEqual(retained["status"], "completed")
        self.assertEqual(set(retained), {
            "run_id", "status", "ok", "subagent_id", "thread_id", "exit_code", "duration_seconds", "ephemeral",
        })
        self.assertEqual((await self.server.codex_wait([run_id]))["completed"][run_id], retained)
        self.assertNotIn("sentinel", json.dumps(poll))

    async def test_completed_run_cap_evicts_oldest_and_retains_active(self) -> None:
        cap = self.server.MAX_COMPLETED_RUNS
        self.assertEqual(cap, 100)
        with patch.object(self.server, "execute_codex", new=block_execution):
            active = await self.server.codex_spawn("hold open", cwd=str(self.workspace), background=True)
        finished = self.runner.CodexRunResult(ok=True, exit_code=0, thread_id=PARENT_THREAD)
        try:
            completed_ids = []
            with patch.object(self.server, "execute_codex", return_value=finished):
                for _ in range(cap + 1):
                    result = await self.server.codex_spawn("complete run", cwd=str(self.workspace), ephemeral=True)
                    self.assertTrue(result["ok"], result)
                    completed_ids.append(result["run_id"])
            self.assertIs(self.server.codex_poll(completed_ids[0])["ok"], False)
            self.assertEqual(self.server.codex_poll(active["run_id"])["status"], "running")
            self.assertCountEqual(self.server._runs, [active["run_id"], *completed_ids[1:]])
        finally:
            await self.server.codex_cancel(active["run_id"])

    async def test_stdio_unknown_method_probe_returns_method_not_found_and_initializes(self) -> None:
        import subprocess
        env = mcp_environment(
            CODEX_SUBAGENT_STATE_DIR=str(self.case_dir / "stdio-state"),
            PYTHONUTF8="1",
            PYTHONUNBUFFERED="1",
        )
        proc = subprocess.Popen(
            [sys.executable, "-u", "-B", str(SERVER_SCRIPT)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            messages = [
                {"jsonrpc": "2.0", "id": 1, "method": "server/discover", "params": {}},
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "regression", "version": "1.0"},
                    },
                },
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "method": "notifications/unknown_host_event", "params": {}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
            ]
            responses = {}
            for msg in messages:
                proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
                proc.stdin.flush()
                if "id" in msg:
                    raw = proc.stdout.readline()
                    self.assertNotIn(b"\r\n", raw)
                    responses[msg["id"]] = json.loads(raw.decode("utf-8"))
            self.assertEqual(responses[1]["error"]["code"], -32601)
            self.assertIn("result", responses[2])
            tool_names = [t["name"] for t in responses[3]["result"]["tools"]]
            self.assertCountEqual(tool_names, TOOLS)
        finally:
            if proc.stdin:
                proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

    async def test_mid_run_cancel_persists_checkpoint_and_allows_model_switch_resume(self) -> None:
        started = asyncio.Event()

        async def interruptible_exec(*, accumulator=None, **kwargs):
            assert accumulator is not None
            accumulator.feed_line(json.dumps({"type": "thread.started", "thread_id": PARENT_THREAD}))
            accumulator.feed_line(json.dumps({"type": "turn.started"}))
            accumulator.feed_line(json.dumps({
                "type": "item.completed",
                "item": {"id": "item_1", "type": "agent_message", "text": "partial progress before cancel"},
            }))
            accumulator.feed_line(json.dumps({
                "type": "item.completed",
                "item": {
                    "id": "cmd_1",
                    "type": "command_execution",
                    "command": "echo step1",
                    "exit_code": 0,
                    "status": "completed",
                    "aggregated_output": "step1",
                },
            }))
            started.set()
            await asyncio.Event().wait()

        with patch.object(self.server, "execute_codex", side_effect=interruptible_exec):
            launched = await self.server.codex_spawn(
                "initial work on model A",
                name="recoverable-worker",
                model="fixture/model-a",
                cwd=str(self.workspace),
                background=True,
            )
            await asyncio.wait_for(started.wait(), timeout=5)
            cancelled = await self.server.codex_cancel(launched["run_id"])

        self.assertIs(cancelled["ok"], True)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertIs(cancelled["resumable"], True)
        self.assertEqual(cancelled["thread_id"], PARENT_THREAD)
        self.assertTrue(cancelled["subagent_id"])
        self.assertEqual(cancelled["final_message"], "partial progress before cancel")
        self.assertEqual(len(cancelled["commands_run"]), 1)

        saved = self.registry.resolve(cancelled["subagent_id"])
        self.assertIsNotNone(saved)
        self.assertEqual(saved["thread_id"], PARENT_THREAD)
        self.assertEqual(saved["turn_count"], 1)
        self.assertIs(saved["turns"][0]["ok"], False)

        # Resume the SAME subagent with a different model and confirm argv switches model on the same thread_id
        # AND automatically injects the interrupted turn's original prompt & partial progress into recovery handoff.
        self.cli_reply("continued seamlessly on model B", thread_id=PARENT_THREAD)
        resumed = await self.server.codex_send(
            cancelled["subagent_id"],
            "continue from where model A stopped",
            model="fixture/model-b",
            reasoning_effort="high",
        )
        self.assertIs(resumed["ok"], True, resumed)
        self.assertIs(resumed["resumable"], True)
        self.assertEqual(resumed["subagent_id"], cancelled["subagent_id"])
        self.assertEqual(resumed["thread_id"], PARENT_THREAD)
        self.assertEqual(resumed["final_message"], "continued seamlessly on model B")
        actual = self.cli_call()
        self.assertEqual(actual["argv"][0], "resume")
        self.assertIn(PARENT_THREAD, actual["argv"])
        self.assertEqual(actual["argv"][actual["argv"].index("-m") + 1], "fixture/model-b")
        self.assertIn("<interrupted_turn_recovery>", actual["prompt"])
        self.assertIn("initial work on model A", actual["prompt"])
        self.assertIn("partial progress before cancel", actual["prompt"])
        self.assertIn("echo step1", actual["prompt"])
        # Once resumed turn succeeds, pending_recovery is cleared so subsequent turns do not re-inject it.
        after_success = self.registry.resolve(cancelled["subagent_id"])
        self.assertNotIn("pending_recovery", after_success)
        self.cli_reply("clean follow-up", thread_id=PARENT_THREAD)
        followup = await self.server.codex_send(cancelled["subagent_id"], "next question")
        self.assertTrue(followup["ok"])
        self.assertNotIn("<interrupted_turn_recovery>", self.cli_call()["prompt"])

    def test_model_switch_and_reconnect_notices_are_warnings_not_errors(self) -> None:
        acc = self.runner.CodexEventAccumulator()
        acc.feed_line(json.dumps({"type": "thread.started", "thread_id": PARENT_THREAD}))
        acc.feed_line(json.dumps({
            "type": "item.completed",
            "item": {
                "id": "item_0",
                "type": "error",
                "message": "This session was recorded with model `fixture/model-a` but is resuming with `fixture/model-b`.",
            },
        }))
        acc.feed_line(json.dumps({"type": "error", "message": "Reconnecting... 1/5 (transient)"}))
        acc.feed_line(json.dumps({"type": "error", "message": "Falling back from WebSockets to HTTPS transport."}))
        acc.feed_line(json.dumps({
            "type": "error",
            "message": "Codex is ignoring 2 unrecognized configuration settings. Check for typos or deprecated settings.",
        }))
        acc.feed_line(json.dumps({"type": "item.completed", "item": {"id": "item_1", "type": "agent_message", "text": "ok"}}))
        acc.feed_line(json.dumps({"type": "turn.completed", "usage": {"input_tokens": 10}}))
        self.assertEqual(acc.errors, [])
        self.assertEqual(len(acc.warnings), 3)
        self.assertTrue(acc.turn_completed)
        self.assertEqual(acc.final_message, "ok")

    async def test_timeout_omits_redundant_turn_completed_and_supports_idle_watchdog(self) -> None:
        def make_silent_proc() -> Mock:
            async def slow_read(_n: int = -1) -> bytes:
                await asyncio.sleep(5)
                return b""

            async def slow_wait() -> int:
                await asyncio.sleep(5)
                return 0

            stdin = Mock(write=Mock(), drain=AsyncMock(), close=Mock(), wait_closed=AsyncMock(), transport=Mock(abort=Mock()))
            stdout = Mock(read=slow_read)
            stderr = Mock(read=slow_read)
            proc = Mock(
                pid=999999,
                stdin=stdin,
                stdout=stdout,
                stderr=stderr,
                returncode=None,
                kill=Mock(),
                wait=slow_wait,
                _transport=Mock(close=Mock()),
            )

            async def finish_wait() -> int:
                proc.returncode = -9
                return -9

            def on_kill() -> None:
                proc.returncode = -9
                proc.wait = finish_wait

            proc.kill.side_effect = on_kill
            return proc

        async def noop_reap(proc: Any, interrupted: bool = False) -> None:
            proc.returncode = -9

        # 0. Default timeout settings impose no artificial wall-clock or idle timeout
        self.assertEqual(self.runner.DEFAULT_TIMEOUT, 0)
        self.assertEqual(self.runner.DEFAULT_IDLE_TIMEOUT, 0)

        # 1. Explicit wall-clock timeout reports only the timeout reason, not a duplicate turn.completed error
        with (
            patch.object(self.runner, "_start_process", AsyncMock(side_effect=lambda *a, **kw: make_silent_proc())),
            patch.object(self.runner, "_reap_process", noop_reap),
        ):
            wall_res = await self.runner.execute_codex(
                mode="exec",
                prompt="hello",
                cwd=str(self.workspace),
                timeout_seconds=1,
            )
        self.assertFalse(wall_res.ok)
        self.assertEqual(len(wall_res.errors), 1, wall_res.errors)
        self.assertIn("timed out", wall_res.errors[0])

        # 2. Idle watchdog fires on prolonged silence, without duplicate turn.completed error
        with (
            patch.object(self.runner, "DEFAULT_IDLE_TIMEOUT", 1),
            patch.object(self.runner, "_start_process", AsyncMock(side_effect=lambda *a, **kw: make_silent_proc())),
            patch.object(self.runner, "_reap_process", noop_reap),
        ):
            idle_res = await self.runner.execute_codex(
                mode="exec",
                prompt="hello",
                cwd=str(self.workspace),
                timeout_seconds=5,
            )
        self.assertFalse(idle_res.ok)
        self.assertEqual(len(idle_res.errors), 1, idle_res.errors)
        self.assertIn("had no output", idle_res.errors[0])

    async def test_mid_run_cancel_on_ephemeral_or_fork_does_not_persist(self) -> None:
        parent = self.create_parent()
        started = asyncio.Event()

        async def interruptible_exec(*, accumulator=None, **kwargs):
            assert accumulator is not None
            accumulator.feed_line(json.dumps({"type": "thread.started", "thread_id": BRANCH_THREAD}))
            started.set()
            await asyncio.Event().wait()

        with patch.object(self.server, "execute_codex", side_effect=interruptible_exec):
            # 1. Cancelled fork must NOT create a branch or mutate parent
            fork_launch = await self.server.codex_fork(
                parent["subagent_id"], "cancel fork", name="cancelled-fork", background=True
            )
            await asyncio.wait_for(started.wait(), timeout=5)
            fork_cancel = await self.server.codex_cancel(fork_launch["run_id"])
            self.assertIs(fork_cancel["resumable"], False)
            self.assertIsNone(self.registry.resolve("cancelled-fork"))
            self.assertEqual(self.registry.resolve(PARENT_THREAD), parent)

            # 2. Cancelled ephemeral spawn must NOT persist to registry
            started.clear()
            eph_launch = await self.server.codex_spawn(
                "cancel ephemeral", cwd=str(self.workspace), ephemeral=True, background=True
            )
            await asyncio.wait_for(started.wait(), timeout=5)
            eph_cancel = await self.server.codex_cancel(eph_launch["run_id"])
            self.assertIs(eph_cancel["resumable"], False)
            self.assertEqual(len(self.registry.list_all()), 1)

    async def test_mcp_app_monitor_protocol_and_cross_process_snapshot(self) -> None:
        import subprocess
        env = mcp_environment(
            CODEX_SUBAGENT_STATE_DIR=str(self.case_dir / "app-state"),
            CODEX_SUBAGENT_DEFAULT_SANDBOX="danger-full-access",
            CODEX_SUBAGENT_MAX_SANDBOX="danger-full-access",
            PYTHONUTF8="1",
            PYTHONUNBUFFERED="1",
        )
        proc = subprocess.Popen(
            [sys.executable, "-u", "-B", str(SERVER_SCRIPT)],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            messages = [
                {
                    "jsonrpc": "2.0", "id": 1, "method": "initialize",
                    "params": {
                        "protocolVersion": "2025-03-26",
                        "capabilities": {},
                        "clientInfo": {"name": "antigravity-test", "version": "1.0"},
                    },
                },
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {"jsonrpc": "2.0", "id": 3, "method": "resources/list", "params": {}},
                {
                    "jsonrpc": "2.0", "id": 4, "method": "resources/read",
                    "params": {"uri": "ui://codex-subagent/monitor.html"},
                },
                {
                    "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                    "params": {"name": "codex_open_monitor", "arguments": {}},
                },
                {
                    "jsonrpc": "2.0", "id": 6, "method": "tools/call",
                    "params": {"name": "codex_ui_snapshot", "arguments": {}},
                },
            ]
            res = {}
            for msg in messages:
                proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
                proc.stdin.flush()
                if "id" in msg:
                    res[msg["id"]] = json.loads(proc.stdout.readline().decode("utf-8"))

            tools_by_name = {t["name"]: t for t in res[2]["result"]["tools"]}
            self.assertCountEqual(tools_by_name, TOOLS)
            monitor_meta = tools_by_name["codex_open_monitor"]["_meta"]
            self.assertEqual(monitor_meta["ui"]["resourceUri"], "ui://codex-subagent/monitor.html")
            ep_types = [ep["type"] for ep in monitor_meta["com.google.antigravity/ui"]["entrypoints"]]
            self.assertEqual(ep_types, ["aux_pane", "global"])
            for name in (t for t in TOOLS if t.startswith("codex_ui_")):
                self.assertEqual(tools_by_name[name]["_meta"]["ui"]["visibility"], ["app"])

            resources = res[3]["result"]["resources"]
            monitor_res = [r for r in resources if r["uri"] == "ui://codex-subagent/monitor.html"]
            self.assertEqual(len(monitor_res), 1)
            self.assertEqual(monitor_res[0]["mimeType"], "text/html;profile=mcp-app")
            self.assertEqual(monitor_res[0]["_meta"]["ui"]["prefersBorder"], False)

            html_block = res[4]["result"]["contents"][0]
            self.assertEqual(html_block["mimeType"], "text/html;profile=mcp-app")
            self.assertIn("Codex Subagents", html_block["text"])
            self.assertIn("codex_ui_snapshot", html_block["text"])
            self.assertNotIn("DecompressionStream", html_block["text"])

            for call_id in (5, 6):
                structured = res[call_id]["result"]["structuredContent"]
                self.assertTrue(structured["ok"])
                self.assertEqual(structured["config"]["default_sandbox"], "danger-full-access")
                self.assertEqual(structured["config"]["max_sandbox"], "danger-full-access")
                self.assertIn("danger-full-access", structured["config"]["supported_sandboxes"])
                self.assertIsInstance(structured["active_runs"], list)
                self.assertIsInstance(structured["subagents"], list)
        finally:
            if proc.stdin:
                proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

    async def test_stdio_concurrent_monitor_and_cancel_not_blocked_by_codex_wait(self) -> None:
        peer = self.slow_peer()
        prompt = "Task: " + ("full live prompt " * 50) + "END_MARKER"
        peer.call(2, "codex_spawn", prompt=prompt, cwd=str(self.workspace), background=True)
        rid = peer.receive()["result"]["structuredContent"]["run_id"]
        await self.wait_for_owner()
        peer.call(10, "codex_wait", run_ids=[rid], timeout_seconds=20)
        peer.send("resources/read", {"uri": "ui://codex-subagent/monitor.html"}, request_id=11)
        peer.call(12, "codex_ui_snapshot")
        peer.call(13, "codex_open_monitor")
        replies = {msg["id"]: msg["result"] for msg in (peer.receive() for _ in range(3))}
        self.assertEqual(set(replies), {11, 12, 13})
        self.assertIn("Codex Subagents", replies[11]["contents"][0]["text"])
        self.assertEqual(replies[12]["structuredContent"]["active_runs"][0]["prompt_text"], prompt)
        self.assertNotIn("prompt_text", replies[13]["structuredContent"]["active_runs"][0])
        peer.call(14, "codex_cancel", run_id=rid)
        done = {msg["id"]: msg["result"]["structuredContent"] for msg in (peer.receive() for _ in range(2))}
        self.assertTrue(done[14]["ok"])
        self.assertEqual(done[10]["completed"][rid]["status"], "cancelled")
        self.assert_child_reaped()

    async def test_stdio_notification_cancels_wait_without_cancelling_run(self):
        peer = self.slow_peer()
        peer.call(2, "codex_spawn", prompt="wait cancellation", cwd=str(self.workspace), background=True)
        rid = peer.receive()["result"]["structuredContent"]["run_id"]
        await self.wait_for_owner()
        peer.call("wait-id", "codex_wait", run_ids=[rid], timeout_seconds=25)
        peer.send("notifications/cancelled", {"requestId": "wait-id", "reason": "stop waiting"})
        reply = peer.receive(timeout=3)
        self.assertEqual((reply["id"], reply["error"]["code"]), ("wait-id", -32800))
        peer.call(3, "codex_poll", run_id=rid)
        self.assertEqual(peer.receive()["result"]["structuredContent"]["status"], "running")
        peer.call(4, "codex_cancel", run_id=rid)
        self.assertEqual(peer.receive()["result"]["structuredContent"]["status"], "cancelled")

    async def test_cross_process_cancel_and_checkpoint(self):
        peer = self.slow_peer()
        peer.call(2, "codex_spawn", prompt="remote cancel", cwd=str(self.workspace), background=True)
        rid = peer.receive()["result"]["structuredContent"]["run_id"]
        snapshot = await self.wait_for_owner()
        # Windows venvs can insert a launcher between Popen and the server interpreter.
        self.assertNotEqual(snapshot["pid"], os.getpid())
        self.assertFalse(self.store.pid_is_dead(snapshot["pid"]))
        self.assertNotEqual(snapshot["owner_id"], self.server._OWNER_ID)
        self.assertNotIn(rid, self.server._runs)
        result = await self.server.codex_cancel(rid)
        self.assertEqual(result["status"], "cancelled", result)
        self.assertTrue(result["resumable"])
        self.assertEqual((await self.server.codex_cancel(rid))["status"], "cancelled")
        self.assertTrue(self.registry.resolve(result["subagent_id"])["pending_recovery"])
        self.assertFalse(self.registry.cancel_requested(rid))
        self.assert_child_reaped()

    async def test_foreground_request_cancellation_reaps_tree(self):
        peer = self.slow_peer()
        peer.call(2, "codex_spawn", prompt="interrupt foreground", cwd=str(self.workspace))
        snap = await self.wait_for_owner()
        peer.send("notifications/cancelled", {"requestId": 2})
        self.assertEqual(peer.receive()["error"]["code"], -32800)
        self.assertEqual(self.registry.get_active_run(snap["run_id"])["status"], "cancelled")
        self.assert_child_reaped()

    async def test_stdio_eof_flushes_checkpoint_and_reaps_tree(self):
        peer = self.slow_peer()
        peer.call(2, "codex_spawn", prompt="EOF checkpoint", cwd=str(self.workspace), background=True)
        rid = peer.receive()["result"]["structuredContent"]["run_id"]
        await self.wait_for_owner()
        peer.call(3, "codex_wait", run_ids=[rid], timeout_seconds=25)
        peer.proc.stdin.close()
        self.assertEqual(peer.proc.wait(timeout=8), 0)
        self.assertEqual(self.registry.get_active_run(rid)["status"], "cancelled")
        self.assertIn("EOF checkpoint", str(self.registry.resolve(PARENT_THREAD)["pending_recovery"]))
        self.assert_child_reaped()

    async def test_default_add_dirs_and_danger_full_access_policy(self) -> None:
        extra_dir = self.case_dir / "shared-system-lib"
        extra_dir.mkdir()
        with (
            patch.object(self.runner, "MAX_SANDBOX", "danger-full-access"),
            patch.object(self.runner, "DEFAULT_ADD_DIRS", (extra_dir.resolve(),)),
        ):
            # 1. danger-full-access allowed when MAX_SANDBOX permits it
            self.cli_reply("full access ok", thread_id=PARENT_THREAD)
            full_res = await self.server.codex_spawn(
                "run desktop tool", cwd=str(self.workspace), sandbox="danger-full-access"
            )
            self.assertTrue(full_res["ok"], full_res)
            argv_full = self.cli_call()["argv"]
            self.assertEqual(argv_full[argv_full.index("-s") + 1], "danger-full-access")

            # 2. workspace-write automatically merges DEFAULT_ADD_DIRS on exec AND propagates to resume
            self.cli_reply("ww exec ok", thread_id=BRANCH_THREAD)
            ww_res = await self.server.codex_spawn(
                "run workspace-write", cwd=str(self.workspace), sandbox="workspace-write"
            )
            self.assertTrue(ww_res["ok"], ww_res)
            argv_ww = self.cli_call()["argv"]
            self.assertIn("--add-dir", argv_ww)
            self.assertIn(str(extra_dir.resolve()), argv_ww)

            self.cli_reply("ww resume ok", thread_id=BRANCH_THREAD)
            ww_resume = await self.server.codex_send(ww_res["subagent_id"], "follow up")
            self.assertTrue(ww_resume["ok"], ww_resume)
            argv_resume = self.cli_call()["argv"]
            self.assertTrue(
                any("sandbox_workspace_write.writable_roots=" in arg for arg in argv_resume),
                argv_resume,
            )


def live_server_parameters(temp: Path, workspace: Path) -> StdioServerParameters:
    from codex_runner import _format_toml_value, find_codex_binary, get_codex_home

    configured_home = get_codex_home()
    with (configured_home / "config.toml").open("rb") as stream:
        original = tomllib.load(stream)
    catalog = original.get("model_catalog_json")
    if not isinstance(catalog, str) or not catalog:
        raise RuntimeError("--live requires model_catalog_json in the configured Codex config.toml")

    live_home = temp / "codex"
    live_home.mkdir()
    shutil.copyfile(configured_home / Path(catalog).expanduser(), live_home / "models.json")
    if (configured_home / "auth.json").is_file():
        shutil.copyfile(configured_home / "auth.json", live_home / "auth.json")
    config = {
        key: original[key] for key in (
            "model_provider", "model_providers", "openai_base_url", "model_context_window",
            "model_auto_compact_token_limit", "disable_response_storage", "service_tier", "network", "windows",
        ) if key in original
    }
    config.update(model=LIVE_MODEL, model_catalog_json="models.json", cli_auth_credentials_store="file")
    (live_home / "config.toml").write_text("\n".join(
        f"{key} = {_format_toml_value(value, allow_literal=False)}" for key, value in config.items()
    ) + "\n", encoding="utf-8")

    return StdioServerParameters(
        command=sys.executable, args=["-B", str(SERVER_SCRIPT)],
        env=mcp_environment(
            CODEX_BINARY=str(Path(find_codex_binary()).resolve()),
            CODEX_HOME=str(live_home), CODEX_SQLITE_HOME=str(live_home),
            CODEX_SUBAGENT_STATE_DIR=str(temp / "state"),
            CODEX_SUBAGENT_ALLOWED_ROOTS=str(workspace),
            CODEX_SUBAGENT_DEFAULT_SANDBOX="read-only", CODEX_SUBAGENT_MAX_SANDBOX="read-only",
            TEMP=str(temp), TMP=str(temp), TMPDIR=str(temp), PYTHONUTF8="1", PYTHONIOENCODING="utf-8",
        ),
    )


@asynccontextmanager
async def live_session(params: StdioServerParameters):
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write, read_timeout_seconds=timedelta(seconds=LIVE_TIMEOUT + 30)) as session:
            await session.initialize()
            yield session


def require(condition, message: str) -> None:
    if not condition:
        raise AssertionError(message)


async def call_tool(session: ClientSession, name: str, /, **arguments) -> dict:
    result = await session.call_tool(name, arguments)
    text = "\n".join(item.text for item in result.content if item.type == "text")
    require(not result.isError, f"{name} MCP error: {text}")
    payload = getattr(result, "structuredContent", None)
    if payload is None:
        payload = json.loads(text)
    require(isinstance(payload, dict), f"{name} must return a JSON object")
    return payload


def code_schema(*, branch_type: str | list[str] | None = None) -> dict:
    properties = {"file_code": {"type": "string"}, "context_code": {"type": "string"}}
    if branch_type is not None:
        properties["branch_code"] = {"type": branch_type}
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


def check_live_reply(stage: str, reply: dict, expected: dict, effort: str) -> None:
    require(reply.get("ok") is True, f"{stage} failed: {reply.get('errors') or reply.get('error')}")
    require(reply.get("structured_output") == expected, f"{stage} returned unexpected codewords")
    require(reply.get("model") == LIVE_MODEL and reply.get("reasoning_effort") == effort,
            f"{stage} returned unexpected model or effort")
    require(reply.get("sandbox") == "read-only", f"{stage} used an unexpected sandbox")
    require(not any(reply.get(key) for key in ("commands_run", "mcp_calls", "web_searches")),
            f"{stage} used tools to retrieve the codewords")


async def run_live() -> None:
    global LIVE_MODEL
    from codex_runner import resolve_model
    LIVE_MODEL = resolve_model(LIVE_MODEL)
    if not LIVE_MODEL:
        raise ValueError("Set CODEX_SUBAGENT_LIVE_MODEL or configure a Codex model for --live.")
    with temporary_directory("codex-subagent-live-") as temp:
        workspace = temp / "workspace"
        workspace.mkdir()
        params = live_server_parameters(temp, workspace)
        expected = {"file_code": secrets.token_hex(12), "context_code": secrets.token_hex(12)}
        handoff_file = workspace / "handoff.txt"
        handoff_file.write_text(f"file_code: {expected['file_code']}\n", encoding="utf-8")
        recall = "Recall file_code and context_code from the conversation history. Use only the supplied conversation; do not call tools."
        schema = code_schema()

        async with live_session(params) as session:
            models = await call_tool(session, "codex_list_models", query=LIVE_MODEL)
            require(any(model["slug"] == LIVE_MODEL for model in models["models"]), f"{LIVE_MODEL} missing from model catalog")
            spawned = await call_tool(
                session, "codex_spawn", name="live-parent", model=LIVE_MODEL, reasoning_effort="low",
                cwd=str(workspace), sandbox="read-only", context_files=[handoff_file.name], inline_context_files=True,
                extra_context=f"context_code: {expected['context_code']}", output_schema=schema,
                prompt=("Return file_code from the inline file and context_code from parent_context in the given JSON schema. "
                        "Remember both codes for future turns. Use only the supplied handoff; do not call tools."),
            )
            check_live_reply("spawn", spawned, expected, "low")
            sid, thread_id = spawned["subagent_id"], spawned["thread_id"]
            require(sid and thread_id and spawned["turn_count"] == 1, "spawn did not register the parent thread")
        handoff_file.unlink()
        print("PASS model catalog and independent inline/extra-context codewords", flush=True)

        async with live_session(params) as session:
            old_run = await call_tool(session, "codex_poll", run_id=spawned["run_id"])
            require(old_run.get("ok") is False and "Unknown run_id" in old_run.get("error", ""),
                    "the restarted MCP process still has the old run_id")
            saved = await call_tool(session, "codex_get_subagent", subagent_id=sid)
            require(saved["found"] and saved["source"] == "registry" and saved["subagent"]["thread_id"] == thread_id
                    and saved["subagent"]["turn_count"] == 1, "parent registry entry did not survive restart")
            sent = await call_tool(
                session, "codex_send", subagent_id=sid, prompt=recall, reasoning_effort="medium",
                output_schema=schema,
            )
            check_live_reply("send after restart", sent, expected, "medium")
            require(sent["thread_id"] == thread_id and sent["turn_count"] == 2, "send did not continue the parent thread")
            parent_before = await call_tool(session, "codex_get_subagent", subagent_id=sid)
            print("PASS MCP restart and native conversation recall with switched effort", flush=True)

            branch_code = secrets.token_hex(12)
            launch = await call_tool(
                session, "codex_fork", source_id=sid, name="live-branch", background=True, reasoning_effort="low",
                prompt=f"{recall}\nRemember this branch_code in this conversation: {branch_code}. Return all three codes.",
                output_schema=code_schema(branch_type="string"),
            )
            require(launch.get("background") is True, f"background fork failed to launch: {launch.get('error')}")
            run_id = launch["run_id"]
            fork_done = None
            try:
                polled = await call_tool(session, "codex_poll", run_id=run_id)
                require(polled.get("run_id") == run_id and polled.get("status") in {"running", "completed", "failed"},
                        "poll did not find the background fork")
                waited = await call_tool(session, "codex_wait", run_ids=[run_id], timeout_seconds=LIVE_TIMEOUT + 5)
                fork_done = waited.get("completed", {}).get(run_id)
                require(fork_done is not None, "wait did not collect the background fork")
                check_live_reply("fork", fork_done, {**expected, "branch_code": branch_code}, "low")
            finally:
                if fork_done is None:
                    with suppress(Exception):
                        await call_tool(session, "codex_cancel", run_id=run_id)

            branch_sid, branch_thread = fork_done["subagent_id"], fork_done["thread_id"]
            require(branch_sid and branch_sid != sid and branch_thread and branch_thread != thread_id,
                    "fork did not register a distinct thread")
            branch = await call_tool(session, "codex_get_subagent", subagent_id=branch_sid)
            require(branch["found"] and branch["subagent"]["parent_subagent_id"] == sid, "fork lost its parent linkage")
            parent_after = await call_tool(session, "codex_get_subagent", subagent_id=sid)
            require(parent_after == parent_before, "fork changed the parent's registered turns or metadata")

            parent_reply = await call_tool(
                session, "codex_send", subagent_id=sid,
                prompt=f"{recall}\nReturn the prior branch_code if one was supplied in this conversation, or null if none was supplied.",
                output_schema=code_schema(branch_type=["string", "null"]),
            )
            check_live_reply("parent after fork", parent_reply, {**expected, "branch_code": None}, "medium")
            require(parent_reply["thread_id"] == thread_id and parent_reply["turn_count"] == 3,
                    "parent did not continue independently after fork")
        print("PASS background fork, old context recall, and parent isolation", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="run the real MCP stdio smoke test instead of offline tests")
    if parser.parse_args().live:
        with patch.object(sys, "dont_write_bytecode", True):
            asyncio.run(run_live())
    else:
        unittest.main(argv=[sys.argv[0]], verbosity=2)
