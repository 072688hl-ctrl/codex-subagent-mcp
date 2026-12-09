"""Persistent subagent registry and Codex native session reader."""

from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
import time
import uuid
from collections import deque
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from codex_runner import get_codex_home

REGISTRY_DIR = Path(
    os.environ.get("CODEX_SUBAGENT_STATE_DIR", str(Path.home() / ".codex-subagent-mcp"))
).expanduser()
REGISTRY_FILE = REGISTRY_DIR / "registry.db"
_BUSY_TIMEOUT_MS = 5000
_UNSET = object()
LOCAL_HOST = socket.gethostname().casefold()
ALLOW_NATIVE_SESSIONS = os.environ.get("CODEX_SUBAGENT_ALLOW_NATIVE_SESSIONS", "0") == "1"
UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.IGNORECASE
)


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _short_id(prefix: str = "cx") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:8]}"


def pid_is_dead(pid: Any) -> bool:
    """Return True only for positive local PIDs the OS can positively rule out."""
    if type(pid) is not int or not 0 < pid <= 0x7fffffff or pid == os.getpid():
        return False
    if os.name == "nt":
        import ctypes
        from ctypes import wintypes

        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() == 87  # ERROR_INVALID_PARAMETER. Access denied is inconclusive.
        try:
            code = wintypes.DWORD()
            return bool(kernel.GetExitCodeProcess(handle, ctypes.byref(code))) and code.value != 259
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        pass
    return False


class SubagentRegistry:
    """Stores managed Codex subagents, their metadata, and multi-turn summaries."""

    def __init__(self, path: Path | str = REGISTRY_FILE) -> None:
        path = Path(path)
        legacy_path = path if path.suffix.lower() == ".json" else path.with_suffix(".json")
        self.path = path.with_suffix(".db") if path.suffix.lower() == ".json" else path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect(create=True) as db, db:
            self._enable_wal(db)
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                if db.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
                    raise sqlite3.DatabaseError(f"Unrecognized registry structure in {self.path}")
                db.execute("""
                    CREATE TABLE subagents (
                        subagent_id TEXT NOT NULL PRIMARY KEY,
                        thread_id TEXT COLLATE NOCASE,
                        name TEXT,
                        entry TEXT NOT NULL
                    )
                """)
                db.execute("CREATE INDEX subagents_thread ON subagents (thread_id)")
                db.execute("CREATE INDEX subagents_name ON subagents (name)")
                self._migrate_legacy(db, legacy_path)
            elif version not in (1, 2, 3):
                raise sqlite3.DatabaseError(f"Unsupported registry schema version {version} in {self.path}")

            columns = [(row[1], row[2], row[3], row[5]) for row in db.execute("PRAGMA table_info(subagents)")]
            if columns != [
                ("subagent_id", "TEXT", 1, 1),
                ("thread_id", "TEXT", 0, 0),
                ("name", "TEXT", 0, 0),
                ("entry", "TEXT", 1, 0),
            ]:
                raise sqlite3.DatabaseError(f"Invalid subagents table in {self.path}")

            if version < 2:
                db.execute("""
                    CREATE TABLE IF NOT EXISTS active_runs (
                        run_id TEXT NOT NULL PRIMARY KEY,
                        subagent_id TEXT,
                        thread_id TEXT,
                        status TEXT NOT NULL,
                        mode TEXT NOT NULL,
                        ephemeral INTEGER NOT NULL DEFAULT 0,
                        started_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        finished_at TEXT,
                        pid INTEGER,
                        data TEXT NOT NULL
                    )
                """)
                db.execute("CREATE INDEX IF NOT EXISTS active_runs_status_updated ON active_runs (status, updated_at)")

            if version < 3:
                db.execute("CREATE TABLE ui_state (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL)")
                db.execute("CREATE TABLE cancel_requests (run_id TEXT PRIMARY KEY, requested_at TEXT NOT NULL)")
                # SQLite can scan this index backwards, including its implicit rowid tie-breaker.
                db.execute("CREATE INDEX active_runs_order ON active_runs ((status = 'running'), updated_at)")
                db.execute("PRAGMA user_version = 3")

            columns = [(row[1], row[2], row[3], row[5]) for row in db.execute("PRAGMA table_info(active_runs)")]
            if columns != [
                ("run_id", "TEXT", 1, 1),
                ("subagent_id", "TEXT", 0, 0),
                ("thread_id", "TEXT", 0, 0),
                ("status", "TEXT", 1, 0),
                ("mode", "TEXT", 1, 0),
                ("ephemeral", "INTEGER", 1, 0),
                ("started_at", "TEXT", 1, 0),
                ("updated_at", "TEXT", 1, 0),
                ("finished_at", "TEXT", 0, 0),
                ("pid", "INTEGER", 0, 0),
                ("data", "TEXT", 1, 0),
            ]:
                raise sqlite3.DatabaseError(f"Invalid active_runs table in {self.path}")
        self.reconcile_running()

    @contextmanager
    def _connect(self, *, create: bool = False) -> Iterator[sqlite3.Connection]:
        # Only initialization can create a database. Reads and updates must surface a missing file.
        mode = "rwc" if create else "rw"
        with closing(sqlite3.connect(f"{self.path.absolute().as_uri()}?mode={mode}", uri=True)) as db:
            db.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
            yield db

    def _enable_wal(self, db: sqlite3.Connection) -> None:
        deadline = time.monotonic() + _BUSY_TIMEOUT_MS / 1000
        while True:
            try:
                mode = db.execute("PRAGMA journal_mode = WAL").fetchone()[0]
                break
            except sqlite3.OperationalError as exc:
                # SQLite can skip its busy handler when two openers try to switch journal mode.
                if "locked" not in str(exc).lower() or time.monotonic() >= deadline:
                    raise
                time.sleep(0.01)
        if mode != "wal":
            raise sqlite3.OperationalError(f"Cannot enable WAL for {self.path}")

    @staticmethod
    def _validate_entry(sid: str, entry: Any) -> None:
        if (
            not isinstance(entry, dict)
            or entry.get("subagent_id") != sid
            or not isinstance(entry.get("turns"), list)
            or not all(isinstance(turn, dict) for turn in entry["turns"])
            or not isinstance(entry.get("total_usage"), dict)
            or not isinstance(entry.get("updated_at", ""), str)
            or (entry.get("thread_id") is not None and not isinstance(entry["thread_id"], str))
            or (entry.get("name") is not None and not isinstance(entry["name"], str))
        ):
            raise ValueError(f"Invalid registry entry for {sid!r}")

    @classmethod
    def _migrate_legacy(cls, db: sqlite3.Connection, legacy_path: Path) -> None:
        try:
            raw = legacy_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        try:
            data = json.loads(raw)
            if not isinstance(data, dict) or not isinstance(data.get("subagents"), dict):
                raise ValueError("Expected a subagents object")
            for sid, entry in data["subagents"].items():
                cls._validate_entry(sid, entry)
                cls._store(db, entry)
        except ValueError as exc:
            raise ValueError(f"Cannot migrate legacy registry {legacy_path}: {exc}") from exc

    @classmethod
    def _decode_entry(cls, row: tuple[str, str | None, str | None, str]) -> dict[str, Any]:
        sid, thread_id, name, raw = row
        try:
            entry = json.loads(raw)
            cls._validate_entry(sid, entry)
            if entry.get("thread_id") != thread_id or entry.get("name") != name:
                raise ValueError("Lookup columns do not match the stored entry")
        except (TypeError, ValueError) as exc:
            raise sqlite3.DatabaseError(f"Invalid registry entry for {sid!r}: {exc}") from exc
        return entry

    @staticmethod
    def _store(db: sqlite3.Connection, entry: dict[str, Any], *, update: bool = False) -> None:
        values = (entry.get("thread_id"), entry.get("name"), json.dumps(entry, ensure_ascii=False), entry["subagent_id"])
        if update:
            db.execute("UPDATE subagents SET thread_id = ?, name = ?, entry = ? WHERE subagent_id = ?", values)
        else:
            db.execute("INSERT INTO subagents (thread_id, name, entry, subagent_id) VALUES (?, ?, ?, ?)", values)

    @classmethod
    def _find(
        cls,
        db: sqlite3.Connection,
        subagent_id: str | None,
        thread_id: str | None,
        name: str | None = None,
    ) -> dict[str, Any] | None:
        row = db.execute(
            """
            SELECT subagent_id, thread_id, name, entry FROM subagents
            WHERE subagent_id = ?1 OR thread_id = ?2 OR name = ?3
            ORDER BY CASE WHEN subagent_id = ?1 THEN 0 WHEN thread_id = ?2 THEN 1 ELSE 2 END, rowid
            LIMIT 1
            """,
            (subagent_id, thread_id, name),
        ).fetchone()
        return cls._decode_entry(row) if row is not None else None

    def resolve(self, identifier: str) -> dict[str, Any] | None:
        """Look up a subagent by subagent_id, name, or Codex thread_id."""
        with self._connect() as db:
            return self._find(db, identifier, identifier, identifier or None)

    def create_or_update(
        self,
        *,
        subagent_id: str | None = None,
        thread_id: str | None,
        name: str | None = None,
        role: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        sandbox: str | None = None,
        cwd: str | None = None,
        parent_subagent_id: str | None = None,
        parent_thread_id: str | None = None,
        ephemeral: bool = False,
        turn_record: dict[str, Any] | None = None,
        new_thread: bool = False,
        pending_recovery: Any = _UNSET,
        add_dirs: list[str] | None = None,
    ) -> dict[str, Any]:
        with self._connect() as db, db:
            if not ephemeral:
                db.execute("BEGIN IMMEDIATE")
            existing = self._find(db, subagent_id or None, thread_id or None)
            if new_thread and existing is not None:
                raise ValueError(f"Fork thread {thread_id!r} is already registered")

            now = utc_now()
            update = existing is not None
            if existing is None:
                sid = subagent_id or _short_id("cx")
                existing = {
                    "subagent_id": sid,
                    "name": name or sid,
                    "role": role or "Codex Subagent",
                    "thread_id": thread_id,
                    "parent_subagent_id": parent_subagent_id,
                    "parent_thread_id": parent_thread_id,
                    "model": model,
                    "reasoning_effort": reasoning_effort,
                    "sandbox": sandbox,
                    "cwd": cwd,
                    "ephemeral": ephemeral,
                    "created_at": now,
                    "updated_at": now,
                    "turn_count": 0,
                    "total_usage": {
                        "input_tokens": 0,
                        "cached_input_tokens": 0,
                        "output_tokens": 0,
                        "reasoning_output_tokens": 0,
                    },
                    "turns": [],
                }
            else:
                existing["updated_at"] = now
                updates = {
                    "thread_id": thread_id,
                    "name": name,
                    "role": role,
                    "model": model,
                    "reasoning_effort": reasoning_effort,
                    "sandbox": sandbox,
                    "cwd": cwd,
                }
                existing.update({key: value for key, value in updates.items() if value})

            if add_dirs is not None:
                existing["add_dirs"] = list(add_dirs)

            if turn_record:
                existing["turns"].append(turn_record)
                existing["turn_count"] = len(existing["turns"])
                usage = turn_record.get("usage") or {}
                totals = existing["total_usage"]
                for key in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens"):
                    if isinstance(usage.get(key), int):
                        totals[key] = totals.get(key, 0) + usage[key]

            if pending_recovery is None:
                existing.pop("pending_recovery", None)
            elif pending_recovery is not _UNSET:
                existing["pending_recovery"] = pending_recovery

            if not ephemeral:
                self._store(db, existing, update=update)
            return existing

    def list_all(self, limit: int = 50) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("SELECT subagent_id, thread_id, name, entry FROM subagents ORDER BY rowid")
            entries = [self._decode_entry(row) for row in rows]
        entries.sort(key=lambda e: e.get("updated_at", ""), reverse=True)
        result = []
        for e in entries[:limit]:
            last_turn = e["turns"][-1] if e.get("turns") else None
            result.append(
                {
                    "subagent_id": e["subagent_id"],
                    "name": e.get("name"),
                    "role": e.get("role"),
                    "thread_id": e.get("thread_id"),
                    "parent_subagent_id": e.get("parent_subagent_id"),
                    "model": e.get("model"),
                    "reasoning_effort": e.get("reasoning_effort"),
                    "sandbox": e.get("sandbox"),
                    "cwd": e.get("cwd"),
                    "add_dirs": e.get("add_dirs") or [],
                    "has_pending_recovery": bool(e.get("pending_recovery")),
                    "turn_count": e.get("turn_count", 0),
                    "total_usage": e.get("total_usage"),
                    "created_at": e.get("created_at"),
                    "updated_at": e.get("updated_at"),
                    "last_prompt_preview": (last_turn.get("prompt_preview") if last_turn else None),
                    "last_ok": (last_turn.get("ok") if last_turn else None),
                }
            )
        return result

    @staticmethod
    def _decode_active_run(run_id: str, raw: str) -> dict[str, Any]:
        try:
            snapshot = json.loads(raw)
            if not isinstance(snapshot, dict) or snapshot.get("run_id") != run_id:
                raise ValueError("Expected a snapshot with a matching run_id")
        except (TypeError, ValueError, RecursionError) as exc:
            raise sqlite3.DatabaseError(f"Invalid active run snapshot for {run_id!r}: {exc}") from exc
        return snapshot

    def upsert_active_run(self, snapshot: dict[str, Any], *, max_completed: int = 100) -> None:
        """Publish a run snapshot and retain the newest terminal snapshots."""
        status = snapshot["status"]
        ephemeral = bool(snapshot.get("ephemeral"))
        data = snapshot
        if ephemeral:
            # Only operational metadata may be persisted for an ephemeral run.
            fields = (
                "run_id", "subagent_id", "thread_id", "status", "mode", "ephemeral",
                "started_at", "updated_at", "finished_at", "pid", "elapsed_seconds",
                "duration_seconds", "ok", "exit_code", "resumable", "owner_id", "owner_host", "sequence",
            )
            data = {key: snapshot[key] for key in fields if key in snapshot}
            progress = snapshot.get("progress")
            if isinstance(progress, dict):
                progress_fields = (
                    "thread_id", "last_event_type", "event_count", "messages_count",
                    "commands_count", "file_changes_count", "errors_count", "warnings_count",
                )
                data["progress"] = {
                    key: progress[key] for key in progress_fields
                    if key in progress and (key in ("thread_id", "last_event_type") or isinstance(progress[key], int))
                }

        values = (
            snapshot["run_id"], snapshot.get("subagent_id"), snapshot.get("thread_id"),
            status, snapshot["mode"], int(ephemeral), snapshot["started_at"], snapshot["updated_at"],
            snapshot.get("finished_at"), snapshot.get("pid"), json.dumps(data, ensure_ascii=False),
        )
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                """
                INSERT INTO active_runs (
                    run_id, subagent_id, thread_id, status, mode, ephemeral,
                    started_at, updated_at, finished_at, pid, data
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (run_id) DO UPDATE SET
                    subagent_id = excluded.subagent_id,
                    thread_id = excluded.thread_id,
                    status = excluded.status,
                    mode = excluded.mode,
                    ephemeral = excluded.ephemeral,
                    started_at = excluded.started_at,
                    updated_at = excluded.updated_at,
                    finished_at = excluded.finished_at,
                    pid = excluded.pid,
                    data = excluded.data
                WHERE active_runs.status = 'running' AND (
                    excluded.status != 'running' OR
                    coalesce(json_extract(excluded.data, '$.sequence'), 0) >=
                    coalesce(json_extract(active_runs.data, '$.sequence'), 0)
                )
                """,
                values,
            )
            if status != "running":
                db.execute("DELETE FROM cancel_requests WHERE run_id = ?", (snapshot["run_id"],))
                db.execute(
                    """
                    DELETE FROM active_runs WHERE rowid IN (
                        SELECT rowid FROM active_runs WHERE status != 'running'
                        ORDER BY updated_at DESC, rowid DESC LIMIT -1 OFFSET ?
                    )
                    """,
                    (max(0, max_completed),),
                )

    def reconcile_running(self) -> None:
        with self._connect() as db:
            owners = db.execute("SELECT DISTINCT pid FROM active_runs WHERE status = 'running' AND pid IS NOT NULL").fetchall()
            for (pid,) in owners:
                if pid_is_dead(pid):
                    for (run_id,) in db.execute("SELECT run_id FROM active_runs WHERE status = 'running' AND pid = ?", (pid,)).fetchall():
                        self.get_active_run(run_id)

    def list_active_runs(self, limit: int = 100) -> list[dict[str, Any]]:
        self.reconcile_running()
        with self._connect() as db:
            rows = db.execute(
                """
                SELECT run_id, data FROM active_runs
                ORDER BY (status = 'running') DESC, updated_at DESC, rowid DESC LIMIT ?
                """,
                (max(0, limit),),
            ).fetchall()
        return [self._decode_active_run(*row) for row in rows]

    def get_active_run(self, run_id: str, *, orphan_status: str = "failed") -> dict[str, Any] | None:
        with self._connect() as db, db:
            row = db.execute("SELECT run_id, data FROM active_runs WHERE run_id = ?", (run_id,)).fetchone()
            if row is None:
                return None
            snapshot = self._decode_active_run(*row)
            if (snapshot["status"] != "running" or snapshot.get("owner_host", LOCAL_HOST) != LOCAL_HOST
                    or not pid_is_dead(snapshot.get("pid"))):
                return snapshot
            # A legacy v2 local row may have a PID but no owner_id. Never infer death from age.
            db.execute("BEGIN IMMEDIATE")
            requested = db.execute("SELECT 1 FROM cancel_requests WHERE run_id = ?", (run_id,)).fetchone()
            status = "cancelled" if requested or orphan_status == "cancelled" else "failed"
            now = utc_now()
            snapshot.update(status=status, ok=False, updated_at=now, finished_at=now)
            if not snapshot.get("ephemeral"):
                snapshot["errors"] = ["The MCP server process that owned this run exited."]
            changed = db.execute("""UPDATE active_runs SET status=?, updated_at=?, finished_at=?, data=?
                WHERE run_id=? AND status='running' AND data=?""",
                (status, now, now, json.dumps(snapshot, ensure_ascii=False), run_id, row[1]))
            if changed.rowcount:
                db.execute("DELETE FROM cancel_requests WHERE run_id=?", (run_id,))
                return snapshot
            latest = db.execute("SELECT run_id, data FROM active_runs WHERE run_id=?", (run_id,)).fetchone()
            return self._decode_active_run(*latest) if latest else None

    def request_cancel(self, run_id: str) -> None:
        with self._connect() as db, db:
            db.execute("""INSERT OR IGNORE INTO cancel_requests SELECT run_id, ? FROM active_runs
                          WHERE run_id = ? AND status = 'running'""", (utc_now(), run_id))

    def cancel_requested(self, run_id: str) -> bool:
        with self._connect() as db:
            return db.execute("SELECT 1 FROM cancel_requests WHERE run_id=?", (run_id,)).fetchone() is not None

    def monitor_state(self, value: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._connect() as db, db:
            if value is not None:
                encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
                if len(encoded.encode("utf-8")) >= 16 * 1024:
                    raise ValueError("Monitor state must be smaller than 16 KiB of UTF-8 JSON.")
                db.execute("INSERT OR REPLACE INTO ui_state VALUES ('monitor_v1', ?, ?)", (encoded, utc_now()))
                return value
            row = db.execute("SELECT value FROM ui_state WHERE key='monitor_v1'").fetchone()
            return json.loads(row[0]) if row else {}

    def rename(self, subagent_id: str, name: str) -> bool:
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            entry = self._find(db, subagent_id, None)
            if entry is None:
                return False
            entry.update(name=name, updated_at=utc_now())
            self._store(db, entry, update=True)
            return True

    def has_running_subagent(self, subagent_id: str) -> bool:
        with self._connect() as db:
            rows = db.execute("SELECT run_id FROM active_runs WHERE subagent_id=? AND status='running'", (subagent_id,)).fetchall()
        return any((self.get_active_run(rid) or {}).get("status") == "running" for (rid,) in rows)

    def delete(self, identifier: str) -> dict[str, Any] | None:
        with self._connect() as db, db:
            db.execute("BEGIN IMMEDIATE")
            target = self._find(db, identifier, identifier, identifier or None)
            if target is not None:
                sid = target["subagent_id"]
                if db.execute("SELECT 1 FROM active_runs WHERE subagent_id=? AND status='running'", (sid,)).fetchone():
                    raise ValueError("Cancel the active run before deleting this subagent.")
                db.execute("DELETE FROM active_runs WHERE subagent_id=? AND status!='running'", (sid,))
                db.execute("DELETE FROM subagents WHERE subagent_id=?", (sid,))
            return target


def list_native_codex_sessions(limit: int = 20) -> list[dict[str, Any]]:
    """Scan ~/.codex/sessions for recent native Codex rollout JSONL sessions."""
    sessions_dir = get_codex_home() / "sessions"
    if not sessions_dir.is_dir():
        return []

    files = sorted(
        sessions_dir.rglob("*.jsonl"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    items: list[dict[str, Any]] = []
    for fpath in files[:limit]:
        uuids = UUID_RE.findall(fpath.name)
        thread_id = uuids[-1] if uuids else None
        meta = _peek_native_session_meta(fpath)
        items.append(
            {
                "thread_id": meta.get("thread_id") or thread_id,
                "file": str(fpath),
                "size_bytes": fpath.stat().st_size,
                "modified_at": datetime.fromtimestamp(
                    fpath.stat().st_mtime, tz=timezone.utc
                ).isoformat(),
                "cwd": meta.get("cwd"),
                "model": meta.get("model"),
                "first_user_preview": meta.get("first_user_preview"),
            }
        )
    return items


def _peek_native_session_meta(
    fpath: Path, max_lines: int = 60, *, include_user_preview: bool = True
) -> dict[str, Any]:
    meta: dict[str, Any] = {}
    try:
        with fpath.open("r", encoding="utf-8", errors="replace") as f:
            for idx, line in enumerate(f):
                if idx >= max_lines:
                    break
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if obj.get("type") == "session_meta":
                    payload = obj.get("payload") or {}
                    meta["thread_id"] = payload.get("id") or meta.get("thread_id")
                    meta["cwd"] = payload.get("cwd") or meta.get("cwd")
                    meta["model"] = payload.get("model") or meta.get("model")
                elif obj.get("type") == "turn_context":
                    payload = obj.get("payload") or {}
                    meta["cwd"] = meta.get("cwd") or payload.get("cwd")
                    meta["model"] = meta.get("model") or payload.get("model")
                elif include_user_preview and obj.get("type") == "event_msg" and not meta.get("first_user_preview"):
                    payload = obj.get("payload") or {}
                    if payload.get("type") == "user_message" and payload.get("message"):
                        msg = str(payload["message"]).strip()
                        meta["first_user_preview"] = msg[:200] + ("..." if len(msg) > 200 else "")
    except Exception:
        pass
    return meta


def _native_session_file(thread_id: str) -> Path | None:
    if not UUID_RE.fullmatch(thread_id):
        return None

    sessions_dir = get_codex_home() / "sessions"
    if not sessions_dir.is_dir():
        return None

    thread_id = thread_id.lower()
    suffix = f"-{thread_id}"
    matches = (
        path for path in sessions_dir.rglob("*.jsonl")
        if path.stem.lower() == thread_id or path.stem.lower().endswith(suffix)
    )
    return max(
        matches,
        key=lambda p: p.stat().st_mtime,
        default=None,
    )


def read_native_session_metadata(thread_id: str) -> dict[str, Any] | None:
    """Look up a native session by UUID and return its metadata."""
    fpath = _native_session_file(thread_id)
    if fpath is None:
        return None
    meta = _peek_native_session_meta(fpath, include_user_preview=False)
    return {"thread_id": thread_id, "cwd": meta.get("cwd"), "model": meta.get("model"), "file": str(fpath)}


def _native_messages(fpath: Path) -> Iterator[dict[str, str]]:
    try:
        with fpath.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if obj.get("type") == "event_msg":
                    payload = obj.get("payload") or {}
                    ptype = payload.get("type")
                    if ptype == "user_message" and payload.get("message"):
                        yield {"role": "user", "text": str(payload["message"])[:1500]}
                    elif ptype == "agent_message" and payload.get("message"):
                        yield {"role": "assistant", "text": str(payload["message"])[:1500]}
    except OSError:
        pass


def read_native_session_messages(thread_id: str, max_messages: int = 20) -> list[dict[str, Any]]:
    fpath = _native_session_file(thread_id) if max_messages > 0 else None
    return list(deque(_native_messages(fpath), maxlen=max_messages)) if fpath else []


def read_native_session_page(thread_id: str, count: int, before: int | None) -> dict | None:
    fpath = _native_session_file(thread_id)
    if fpath is None:
        return None
    messages: deque = deque()
    total = used = 0
    for msg in _native_messages(fpath):
        if not total or msg["role"] == "user":
            total += 1
        if before is not None and total >= before:
            continue
        text = json.dumps(msg, ensure_ascii=False)
        cost = len(json.dumps(text, ensure_ascii=False).encode("utf-8")) + 4
        messages.append((total, cost, msg))
        used += cost
        while messages and (messages[0][0] <= total - count or used > 690 * 1024):
            used -= messages.popleft()[1]
    oldest = messages[0][0] if messages else None
    return {"found": True, "source": "native_codex_session", "thread_id": thread_id, "total_turns": total,
            "oldest_turn_ordinal": oldest, "has_more_turns": oldest > 1 if oldest else bool(min(total, (before or total + 1) - 1)),
            "messages": [msg for _, _, msg in messages]}
