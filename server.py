"""Codex Subagent MCP Server.

Exposes the local Codex CLI as stateful, high-precision subagents with:
- Structured context handoff (role, system instructions, extra context, files, images, JSON schema)
- Dynamic model & reasoning effort discovery and per-turn switching
- Full multi-turn conversation continuity (resume) and context branching (fork)
- Synchronous and parallel background execution (spawn/send/fork/review + poll/wait/cancel)
- Persistent subagent registry & native Codex session inspection
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
import typing
import uuid
from contextlib import asynccontextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any
from weakref import WeakValueDictionary

_THIS_DIR = str(Path(__file__).resolve().parent)
if _THIS_DIR not in sys.path:
    sys.path.insert(0, _THIS_DIR)

import anyio
import anyio.lowlevel
import mcp.types as mcp_types
from mcp.server.fastmcp import FastMCP
from mcp.server.lowlevel.server import request_ctx
from mcp.server.session import ServerSession
from mcp.shared.context import RequestContext
from mcp.shared.exceptions import McpError
from mcp.shared.session import RequestResponder
from pydantic import ValidationError

try:
    from mcp.shared.message import SessionMessage
except ImportError:  # MCP 1.2 transports carry bare JSONRPCMessage objects.
    SessionMessage = None

from codex_runner import (
    DEFAULT_EFFORT,
    DEFAULT_SANDBOX,
    DEFAULT_TIMEOUT,
    CodexEventAccumulator,
    CodexRunResult,
    build_handoff_prompt,
    delete_codex_session,
    execute_codex,
    list_available_models,
    redact_secrets,
    resolve_model,
    resolve_effective_add_dirs,
    resolve_run_path,
    validate_run_options,
)
from mcp_app_bridge import (
    APP_ONLY_META,
    MODEL_AND_APP_META,
    MONITOR_ENTRYPOINT_META,
    install_mcp_app_support,
)
from state_store import (
    ALLOW_NATIVE_SESSIONS,
    LOCAL_HOST,
    UUID_RE,
    SubagentRegistry,
    list_native_codex_sessions,
    read_native_session_messages,
    read_native_session_metadata,
    utc_now,
)

_SERVER_INSTRUCTIONS = (
    "Invoke local Codex CLI instances as stateful, high-precision subagents. "
    "Use `codex_list_models` to discover available models and reasoning efforts, "
    "`codex_spawn` to start a new subagent, `codex_send` to continue an existing subagent "
    "(retaining full conversation context while optionally switching model/effort), "
    "`codex_fork` to branch from an existing session, `codex_review` for code reviews, "
    "and `codex_wait`/`codex_poll`/`codex_cancel` when running subagents in parallel with `background=True`. "
    "When launching background or multiple Codex subagents, you can call `codex_open_monitor()` once "
    "to open or refresh the Codex Subagents auxiliary pane. Users can view live progress, inspect each "
    "subagent, cancel runs, and resume with a different model. "
    "On Windows, for work that needs access to system directories, COM, or global databases, use "
    '`sandbox="danger-full-access"` when deployment policy permits, or supply `add_dirs` for additional directories.'
)

mcp = FastMCP("codex-subagent", log_level="WARNING", instructions=_SERVER_INSTRUCTIONS)

registry = SubagentRegistry()
_OWNER_ID = uuid.uuid4().hex


@dataclass
class ActiveRun:
    run_id: str
    mode: str
    subagent_id: str | None
    ephemeral: bool = False
    details: dict[str, Any] = field(default_factory=dict)
    started_at: str = field(default_factory=utc_now)
    started_mono: float = field(default_factory=time.monotonic)
    status: str = "running"  # running | completed | failed | cancelled
    accumulator: CodexEventAccumulator | None = None
    process: asyncio.subprocess.Process | None = None
    task: asyncio.Task[dict[str, Any]] | None = None
    result_payload: dict[str, Any] | None = None
    finished_at: str | None = None
    session_id: str | None = None
    sequence: int = 0
    updated_at: str = field(default_factory=utc_now)
    progress_dirty: bool = False
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    watchdog: asyncio.Task | None = None
    cancel_requested: bool = False
    finalizing: bool = False

    @property
    def thread_id(self) -> str | None:
        if self.result_payload is not None:
            return self.result_payload.get("thread_id")
        thread_id = self.accumulator.thread_id if self.accumulator else None
        if self.mode == "fork" and thread_id and thread_id.lower() == (self.session_id or "").lower():
            return None
        return thread_id

    def summary(self) -> dict[str, Any]:
        elapsed = round(time.monotonic() - self.started_mono, 2)
        out: dict[str, Any] = {
            "run_id": self.run_id,
            "status": self.status,
            "mode": self.mode,
            "subagent_id": self.subagent_id,
            "thread_id": self.thread_id,
            "started_at": self.started_at,
            "owner_id": _OWNER_ID,
            "owner_host": LOCAL_HOST,
            "pid": os.getpid(),
            "updated_at": self.updated_at,
            "sequence": self.sequence,
            "finished_at": self.finished_at,
            "elapsed_seconds": elapsed,
        }
        if self.result_payload:
            for key in ("ok", "exit_code", "duration_seconds", "resumable"):
                if key in self.result_payload:
                    out[key] = self.result_payload[key]
        if self.ephemeral:
            out["ephemeral"] = True
        else:
            out.update(self.details)
            if self.accumulator is not None:
                out["progress"] = self.accumulator.snapshot()
                if self.mode == "fork":
                    out["progress"]["thread_id"] = self.thread_id
        return out


MAX_COMPLETED_RUNS = 100
_runs: dict[str, ActiveRun] = {}
_session_locks: WeakValueDictionary[tuple[str, str | None], asyncio.Lock] = WeakValueDictionary()


def _session_lock(thread_id: str | None, subagent_id: str | None) -> asyncio.Lock:
    key = ("thread", thread_id.lower()) if thread_id else ("subagent", subagent_id)
    return _session_locks.setdefault(key, asyncio.Lock())


def _resolve_locked_session(subagent_id: str | None, thread_id: str | None) -> dict[str, Any] | None:
    identifier = subagent_id or thread_id
    if identifier is None:
        raise ValueError("A subagent_id or thread_id is required")
    entry = registry.resolve(identifier)
    if subagent_id is not None and (entry is None or entry["subagent_id"] != subagent_id):
        raise ValueError(f"Managed subagent {subagent_id!r} was removed before this operation")
    if entry is not None and (entry.get("thread_id") or "").lower() != (thread_id or "").lower():
        raise ValueError(f"The recorded thread_id for {identifier!r} changed before this operation")
    return entry


_last_persistence_error = float("-inf")


def _log_persistence_error(run_id: str, exc: Exception) -> None:
    global _last_persistence_error
    now = time.monotonic()
    if now - _last_persistence_error >= 5:
        _last_persistence_error = now
        print(f"Registry I/O for {run_id}: {redact_secrets(str(exc))}", file=sys.stderr, flush=True)


async def _persist_run_snapshot(run: ActiveRun) -> None:
    run.sequence += 1
    run.updated_at = utc_now()
    try:
        await anyio.to_thread.run_sync(partial(registry.upsert_active_run, run.summary(), max_completed=MAX_COMPLETED_RUNS))
    except Exception as exc:
        run.progress_dirty = True
        _log_persistence_error(run.run_id, exc)


def _request_local_cancel(run: ActiveRun) -> None:
    if run.task and not run.task.done() and not run.cancel_requested and not run.finalizing:
        run.cancel_requested = True
        run.task.cancel()


async def _watch_run(run: ActiveRun) -> None:
    while run.status == "running":
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(run.wake.wait(), timeout=0.5)
        run.wake.clear()
        if run.status != "running":
            return
        if run.progress_dirty:
            run.progress_dirty = False
            await _persist_run_snapshot(run)
        try:
            if await anyio.to_thread.run_sync(registry.cancel_requested, run.run_id):
                _request_local_cancel(run)
        except Exception as exc:
            _log_persistence_error(run.run_id, exc)


async def _finish_run(run: ActiveRun, payload: dict[str, Any]) -> None:
    run.status = payload["status"]
    run.finished_at = utc_now()
    run.process = None
    if run.ephemeral:
        run.accumulator = None
        run.result_payload = {
            "run_id": run.run_id,
            "status": run.status,
            "ok": payload["ok"],
            "subagent_id": run.subagent_id,
            "thread_id": payload.get("thread_id"),
            "exit_code": payload.get("exit_code"),
            "duration_seconds": payload.get("duration_seconds"),
            "ephemeral": True,
        }
    else:
        run.result_payload = payload

    run.wake.set()
    if run.watchdog:
        await run.watchdog
        run.watchdog = None
    await _persist_run_snapshot(run)
    run.task = None

    # Move this entry to the end so completed runs are ordered by completion.
    _runs.pop(run.run_id, None)
    _runs[run.run_id] = run
    completed = [rid for rid, entry in _runs.items() if entry.finished_at is not None]
    for rid in completed[:-MAX_COMPLETED_RUNS]:
        del _runs[rid]


def _error_payload(run: ActiveRun, status: str, error: str) -> dict[str, Any]:
    return {
        "run_id": run.run_id,
        "status": status,
        "ok": False,
        "subagent_id": run.subagent_id,
        "thread_id": run.thread_id,
        "errors": [error],
    }


def _is_allowed_native_session(identifier: str) -> bool:
    return ALLOW_NATIVE_SESSIONS and UUID_RE.fullmatch(identifier) is not None


def _preview(text: str | None, limit: int = 240) -> str:
    if not text:
        return ""
    s = " ".join(text.strip().split())
    return s if len(s) <= limit else s[:limit] + "..."


MAX_RECOVERY_ATTEMPTS = 3
MAX_RECOVERY_PROMPT_CHARS = 65536


def _truncate_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n[...truncated {len(text) - limit} chars...]"


def _build_pending_recovery(
    *,
    prev_recovery: dict[str, Any] | None,
    prompt: str | None,
    result: CodexRunResult,
    status: str,
) -> dict[str, Any]:
    prev_attempts = []
    if isinstance(prev_recovery, dict) and isinstance(prev_recovery.get("attempts"), list):
        prev_attempts = [a for a in prev_recovery["attempts"] if isinstance(a, dict)]

    attempt: dict[str, Any] = {
        "timestamp": utc_now(),
        "status": status,
        "model": result.model,
        "reasoning_effort": result.reasoning_effort,
        "errors": [redact_secrets(str(e)) for e in result.errors[:5]],
    }
    if prompt:
        attempt["prompt"] = _truncate_text(redact_secrets(prompt), MAX_RECOVERY_PROMPT_CHARS)
    if result.messages:
        attempt["partial_messages"] = [_truncate_text(redact_secrets(m), 2000) for m in result.messages[-5:]]
    if result.commands:
        attempt["commands_run"] = [
            {
                "command": redact_secrets(str(c.get("command") or "")),
                "exit_code": c.get("exit_code"),
                "status": c.get("status"),
                "output_preview": _truncate_text(redact_secrets(str(c.get("output_preview") or "")), 800),
            }
            for c in result.commands[-10:]
        ]
    if result.file_changes:
        attempt["file_changes"] = json.loads(redact_secrets(json.dumps(result.file_changes[-10:], ensure_ascii=False)))

    attempts = prev_attempts + [attempt]
    if len(attempts) > MAX_RECOVERY_ATTEMPTS:
        # Always keep the earliest uncompleted attempt (the original interrupted task) + most recent attempts.
        attempts = [attempts[0], *attempts[-(MAX_RECOVERY_ATTEMPTS - 1):]]
    return {"attempts": attempts}


def _prepend_recovery_context(prompt: str, pending_recovery: dict[str, Any]) -> str:
    attempts = pending_recovery.get("attempts") if isinstance(pending_recovery, dict) else None
    if not isinstance(attempts, list) or not attempts:
        return prompt

    lines = [
        "<interrupted_turn_recovery>",
        "The immediately preceding turn(s) in this subagent were interrupted before completion, so Codex CLI may have rolled back uncommitted turn history. Preserve all context below and continue without redoing already-completed work unless needed:",
    ]
    for idx, att in enumerate(attempts, start=1):
        model_label = att.get("model") or "unknown"
        status_label = att.get("status") or "failed"
        err_summary = "; ".join(str(e) for e in (att.get("errors") or [])[:3]) or "interrupted"
        lines.append(f'<interrupted_attempt index="{idx}" model="{model_label}" status="{status_label}" reason="{err_summary}">')
        if att.get("prompt"):
            lines.append("<interrupted_prompt>")
            lines.append(str(att["prompt"]))
            lines.append("</interrupted_prompt>")
        if att.get("partial_messages"):
            lines.append("<partial_assistant_messages>")
            for msg in att["partial_messages"]:
                lines.append(str(msg))
            lines.append("</partial_assistant_messages>")
        if att.get("commands_run"):
            lines.append("<commands_already_run>")
            for cmd in att["commands_run"]:
                lines.append(
                    f"- cmd={cmd.get('command')!r} status={cmd.get('status')} exit_code={cmd.get('exit_code')}"
                )
                if cmd.get("output_preview"):
                    lines.append(f"  output: {cmd['output_preview']}")
            lines.append("</commands_already_run>")
        if att.get("file_changes"):
            lines.append("<file_changes_already_applied>")
            lines.append(json.dumps(att["file_changes"], ensure_ascii=False))
            lines.append("</file_changes_already_applied>")
        lines.append("</interrupted_attempt>")
    lines.append("</interrupted_turn_recovery>")
    return redact_secrets("\n".join(lines)) + "\n\n" + prompt


def _record_turn(
    *,
    result: CodexRunResult,
    mode: str,
    prompt: str | None,
    full_prompt_text: str,
    subagent_id: str | None,
    name: str | None,
    role: str | None,
    status: str | None = None,
    parent_subagent_id: str | None = None,
    parent_thread_id: str | None = None,
    ephemeral: bool = False,
    pending_recovery: Any = None,
    update_recovery: bool = False,
    add_dirs: list[str] | None = None,
) -> dict[str, Any]:
    turn_record = {
        "timestamp": utc_now(),
        "mode": mode,
        "ok": result.ok,
        "status": "cancelled" if status == "cancelled" else ("completed" if result.ok else "failed"),
        "exit_code": result.exit_code,
        "model": result.model,
        "reasoning_effort": result.reasoning_effort,
        "sandbox": result.sandbox,
        "cwd": result.cwd,
        "duration_seconds": round(result.duration_seconds, 2),
        "prompt_preview": _preview(prompt, 400),
        "prompt_text": _truncate_text(full_prompt_text, 16384),
        "intermediate_messages": [_truncate_text(m, 4000) for m in result.messages[:-1][-8:]],
        "reasoning": [_truncate_text(r, 2000) for r in result.reasoning[-5:]],
        "final_message": result.final_message,
        "structured_output": result.structured_output,
        "commands_run": result.commands,
        "file_changes": result.file_changes,
        "usage": result.usage,
        "warnings": result.warnings,
        "errors": result.errors,
    }
    kwargs: dict[str, Any] = {}
    if update_recovery:
        kwargs["pending_recovery"] = pending_recovery
    if add_dirs is not None:
        kwargs["add_dirs"] = add_dirs
    entry = registry.create_or_update(
        subagent_id=subagent_id,
        thread_id=result.thread_id,
        name=name,
        role=role,
        model=result.model,
        reasoning_effort=result.reasoning_effort,
        sandbox=result.sandbox,
        cwd=result.cwd,
        parent_subagent_id=parent_subagent_id,
        parent_thread_id=parent_thread_id,
        ephemeral=ephemeral,
        turn_record=turn_record,
        new_thread=mode == "fork",
        **kwargs,
    )
    return entry


async def _launch_run(
    *,
    mode: str,
    prompt: str | None,
    raw_prompt_preview: str,
    subagent_id: str | None = None,
    resume_entry: dict[str, Any] | None = None,
    name: str | None = None,
    role: str | None = None,
    fork_role: str | None = None,
    parent_subagent_id: str | None = None,
    parent_thread_id: str | None = None,
    session_id: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    sandbox: str | None = None,
    cwd: str | None = None,
    worktree: bool = False,
    add_dirs: list[str] | None = None,
    system_instructions: str | None = None,
    extra_context: str | None = None,
    context_files: list[str] | None = None,
    inline_context_files: bool = False,
    images: list[str] | None = None,
    profile: str | None = None,
    config_overrides: dict[str, Any] | None = None,
    ephemeral: bool = False,
    skip_git_repo_check: bool = True,
    output_schema: dict[str, Any] | None = None,
    review_uncommitted: bool = False,
    review_base: str | None = None,
    review_commit: str | None = None,
    review_title: str | None = None,
    background: bool = False,
    timeout_seconds: int | None = None,
) -> dict[str, Any]:
    def _prepare(entry: dict[str, Any] | None) -> tuple[dict[str, Any], str | None, list[str] | None]:
        inherited = entry or {}
        effective_sandbox = sandbox or inherited.get("sandbox") or DEFAULT_SANDBOX
        effective_cwd = cwd or inherited.get("cwd")
        validate_run_options(effective_sandbox, profile, config_overrides)
        base = resolve_run_path(effective_cwd or ".", Path.cwd(), "cwd")
        if not base.is_dir():
            raise ValueError(f"cwd {str(base)!r} does not exist or is not a directory.")
        inherited_add_dirs = inherited.get("add_dirs") if add_dirs is None else add_dirs
        caller_dirs = [resolve_run_path(path, base, "add_dirs") for path in inherited_add_dirs or []]
        effective_add_dirs = resolve_effective_add_dirs(effective_sandbox, inherited_add_dirs, base)
        effective_images = [str(resolve_run_path(path, base, "images")) for path in images or []]
        effective_cwd = str(base) if effective_cwd else None
        base_handoff = None
        effective_prompt = None
        if prompt is not None:
            base_handoff = build_handoff_prompt(
                prompt,
                role=role if mode == "exec" else fork_role,
                system_instructions=system_instructions,
                extra_context=extra_context,
                context_files=context_files,
                inline_context_files=inline_context_files,
                cwd=effective_cwd,
                allowed_roots=[base, *caller_dirs],
            )
            effective_prompt = base_handoff
            if mode == "resume" and inherited.get("pending_recovery"):
                effective_prompt = _prepend_recovery_context(base_handoff, inherited["pending_recovery"])
        exec_options = {
            "prompt": effective_prompt,
            "model": resolve_model(model),
            "reasoning_effort": reasoning_effort or inherited.get("reasoning_effort") or (
                DEFAULT_EFFORT if mode == "resume" else None
            ),
            "sandbox": effective_sandbox,
            "cwd": effective_cwd,
            "add_dirs": effective_add_dirs,
            "images": effective_images,
        }
        caller_add_dirs = [str(path) for path in caller_dirs] if inherited_add_dirs is not None else None
        return exec_options, base_handoff, caller_add_dirs

    try:
        initial_options, initial_base_prompt, initial_caller_dirs = _prepare(resume_entry)
    except (OSError, RuntimeError, ValueError) as exc:
        return {"ok": False, "error": str(exc)}

    if resume_entry is not None:
        subagent_id = resume_entry["subagent_id"]
    full_prompt_text = prompt if prompt is not None else raw_prompt_preview
    run_id = f"run_{uuid.uuid4().hex[:10]}"
    acc = CodexEventAccumulator()
    run = ActiveRun(
        run_id=run_id,
        mode=mode,
        subagent_id=subagent_id,
        ephemeral=ephemeral,
        accumulator=acc,
        session_id=session_id,
    )

    def _update_details(entry: dict[str, Any] | None, options: dict[str, Any]) -> None:
        if entry is not None:
            run.subagent_id = entry["subagent_id"]
        if not ephemeral:
            run.details = {
                "name": entry.get("name") if entry is not None else name,
                "role": entry.get("role") if entry is not None else role,
                "model": options["model"],
                "reasoning_effort": options["reasoning_effort"],
                "sandbox": options["sandbox"],
                "cwd": options["cwd"],
                "prompt_preview": raw_prompt_preview,
                "prompt_text": _truncate_text(full_prompt_text, 16384),
            }

    _update_details(resume_entry, initial_options)
    with anyio.CancelScope(shield=True):
        await _persist_run_snapshot(run)
    _runs[run_id] = run

    def _on_proc(proc: asyncio.subprocess.Process) -> None:
        run.process = proc

    def _on_event(_accumulator: CodexEventAccumulator) -> None:
        run.progress_dirty = True
        if _accumulator.last_event_type == "thread.started":
            run.wake.set()

    async def _record_interrupted(
        *,
        status: str,
        error: str,
        entry: dict[str, Any] | None,
        options: dict[str, Any],
        base_prompt: str | None,
        caller_dirs: list[str] | None,
    ) -> dict[str, Any]:
        run.finalizing = True
        interrupted_thread = acc.thread_id or (session_id if mode == "resume" else None)
        if mode == "fork":
            interrupted_thread = None

        errors = list(acc.errors)
        if error and error not in errors:
            errors.append(error)

        interrupted_res = CodexRunResult(
            ok=False,
            exit_code=run.process.returncode if run.process is not None else None,
            thread_id=interrupted_thread,
            final_message=acc.final_message,
            messages=list(acc.messages),
            reasoning=list(acc.reasoning),
            commands=acc.commands,
            file_changes=list(acc.file_changes),
            mcp_calls=list(acc.mcp_calls),
            web_searches=list(acc.web_searches),
            warnings=list(acc.warnings),
            errors=errors,
            usage=dict(acc.usage),
            duration_seconds=time.monotonic() - run.started_mono,
            model=options.get("model"),
            reasoning_effort=options.get("reasoning_effort"),
            sandbox=options.get("sandbox"),
            cwd=options.get("cwd"),
        )

        recorded: dict[str, Any] = {}
        should_persist = (
            not ephemeral
            and mode != "fork"
            and (
                (mode == "resume" and entry is not None)
                or (mode != "resume" and bool(interrupted_thread))
            )
        )
        if should_persist:
            try:
                recovery = _build_pending_recovery(
                    prev_recovery=entry.get("pending_recovery") if entry is not None else None,
                    prompt=base_prompt,
                    result=interrupted_res,
                    status=status,
                )
                recorded = await anyio.to_thread.run_sync(partial(_record_turn,
                    result=interrupted_res,
                    mode=mode,
                    prompt=raw_prompt_preview,
                    full_prompt_text=full_prompt_text,
                    status=status,
                    subagent_id=run.subagent_id,
                    name=None if entry is not None else name,
                    role=entry.get("role") if entry is not None else role,
                    parent_subagent_id=parent_subagent_id,
                    parent_thread_id=parent_thread_id,
                    ephemeral=False,
                    pending_recovery=recovery,
                    update_recovery=True,
                    add_dirs=caller_dirs,
                ))
                run.subagent_id = recorded["subagent_id"]
            except Exception as rec_exc:
                _log_persistence_error(run_id, rec_exc)
                errors.append(f"Failed to persist interrupted checkpoint: {rec_exc}")

        resumable = bool(not ephemeral and run.subagent_id and interrupted_thread and mode != "fork")
        payload = {
            "run_id": run_id,
            "status": status,
            "subagent_id": run.subagent_id,
            "name": recorded.get("name") or (entry.get("name") if entry is not None else name),
            "role": recorded.get("role") or (entry.get("role") if entry is not None else role),
            "turn_count": recorded.get("turn_count"),
            "resumable": resumable,
            **interrupted_res.to_dict(include_command_outputs=True),
        }
        return payload

    async def _coro() -> dict[str, Any]:
        options = initial_options
        base_prompt = initial_base_prompt
        caller_dirs = initial_caller_dirs
        entry: dict[str, Any] | None = None
        try:
            lock = _session_lock(session_id, subagent_id) if mode == "resume" else nullcontext()
            async with lock:
                try:
                    if mode == "resume":
                        # Re-check a queued send after any earlier send or delete has finished.
                        entry = _resolve_locked_session(subagent_id, session_id)
                        if entry != resume_entry:
                            options, base_prompt, caller_dirs = _prepare(entry)
                            _update_details(entry, options)

                    res = await execute_codex(
                        mode=mode,
                        worktree=worktree,
                        profile=profile,
                        config_overrides=config_overrides,
                        ephemeral=ephemeral,
                        skip_git_repo_check=skip_git_repo_check,
                        output_schema=output_schema,
                        session_id=session_id,
                        review_uncommitted=review_uncommitted,
                        review_base=review_base,
                        review_commit=review_commit,
                        review_title=review_title,
                        timeout_seconds=timeout_seconds,
                        on_process_started=_on_proc,
                        accumulator=acc,
                        on_event=_on_event,
                        **options,
                    )
                    if mode == "fork" and (
                        not res.thread_id or not res.thread_id.strip()
                        or res.thread_id.lower() == (session_id or "").lower()
                    ):
                        if res.ok or not res.errors:
                            res.errors.append("Codex fork did not report a distinct new thread_id")
                        res.ok = False
                        res.thread_id = None

                    run.finalizing = True
                    recorded: dict[str, Any] = {}
                    unattached_resume = mode == "resume" and entry is None and not res.ok and not acc.thread_id
                    if (mode != "fork" or res.ok) and not unattached_resume:
                        if res.ok:
                            next_recovery = None
                            update_rec = not ephemeral
                        elif mode != "fork" and not ephemeral:
                            next_recovery = _build_pending_recovery(
                                prev_recovery=entry.get("pending_recovery") if entry is not None else None,
                                prompt=base_prompt,
                                result=res,
                                status="failed",
                            )
                            update_rec = True
                        else:
                            next_recovery = None
                            update_rec = False
                        recorded = await anyio.to_thread.run_sync(partial(_record_turn,
                            result=res,
                            mode=mode,
                            prompt=raw_prompt_preview,
                            full_prompt_text=full_prompt_text,
                            subagent_id=run.subagent_id,
                            name=None if entry is not None else name,
                            role=entry.get("role") if entry is not None else role,
                            parent_subagent_id=parent_subagent_id,
                            parent_thread_id=parent_thread_id,
                            ephemeral=ephemeral,
                            pending_recovery=next_recovery,
                            update_recovery=update_rec,
                            add_dirs=caller_dirs,
                        ))
                        run.subagent_id = recorded["subagent_id"]
                    resumable = bool(
                        not ephemeral
                        and run.subagent_id
                        and res.thread_id
                        and (mode != "fork" or res.ok)
                    )
                    payload = {
                        "run_id": run_id,
                        "status": "completed" if res.ok else "failed",
                        "subagent_id": run.subagent_id,
                        "name": recorded.get("name"),
                        "role": recorded.get("role"),
                        "turn_count": recorded.get("turn_count"),
                        "resumable": resumable,
                        **res.to_dict(include_command_outputs=True),
                    }
                except asyncio.CancelledError:
                    payload = await _record_interrupted(
                        status="cancelled",
                        error="Run cancelled",
                        entry=entry,
                        options=options,
                        base_prompt=base_prompt,
                        caller_dirs=caller_dirs,
                    )
                except Exception as exc:
                    payload = await _record_interrupted(
                        status="failed",
                        error=str(exc),
                        entry=entry,
                        options=options,
                        base_prompt=base_prompt,
                        caller_dirs=caller_dirs,
                    )
        except asyncio.CancelledError:
            payload = await _record_interrupted(
                status="cancelled",
                error="Run cancelled",
                entry=entry,
                options=options,
                base_prompt=base_prompt,
                caller_dirs=caller_dirs,
            )
        except Exception as exc:
            payload = await _record_interrupted(
                status="failed",
                error=str(exc),
                entry=entry,
                options=options,
                base_prompt=base_prompt,
                caller_dirs=caller_dirs,
            )

        await _finish_run(run, payload)
        return payload

    task = asyncio.create_task(_coro())
    run.task = task
    run.watchdog = asyncio.create_task(_watch_run(run))

    if background:
        # Yield briefly so the subprocess can spawn immediately
        await asyncio.sleep(0.05)
        return {
            "run_id": run_id,
            "status": run.status,
            "background": True,
            "subagent_id": run.subagent_id,
            "model": initial_options["model"],
            "reasoning_effort": initial_options["reasoning_effort"],
            "sandbox": initial_options["sandbox"],
            "cwd": initial_options["cwd"],
            "hint": "Call `codex_poll(run_id)` for live progress or `codex_wait([run_id])` to await completion.",
        }

    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with anyio.CancelScope(shield=True):
            await codex_cancel(run_id)
        raise


@mcp.tool()
def codex_list_models(query: str | None = None) -> dict[str, Any]:
    """List available Codex models, their slugs, display names, and supported reasoning efforts.

    Args:
        query: Optional case-insensitive filter on slug, name or description.
    """
    return list_available_models(query=query)


@mcp.tool()
async def codex_spawn(
    prompt: str,
    role: str = "Codex Subagent",
    name: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    cwd: str | None = None,
    sandbox: str | None = None,
    worktree: bool = False,
    add_dirs: list[str] | None = None,
    system_instructions: str | None = None,
    extra_context: str | None = None,
    context_files: list[str] | None = None,
    inline_context_files: bool = False,
    images: list[str] | None = None,
    output_schema: dict[str, Any] | None = None,
    config_overrides: dict[str, Any] | None = None,
    profile: str | None = None,
    ephemeral: bool = False,
    background: bool = False,
    timeout_seconds: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Launch a new Codex CLI subagent with structured context handoff.

    Args:
        prompt: The task/instructions for the subagent.
        role: Short job-title description (e.g. "Codebase Researcher", "Backend Debugger").
        name: Optional human-readable alias to reference this subagent in later turns.
        model: Optional model slug. Omit to use the deployment or Codex default.
        reasoning_effort: Reasoning effort (e.g. "low", "medium", "high", "xhigh", "max", "ultra").
        cwd: Working directory for the subagent.
        sandbox: Sandbox policy: "read-only", "workspace-write", or "danger-full-access".
        worktree: If True, run in an isolated managed Git worktree.
        add_dirs: Additional writable directories alongside `cwd`.
        system_instructions: Role-specific behavioral constraints or output formatting rules.
        extra_context: Background facts, decisions, or summaries from the parent conversation.
        context_files: List of local file paths relevant to the task.
        inline_context_files: If True, embed file contents within the per-file and total byte limits. Otherwise pass file paths.
        images: Local image file paths to attach natively via `-i`.
        output_schema: Optional JSON Schema object enforcing a strictly structured JSON final response.
        config_overrides: Optional dict of Codex `-c key=value` overrides.
        profile: Optional Codex config profile name when unsafe overrides are enabled.
        ephemeral: Use an ephemeral Codex session and retain only redacted run status in the registry.
        background: If True, return `run_id` immediately so multiple subagents can run in parallel.
        timeout_seconds: Max execution time in seconds before terminating.
    """
    eff_effort = reasoning_effort or DEFAULT_EFFORT

    return await _launch_run(
        mode="exec",
        prompt=prompt,
        raw_prompt_preview=_preview(prompt, 400),
        name=name,
        role=role,
        model=model,
        reasoning_effort=eff_effort,
        sandbox=sandbox,
        cwd=cwd,
        worktree=worktree,
        add_dirs=add_dirs,
        system_instructions=system_instructions,
        extra_context=extra_context,
        context_files=context_files,
        inline_context_files=inline_context_files,
        images=images,
        profile=profile,
        config_overrides=config_overrides,
        ephemeral=ephemeral,
        output_schema=output_schema,
        background=background,
        timeout_seconds=timeout_seconds,
    )


@mcp.tool()
async def codex_send(
    subagent_id: str,
    prompt: str,
    model: str | None = None,
    reasoning_effort: str | None = None,
    sandbox: str | None = None,
    cwd: str | None = None,
    extra_context: str | None = None,
    context_files: list[str] | None = None,
    inline_context_files: bool = False,
    images: list[str] | None = None,
    output_schema: dict[str, Any] | None = None,
    config_overrides: dict[str, Any] | None = None,
    background: bool = False,
    timeout_seconds: int = DEFAULT_TIMEOUT,
    add_dirs: list[str] | None = None,
) -> dict[str, Any]:
    """Continue an existing Codex subagent conversation, preserving full history context.

    Supports switching `model` or `reasoning_effort` mid-conversation. Accepts an unmanaged
    native `thread_id` (UUID) when native session access is enabled in the deployment.

    Args:
        subagent_id: Managed `subagent_id`, subagent `name`, or native Codex `thread_id`.
        prompt: Follow-up message or task.
        model: Optional model override for this turn. Omit to use the configured default.
        reasoning_effort: Optional reasoning effort override for this turn.
        sandbox: Optional sandbox override for this turn.
        cwd: Optional working directory override.
        extra_context: Additional context from parent session for this turn.
        context_files: Relevant file paths for this turn.
        inline_context_files: If True, embed file contents into this turn's prompt.
        images: Image paths to attach to this turn.
        output_schema: Optional JSON Schema object for structured output on this turn.
        config_overrides: Optional dict of Codex `-c key=value` overrides.
        background: If True, run asynchronously and return `run_id`.
        timeout_seconds: Max execution time in seconds.
        add_dirs: Additional writable directories. Omit to inherit or pass an empty list to clear them.
    """
    entry = registry.resolve(subagent_id)
    if entry:
        thread_id = entry.get("thread_id")
        if not thread_id:
            return {"ok": False, "error": f"Subagent {subagent_id!r} has no recorded thread_id."}
    elif _is_allowed_native_session(subagent_id):
        thread_id = subagent_id
    else:
        return {"ok": False, "error": f"No managed subagent found for {subagent_id!r}."}

    return await _launch_run(
        mode="resume",
        session_id=thread_id,
        prompt=prompt,
        raw_prompt_preview=_preview(prompt, 400),
        resume_entry=entry,
        role="Attached Native Codex Session",
        model=model,
        reasoning_effort=reasoning_effort,
        sandbox=sandbox,
        cwd=cwd,
        add_dirs=add_dirs,
        extra_context=extra_context,
        context_files=context_files,
        inline_context_files=inline_context_files,
        images=images,
        config_overrides=config_overrides,
        output_schema=output_schema,
        background=background,
        timeout_seconds=timeout_seconds,
    )


@mcp.tool()
async def codex_fork(
    source_id: str,
    prompt: str,
    role: str | None = None,
    name: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    sandbox: str | None = None,
    cwd: str | None = None,
    worktree: bool = False,
    images: list[str] | None = None,
    output_schema: dict[str, Any] | None = None,
    config_overrides: dict[str, Any] | None = None,
    background: bool = False,
    timeout_seconds: int = DEFAULT_TIMEOUT,
    *,
    system_instructions: str | None = None,
    add_dirs: list[str] | None = None,
) -> dict[str, Any]:
    """Fork a managed subagent or an enabled native session into an independent branch.

    The new branch inherits the full conversation history up to this point without mutating
    the original thread—ideal for comparing alternative approaches or different models.

    Args:
        source_id: Source `subagent_id`, `name`, or native Codex `thread_id`.
        prompt: Prompt to send on the newly forked branch.
        role: Optional role for the forked subagent.
        name: Optional alias for the forked subagent.
        model: Optional model for the forked branch.
        reasoning_effort: Optional reasoning effort override.
        sandbox: Optional sandbox policy override.
        cwd: Optional working directory override.
        worktree: If True, run the forked branch in a new Git worktree.
        images: Optional image attachments.
        output_schema: Optional JSON Schema object for structured output.
        config_overrides: Optional Codex `-c key=value` overrides.
        background: If True, run asynchronously and return `run_id`.
        timeout_seconds: Max execution time in seconds.
        system_instructions: Optional behavioral or output instructions for the new branch.
        add_dirs: Additional writable directories. Omit to inherit the source's directories or pass an empty list to clear them.
    """
    source = registry.resolve(source_id)
    if source:
        src_thread = source.get("thread_id")
        if not src_thread:
            return {"ok": False, "error": f"Source subagent {source_id!r} has no thread_id."}
        parent_sid = source["subagent_id"]
        eff_role = role or source.get("role") or "Forked Codex Subagent"
        eff_effort = reasoning_effort or source.get("reasoning_effort") or DEFAULT_EFFORT
        eff_sandbox = sandbox or source.get("sandbox")
        eff_cwd = cwd or source.get("cwd")
        if add_dirs is None:
            add_dirs = source.get("add_dirs")
    elif _is_allowed_native_session(source_id):
        src_thread = source_id
        parent_sid = None
        eff_role = role or "Forked Codex Subagent"
        eff_effort = reasoning_effort or DEFAULT_EFFORT
        eff_sandbox = sandbox
        eff_cwd = cwd
    else:
        return {"ok": False, "error": f"No managed source subagent found for {source_id!r}."}

    return await _launch_run(
        mode="fork",
        session_id=src_thread,
        prompt=prompt,
        raw_prompt_preview=_preview(prompt, 400),
        name=name,
        role=eff_role,
        fork_role=role,
        system_instructions=system_instructions,
        parent_subagent_id=parent_sid,
        parent_thread_id=src_thread,
        model=model,
        reasoning_effort=eff_effort,
        sandbox=eff_sandbox,
        cwd=eff_cwd,
        worktree=worktree,
        add_dirs=add_dirs,
        images=images,
        config_overrides=config_overrides,
        output_schema=output_schema,
        background=background,
        timeout_seconds=timeout_seconds,
    )


@mcp.tool()
async def codex_review(
    cwd: str,
    prompt: str | None = None,
    uncommitted: bool = False,
    base: str | None = None,
    commit: str | None = None,
    title: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    worktree: bool = False,
    output_schema: dict[str, Any] | None = None,
    background: bool = False,
    timeout_seconds: int = DEFAULT_TIMEOUT,
) -> dict[str, Any]:
    """Run Codex's built-in non-interactive code review against a Git repository.

    Args:
        cwd: Path to the Git repository to review.
        prompt: Optional custom review instructions.
        uncommitted: If True, review staged, unstaged, and untracked changes.
        base: Optional base branch to diff against.
        commit: Optional commit SHA to review.
        title: Optional commit title for the review summary.
        model: Model slug (defaults to MCP default).
        reasoning_effort: Reasoning effort override.
        worktree: The CLI requires reviews to use an existing worktree.
        output_schema: Optional JSON Schema object for structured findings.
        background: If True, run asynchronously.
        timeout_seconds: Max execution time in seconds.
    """
    if sum((uncommitted, base is not None, commit is not None)) > 1:
        return {"ok": False, "error": "uncommitted, base, and commit are mutually exclusive."}
    if worktree:
        return {"ok": False, "error": "codex exec review does not support --worktree. Pass the existing worktree path as cwd."}
    eff_effort = reasoning_effort or DEFAULT_EFFORT
    return await _launch_run(
        mode="review",
        prompt=prompt,
        raw_prompt_preview=_preview(prompt or f"review(uncommitted={uncommitted}, base={base}, commit={commit})", 400),
        role="Code Reviewer",
        model=model,
        reasoning_effort=eff_effort,
        sandbox="read-only",
        cwd=cwd,
        worktree=worktree,
        output_schema=output_schema,
        review_uncommitted=uncommitted,
        review_base=base,
        review_commit=commit,
        review_title=title,
        background=background,
        timeout_seconds=timeout_seconds,
    )


@mcp.tool()
def codex_poll(run_id: str) -> dict[str, Any]:
    """Inspect the live status and progress of a background Codex run without blocking.

    Args:
        run_id: Run identifier returned by a `background=True` call.
    """
    run = _runs.get(run_id)
    if not run:
        return {"ok": False, "error": f"Unknown run_id: {run_id}"}
    summary = run.summary()
    if run.result_payload is not None:
        summary["result"] = run.result_payload
    return summary


async def _finished_task_result(run: ActiveRun, task: asyncio.Task[dict[str, Any]]) -> dict[str, Any]:
    try:
        return task.result()
    except asyncio.CancelledError:
        payload = _error_payload(run, "cancelled", "Run cancelled")
    except Exception as exc:
        payload = _error_payload(run, "failed", str(exc))
    if run.status == "running":
        await _finish_run(run, payload)
    return run.result_payload if run.result_payload is not None else payload


@mcp.tool()
async def codex_wait(
    run_ids: list[str],
    timeout_seconds: int = 300,
    return_when: str = "all",
) -> dict[str, Any]:
    """Wait for one or more background Codex subagent runs to complete.

    Already finished ephemeral runs return their retained status summary.

    Args:
        run_ids: List of `run_id` values to wait for.
        timeout_seconds: Max seconds to wait before returning partial status.
        return_when: "all" (wait for every run) or "first" (return as soon as any run finishes).
    """
    if return_when not in ("all", "first"):
        return {"ok": False, "error": "return_when must be 'all' or 'first'."}
    if timeout_seconds <= 0:
        return {"ok": False, "error": "timeout_seconds must be greater than 0."}

    missing = [rid for rid in run_ids if rid not in _runs]
    pending_map: dict[asyncio.Task[dict[str, Any]], ActiveRun] = {}
    results: dict[str, Any] = {}

    for rid in run_ids:
        run = _runs.get(rid)
        if not run:
            continue
        if run.result_payload is not None:
            results[rid] = run.result_payload
        elif run.task is not None:
            if run.task.done():
                results[rid] = await _finished_task_result(run, run.task)
            else:
                pending_map[run.task] = run

    pending = set(pending_map)
    if pending and (return_when == "all" or not results):
        rw = asyncio.FIRST_COMPLETED if return_when == "first" else asyncio.ALL_COMPLETED
        done, pending = await asyncio.wait(
            pending,
            timeout=timeout_seconds,
            return_when=rw,
        )
        for task in done:
            run = pending_map[task]
            results[run.run_id] = await _finished_task_result(run, task)

    return {
        "completed": results,
        "still_running": [pending_map[task].summary() for task in pending],
        "missing_run_ids": missing,
    }


@mcp.tool()
async def codex_cancel(run_id: str) -> dict[str, Any]:
    """Cancel a running background Codex subagent task and terminate its subprocess.

    If the subagent had already started a Codex thread, its `subagent_id`, `thread_id`,
    and partial progress are persisted to the registry (when not `ephemeral`) so you can
    continue the same context via `codex_send` — including with a different model.

    Args:
        run_id: Run identifier to cancel.
    """
    run = _runs.get(run_id)
    if not run:
        read = partial(registry.get_active_run, run_id, orphan_status="cancelled")
        snapshot = await anyio.to_thread.run_sync(read)
        if snapshot is None:
            return {"ok": False, "error": f"Unknown run_id: {run_id}"}
        if snapshot["status"] == "running":
            await anyio.to_thread.run_sync(registry.request_cancel, run_id)
            deadline = time.monotonic() + 3
            while snapshot["status"] == "running" and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
                latest = await anyio.to_thread.run_sync(read)
                if latest is None:
                    return {"ok": False, "error": f"Run {run_id} was removed while awaiting cancellation."}
                snapshot = latest
        return {"ok": True, "run_id": run_id, "status": snapshot["status"],
                "subagent_id": snapshot.get("subagent_id"), "thread_id": snapshot.get("thread_id"),
                "resumable": bool(snapshot.get("resumable")), "cancel_requested": snapshot["status"] == "running"}
    if run.status != "running":
        resumable = bool(
            not run.ephemeral
            and run.subagent_id
            and run.thread_id
            and (run.mode != "fork" or run.status == "completed")
        )
        return {
            "ok": True,
            "run_id": run_id,
            "status": run.status,
            "subagent_id": run.subagent_id,
            "thread_id": run.thread_id,
            "resumable": resumable,
            "note": "Run already finished.",
        }

    task = run.task
    if task is not None:
        _request_local_cancel(run)
        try:
            await asyncio.shield(task)
        except (asyncio.CancelledError, Exception):
            if not task.done():
                raise
    if run.status == "running":
        await _finish_run(run, _error_payload(run, "cancelled", "Run cancelled"))

    resumable = bool(
        not run.ephemeral
        and run.subagent_id
        and run.thread_id
        and run.mode != "fork"
    )
    out: dict[str, Any] = {
        "ok": True,
        "run_id": run_id,
        "status": run.status,
        "subagent_id": run.subagent_id,
        "thread_id": run.thread_id,
        "resumable": resumable,
    }
    if not run.ephemeral and isinstance(run.result_payload, dict):
        for key in ("final_message", "intermediate_messages", "commands_run", "file_changes"):
            val = run.result_payload.get(key)
            if val:
                out[key] = val
    return out


@mcp.tool()
def codex_list_subagents(
    include_runs: bool = True,
    include_native_sessions: bool = False,
    limit: int = 25,
) -> dict[str, Any]:
    """List managed Codex subagents, recent runs, and optionally native Codex CLI sessions.

    Args:
        include_runs: Include active and recent runs from the current MCP server process.
        include_native_sessions: List native Codex sessions when enabled by the deployment.
        limit: Max entries per list.
    """
    out: dict[str, Any] = {
        "subagents": registry.list_all(limit=limit),
    }
    if include_runs:
        runs_sorted = sorted(_runs.values(), key=lambda r: r.started_at, reverse=True)
        out["runs"] = [r.summary() for r in runs_sorted[:limit]]
    if include_native_sessions:
        if ALLOW_NATIVE_SESSIONS:
            out["native_sessions"] = list_native_codex_sessions(limit=limit)
        else:
            out["native_sessions"] = []
            out["native_sessions_disabled"] = True
    return out


@mcp.tool()
def codex_get_subagent(
    subagent_id: str,
    include_turns: bool = True,
    max_turns: int = 10,
    include_command_outputs: bool = False,
) -> dict[str, Any]:
    """Inspect a managed subagent's full metadata and turn history, or read a native Codex session.

    Args:
        subagent_id: Managed `subagent_id`, `name`, or native Codex `thread_id`.
        include_turns: Include per-turn prompt/response/tool history.
        max_turns: Maximum number of recent turns to return.
        include_command_outputs: Include stdout/stderr previews for commands run in each turn.
    """
    entry = registry.resolve(subagent_id)
    if entry:
        data = _detail_metadata(entry)
        if include_turns:
            turns = entry.get("turns", [])[-max_turns:] if max_turns > 0 else []
            data["turns"] = _detail_turns(turns, include_command_outputs)
        return {"found": True, "source": "registry", "subagent": data}

    if _is_allowed_native_session(subagent_id):
        if include_turns and max_turns > 0:
            messages = read_native_session_messages(subagent_id, max_messages=max_turns * 2)
            if messages:
                return {
                    "found": True,
                    "source": "native_codex_session",
                    "thread_id": subagent_id,
                    "messages": messages,
                }
        metadata = read_native_session_metadata(subagent_id)
        if metadata is not None:
            if include_turns:
                metadata["messages"] = []
            return {"found": True, "source": "native_codex_session", **metadata}

    return {"found": False, "error": f"No managed subagent or native session found for {subagent_id!r}"}


def _detail_metadata(entry: dict) -> dict:
    return {**{k: v for k, v in entry.items() if k not in ("turns", "pending_recovery")},
            "has_pending_recovery": bool(entry.get("pending_recovery"))}


def _detail_turns(turns: list, outputs: bool) -> list:
    if outputs:
        return turns
    return [dict(turn, commands_run=[{k: c.get(k) for k in ("command", "exit_code", "status")}
                                     for c in turn.get("commands_run") or []]) for turn in turns]


@mcp.tool()
async def codex_delete_subagent(
    subagent_id: str,
    delete_codex_session_on_disk: bool = False,
) -> dict[str, Any]:
    """Remove a subagent from the MCP registry and optionally delete its underlying Codex session.

    Args:
        subagent_id: Managed `subagent_id`, `name`, or `thread_id`.
        delete_codex_session_on_disk: If True, also invokes `codex delete <thread_id>`.
    """
    entry = registry.resolve(subagent_id)
    if entry is None and not _is_allowed_native_session(subagent_id):
        return {"ok": False, "error": f"No managed subagent found for {subagent_id!r}."}
    sid = entry["subagent_id"] if entry is not None else None
    thread_id = entry.get("thread_id") if entry is not None else subagent_id
    async with _session_lock(thread_id, sid):
        try:
            entry = _resolve_locked_session(sid, thread_id)
        except ValueError as exc:
            return {"ok": False, "error": str(exc)}
        sid = entry["subagent_id"] if entry is not None else None

        disk_result = None
        if sid and await anyio.to_thread.run_sync(registry.has_running_subagent, sid):
            return {"ok": False, "error": "Cancel the active run before deleting this subagent.",
                    "removed_from_registry": False, "disk_delete": None, "subagent_id": sid, "thread_id": thread_id}
        if delete_codex_session_on_disk:
            if not thread_id:
                disk_result = {"ok": False, "error": f"Subagent {subagent_id!r} has no recorded thread_id."}
            else:
                try:
                    disk_result = await delete_codex_session(thread_id)
                except Exception as exc:
                    disk_result = {"ok": False, "error": str(exc)}

        ok = disk_result is None or disk_result["ok"]
        try:
            removed = await anyio.to_thread.run_sync(registry.delete, sid) if ok and sid is not None else None
        except ValueError as exc:
            return {"ok": False, "error": str(exc), "removed_from_registry": False, "disk_delete": disk_result}
        if removed:
            for rid, run in list(_runs.items()):
                if run.subagent_id == sid and run.task is None:
                    del _runs[rid]
        return {
            "ok": ok,
            "removed_from_registry": removed is not None,
            "subagent_id": sid,
            "thread_id": thread_id,
            "disk_delete": disk_result,
        }


_HEAVY_PROGRESS_KEYS = frozenset(
    {"live_messages", "live_reasoning", "recent_commands", "recent_file_changes"}
)


def _compact_run_for_snapshot(
    run_snapshot: dict[str, Any], managed_ids: set[str]
) -> dict[str, Any]:
    if run_snapshot.get("status") == "running":
        return run_snapshot
    sid = run_snapshot.get("subagent_id")
    if not sid or sid not in managed_ids:
        return run_snapshot
    progress = run_snapshot.get("progress")
    has_heavy_progress = isinstance(progress, dict) and bool(
        _HEAVY_PROGRESS_KEYS.intersection(progress)
    )
    has_prompt_text = "prompt_text" in run_snapshot
    if not has_heavy_progress and not has_prompt_text:
        return run_snapshot
    slim = {k: v for k, v in run_snapshot.items() if k != "prompt_text"}
    if has_heavy_progress:
        slim["progress"] = {
            k: v for k, v in progress.items() if k not in _HEAVY_PROGRESS_KEYS
        }
    return slim


def _read_snapshot_disk_state(
    limit: int,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    catalog = list_available_models()
    db_runs = registry.list_active_runs(limit=limit)
    subagents = registry.list_all(limit=limit)
    return catalog, db_runs, subagents


def _assemble_ui_snapshot(
    limit: int,
    catalog: dict[str, Any],
    db_runs: list[dict[str, Any]],
    subagents: list[dict[str, Any]],
    in_memory_runs: list[tuple[str, dict[str, Any]]],
) -> dict[str, Any]:
    managed_ids = {
        entry["subagent_id"] for entry in subagents if entry.get("subagent_id")
    }
    runs = {snapshot["run_id"]: snapshot for snapshot in db_runs}
    # SQLite is authoritative for retained history, including deletion from another monitor.
    runs.update((rid, snap) for rid, snap in in_memory_runs if snap["status"] == "running" or rid in runs)
    merged_active_runs = sorted(
        runs.values(),
        key=lambda snapshot: (
            snapshot["status"] == "running",
            snapshot.get("updated_at") or snapshot.get("finished_at") or snapshot["started_at"],
        ),
        reverse=True,
    )[:limit]
    compact_runs = [
        _compact_run_for_snapshot(snapshot, managed_ids) for snapshot in merged_active_runs
    ]
    return {
        "ok": True,
        "server_time": utc_now(),
        "config": {
            "default_model": catalog["mcp_default_model"],
            "default_effort": DEFAULT_EFFORT,
            "default_sandbox": DEFAULT_SANDBOX,
            "max_sandbox": catalog["mcp_max_sandbox"],
            "supported_sandboxes": catalog["supported_sandboxes"],
            "default_add_dirs": catalog["mcp_default_add_dirs"],
        },
        "models": catalog["models"],
        "active_runs": compact_runs,
        "subagents": subagents,
    }


def _build_ui_snapshot(limit: int = 100) -> dict[str, Any]:
    limit = max(0, limit)
    catalog, db_runs, subagents = _read_snapshot_disk_state(limit)
    in_memory_runs = [(run.run_id, run.summary()) for run in _runs.values()]
    return _assemble_ui_snapshot(limit, catalog, db_runs, subagents, in_memory_runs)


async def _build_ui_snapshot_async(limit: int = 100) -> dict[str, Any]:
    limit = max(0, limit)
    catalog, db_runs, subagents = await anyio.to_thread.run_sync(
        _read_snapshot_disk_state, limit
    )
    in_memory_runs = [(run.run_id, run.summary()) for run in _runs.values()]
    return _assemble_ui_snapshot(limit, catalog, db_runs, subagents, in_memory_runs)


@mcp.tool()
async def codex_open_monitor(
    filter_status: str | None = None,
    focus_subagent_id: str | None = None,
) -> dict[str, Any]:
    """Open or refresh the Codex Subagents monitor with a live snapshot.

    Args:
        filter_status: Optional initial status filter for the monitor.
        focus_subagent_id: Optional subagent ID to open in the monitor.
    """
    snapshot = await _build_ui_snapshot_async(limit=16)
    # The opening result is also stored in the host conversation. The app polls for live details.
    fields = ("run_id", "subagent_id", "thread_id", "name", "cwd", "model", "status", "mode", "turn_count", "updated_at")
    for key in ("active_runs", "subagents"):
        snapshot[key] = [{k: _clip_bytes(row[k], 384) if isinstance(row[k], str) else row[k]
                          for k in fields if k in row} for row in snapshot[key]]
    snapshot["models"] = []
    config = snapshot["config"]
    config["default_add_dirs"] = [_clip_bytes(d, 384) for d in config["default_add_dirs"][:8]]
    for key, value in config.items():
        if isinstance(value, str):
            config[key] = _clip_bytes(value, 384)
    if filter_status is not None:
        snapshot["filter_status"] = _clip_bytes(filter_status, 120)
    if focus_subagent_id is not None:
        snapshot["focus_subagent_id"] = _clip_bytes(focus_subagent_id, 384)
    return snapshot


@mcp.tool()
async def codex_ui_snapshot(limit: int = 100) -> dict[str, Any]:
    """Return the monitor's current model catalog, runs, and managed subagents."""
    return await _build_ui_snapshot_async(limit=limit)


@mcp.tool()
async def codex_ui_subagent_detail(
    subagent_id: str,
    max_turns: int = 20,
    include_command_outputs: bool = True,
    before_turn: int | None = None,
) -> dict[str, Any]:
    """Read a chronological page ending before the given 1-based turn ordinal."""
    return await anyio.to_thread.run_sync(_read_detail_page, subagent_id, max_turns, include_command_outputs, before_turn)


_DETAIL_BYTES = 700 * 1024


def _clip_bytes(text: str, limit: int) -> str:
    raw = text.encode("utf-8")
    return text if len(raw) <= limit else raw[:limit - 3].decode("utf-8", "ignore") + "..."


def _wire_text_bytes(value: Any) -> int:
    # Budget both the JSON object and its escaped representation inside MCP TextContent.
    text = json.dumps(value, ensure_ascii=False)
    return len(json.dumps(text, ensure_ascii=False).encode("utf-8"))


def _trim_large_strings(value: Any, limit: int) -> Any:
    if isinstance(value, str):
        return _clip_bytes(value, limit)
    if isinstance(value, list):
        return [_trim_large_strings(item, limit) for item in value]
    if isinstance(value, dict):
        return {k: _trim_large_strings(v, limit) for k, v in value.items()}
    return value


def _read_detail_page(sid: str, count: int, outputs: bool, before: int | None) -> dict:
    if before is not None and before < 1:
        return {"found": False, "error": "before_turn must be a positive 1-based ordinal."}
    entry = registry.resolve(sid)
    if entry is None:
        if _is_allowed_native_session(sid):
            from state_store import read_native_session_page
            native = read_native_session_page(sid, max(0, count), before)
            if native is not None:
                return native
        return {"found": False, "error": f"No subagent found for {_clip_bytes(sid, 256)!r}."}
    total = len(entry["turns"])
    end = total if before is None else min(total, before - 1)
    turns = _detail_turns(entry["turns"][max(0, end - max(0, count)):end], outputs)
    meta = _detail_metadata(entry)

    def page() -> dict:
        pagination = {"total_turns": total, "oldest_turn_ordinal": end - len(turns) + 1 if turns else None,
                      "has_more_turns": end > len(turns)}
        return {"found": True, "source": "registry", **pagination, "subagent": {**meta, **pagination, "turns": turns}}

    excess = _wire_text_bytes(page()) - _DETAIL_BYTES
    if excess <= 0:
        return page()
    meta["content_truncated"] = True
    excess += 128  # Room for the truncation indicator and pagination digits.
    for turn in turns:
        for cmd in turn.get("commands_run") or []:
            preview = cmd.get("output_preview")
            if isinstance(preview, str):
                cmd["output_preview"] = _clip_bytes(preview, 192)
                excess -= _wire_text_bytes(preview) - _wire_text_bytes(cmd["output_preview"])
        if excess <= 0:
            return page()
    for i, turn in enumerate(turns):
        reduced = _trim_large_strings(turn, 8192)
        excess -= _wire_text_bytes(turn) - _wire_text_bytes(reduced)
        turns[i] = reduced
        if excess <= 0:
            return page()

    # Large arrays of short fields can exceed the limit even after individual strings fit.
    if _wire_text_bytes(meta) > 32 * 1024:
        meta = {k: _clip_bytes(v, 512) if isinstance(v, str) else v for k, v in meta.items()
                if isinstance(v, (str, int, float, bool)) or v is None}
    available = _DETAIL_BYTES - _wire_text_bytes(meta) - 1024
    kept = []
    for turn in reversed(turns):
        size = _wire_text_bytes(turn) + 4
        if size > available:
            if not kept:
                kept.append({k: v for k, v in turn.items() if k in ("timestamp", "mode", "status", "prompt_text", "final_message")
                             and isinstance(v, str)})
            break
        kept.append(turn)
        available -= size
    turns = list(reversed(kept))
    return page()


@mcp.tool()
def codex_ui_resolve_file(path: str, cwd: str | None = None, subagent_id: str | None = None) -> dict[str, Any]:
    """Resolve a regular file inside a run directory and the deployment's allowed roots."""
    entry = registry.resolve(subagent_id) if subagent_id else None
    if subagent_id and (entry is None or entry["subagent_id"] != subagent_id):
        return {"ok": False, "error": "Unknown subagent_id."}
    try:
        origin = Path((entry or {}).get("cwd") or Path.cwd()).expanduser().resolve(strict=True)
        base = (origin / Path(cwd).expanduser()).resolve(strict=True) if cwd else origin
        roots = [origin if entry else base, *((origin / d).resolve() for d in (entry or {}).get("add_dirs") or [])]
        if not base.is_dir() or not any(base.is_relative_to(root) for root in roots):
            raise ValueError("cwd is outside the subagent directories or is not a directory.")
        target = (base / Path(path).expanduser()).resolve(strict=True)
        resolve_run_path(target, base, "file")  # Deployment roots also apply to trusted add_dirs.
        if not target.is_file() or not any(root in target.parents for root in roots):
            raise ValueError("Expected a regular file inside the allowed directories.")
        return {"ok": True, "uri": target.as_uri(), "resolved_path": str(target)}
    except (OSError, ValueError, RuntimeError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def codex_ui_state(action: str = "get", state: dict[str, Any] | None = None) -> dict[str, Any]:
    """Get or replace the monitor's persistent UI preferences."""
    if action not in ("get", "set") or (action == "set" and not isinstance(state, dict)):
        return {"ok": False, "error": "Use get, or set with a JSON object."}
    try:
        return {"ok": True, "state": registry.monitor_state(state if action == "set" else None)}
    except (TypeError, ValueError, RecursionError) as exc:
        return {"ok": False, "error": str(exc)}


@mcp.tool()
def codex_ui_rename_subagent(subagent_id: str, name: str) -> dict[str, Any]:
    """Rename a managed subagent by its stable ID."""
    name = name.strip()
    if not 1 <= len(name) <= 120:
        return {"ok": False, "error": "Name must contain 1 to 120 characters."}
    if not registry.rename(subagent_id, name):
        return {"ok": False, "error": "Unknown subagent_id."}
    return {"ok": True, "subagent_id": subagent_id, "name": name}


install_mcp_app_support(
    mcp,
    tool_meta={
        "codex_open_monitor": MONITOR_ENTRYPOINT_META,
        "codex_ui_snapshot": APP_ONLY_META,
        "codex_ui_subagent_detail": APP_ONLY_META,
        "codex_ui_resolve_file": APP_ONLY_META,
        "codex_ui_state": APP_ONLY_META,
        "codex_ui_rename_subagent": APP_ONLY_META,
        "codex_list_models": MODEL_AND_APP_META,
        "codex_spawn": MODEL_AND_APP_META,
        "codex_send": MODEL_AND_APP_META,
        "codex_fork": MODEL_AND_APP_META,
        "codex_review": MODEL_AND_APP_META,
        "codex_poll": MODEL_AND_APP_META,
        "codex_wait": MODEL_AND_APP_META,
        "codex_cancel": MODEL_AND_APP_META,
        "codex_list_subagents": MODEL_AND_APP_META,
        "codex_get_subagent": MODEL_AND_APP_META,
        "codex_delete_subagent": MODEL_AND_APP_META,
    },
)


def _known_client_request_methods() -> set[str]:
    methods: set[str] = set()
    root_field = mcp_types.ClientRequest.model_fields.get("root")
    if root_field is None:
        return methods
    for member in typing.get_args(root_field.annotation):
        method_field = getattr(member, "model_fields", {}).get("method")
        if method_field is not None:
            methods.update(
                val for val in typing.get_args(method_field.annotation) if isinstance(val, str)
            )
    return methods


_KNOWN_REQUEST_METHODS = _known_client_request_methods()


class _CancelRequest(Exception):
    """Ordered transport message that can also pass through the MCP 1.2 session."""


@asynccontextmanager
async def _resilient_stdio_server():
    """Stdio MCP transport that replies with JSON-RPC errors instead of crashing on unknown methods.

    Older `mcp` SDK releases (such as 1.2.x) raise an uncaught Pydantic ValidationError inside
    `BaseSession._receive_loop` when a host sends a newer or host-specific probe method (for
    example `server/discover`), leaving the stdio pipe hung until host timeout. Pre-validating
    requests here lets us return standard JSON-RPC `-32601 Method not found` / `-32602 Invalid
    params` responses and ignore unknown notifications so standard MCP initialization succeeds.
    """
    stdin = anyio.wrap_file(sys.stdin)
    stdout = anyio.wrap_file(sys.stdout)

    read_stream_writer, read_stream = anyio.create_memory_object_stream[
        mcp_types.JSONRPCMessage | Exception
    ](256)
    write_stream, write_stream_reader = anyio.create_memory_object_stream[
        mcp_types.JSONRPCMessage
    ](256)

    async def _send_error(request_id: Any, code: int, message: str) -> None:
        err_msg = mcp_types.JSONRPCMessage(
            mcp_types.JSONRPCError(
                jsonrpc="2.0",
                id=request_id,
                error=mcp_types.ErrorData(code=code, message=message),
            )
        )
        await write_stream.send(err_msg)

    async def stdin_reader() -> None:
        try:
            async with read_stream_writer:
                async for raw_line in stdin:
                    line = raw_line.strip()
                    if not line:
                        continue
                    try:
                        raw_obj = json.loads(line)
                    except Exception:
                        continue

                    try:
                        message = mcp_types.JSONRPCMessage.model_validate(raw_obj)
                    except Exception:
                        if isinstance(raw_obj, dict) and "id" in raw_obj and raw_obj["id"] is not None:
                            await _send_error(
                                raw_obj["id"],
                                mcp_types.INVALID_REQUEST,
                                "Invalid JSON-RPC request",
                            )
                        continue

                    root = message.root
                    if isinstance(root, mcp_types.JSONRPCRequest):
                        payload = root.model_dump(by_alias=True, mode="json", exclude_none=True)
                        try:
                            mcp_types.ClientRequest.model_validate(payload)
                        except ValidationError:
                            if root.method not in _KNOWN_REQUEST_METHODS:
                                await _send_error(
                                    root.id,
                                    mcp_types.METHOD_NOT_FOUND,
                                    f"Method not found: {root.method}",
                                )
                            else:
                                await _send_error(
                                    root.id,
                                    mcp_types.INVALID_PARAMS,
                                    f"Invalid params for method: {root.method}",
                                )
                            continue
                    elif isinstance(root, mcp_types.JSONRPCNotification):
                        if root.method == "notifications/cancelled":
                            request_id = (root.params or {}).get("requestId")
                            if type(request_id) in (str, int):
                                await read_stream_writer.send(_CancelRequest(request_id))
                            continue
                        payload = root.model_dump(by_alias=True, mode="json", exclude_none=True)
                        try:
                            mcp_types.ClientNotification.model_validate(payload)
                        except ValidationError:
                            # Per JSON-RPC 2.0, unknown notifications are ignored without response.
                            continue

                    await read_stream_writer.send(SessionMessage(message) if SessionMessage else message)
        except anyio.ClosedResourceError:
            await anyio.lowlevel.checkpoint()

    async def stdout_writer() -> None:
        try:
            async with write_stream_reader:
                async for message in write_stream_reader:
                    if SessionMessage and isinstance(message, SessionMessage):
                        message = message.message
                    response = message.root
                    if (
                        isinstance(response, mcp_types.JSONRPCResponse)
                        and "protocolVersion" in response.result
                        and "serverInfo" in response.result
                    ):
                        # MCP 1.2 omits instructions from its initialize response.
                        response.result.setdefault("instructions", _SERVER_INSTRUCTIONS)
                    serialized = message.model_dump_json(by_alias=True, exclude_none=True)
                    await stdout.write(serialized + "\n")
                    await stdout.flush()
        except (anyio.ClosedResourceError, anyio.BrokenResourceError, BrokenPipeError):
            pass

    async with anyio.create_task_group() as tg:
        tg.start_soon(stdin_reader)
        tg.start_soon(stdout_writer)
        try:
            yield read_stream, write_stream
        finally:
            await write_stream.aclose()


async def _run_concurrent_server(
    lowlevel_server: Any,
    read_stream: Any,
    write_stream: Any,
    initialization_options: Any,
    raise_exceptions: bool = False,
) -> None:
    """Dispatch incoming MCP requests concurrently instead of serially.

    `mcp 1.2.x`'s `Server.run()` awaits each request handler sequentially inside its
    `async for message in session.incoming_messages` loop. When any conversation is blocked
    in `codex_wait` or a synchronous `codex_spawn`/`codex_send`, that serial loop stalls
    `resources/read`, `codex_open_monitor`, `codex_ui_snapshot`, `codex_cancel`, and
    `codex_poll` for every open side pane and conversation until timeout.
    """

    in_flight: dict[str | int, anyio.CancelScope] = {}

    async def handle_request(session: ServerSession, message: RequestResponder, scope: anyio.CancelScope) -> None:
        req = message.request.root
        try:
            with message if hasattr(message, "__enter__") else nullcontext():
                with scope:
                    await anyio.lowlevel.checkpoint()
                    handler = lowlevel_server.request_handlers.get(type(req))
                    if handler is None:
                        response = mcp_types.ErrorData(code=mcp_types.METHOD_NOT_FOUND, message="Method not found")
                    else:
                        context = {"lifespan_context": None} if "lifespan_context" in RequestContext.__dataclass_fields__ else {}
                        token = request_ctx.set(RequestContext(message.request_id, message.request_meta, session, **context))
                        try:
                            response = await handler(req)
                        except McpError as err:
                            response = err.error
                        except Exception as err:
                            if raise_exceptions:
                                raise
                            response = mcp_types.ErrorData(code=0, message=str(err))
                        finally:
                            request_ctx.reset(token)
                if scope.cancel_called:
                    response = mcp_types.ErrorData(code=-32800, message="Request cancelled")
                await message.respond(response)
        except (anyio.ClosedResourceError, anyio.BrokenResourceError):
            pass
        finally:
            in_flight.pop(message.request_id, None)

    async with (
        ServerSession(read_stream, write_stream, initialization_options) as session,
        anyio.create_task_group() as tg,
    ):
        try:
            async for message in session.incoming_messages:
                if isinstance(message, _CancelRequest):
                    scope = in_flight.get(message.args[0])
                    if scope:
                        scope.cancel()
                elif isinstance(message, RequestResponder):
                    scope = in_flight[message.request_id] = anyio.CancelScope()
                    tg.start_soon(handle_request, session, message, scope)
                elif isinstance(message, mcp_types.ClientNotification):
                    handler = lowlevel_server.notification_handlers.get(type(message.root))
                    if handler:
                        tg.start_soon(handler, message.root)
                elif raise_exceptions and isinstance(message, Exception):
                    raise message
        finally:
            tg.cancel_scope.cancel()


async def _run_stdio_async() -> None:
    try:
        async with _resilient_stdio_server() as (read_stream, write_stream):
            await _run_concurrent_server(mcp._mcp_server, read_stream, write_stream,
                                         mcp._mcp_server.create_initialization_options())
    finally:
        with anyio.CancelScope(shield=True):
            active = [r for r in _runs.values() if r.task is not None]
            for run in active:
                _request_local_cancel(run)
            await asyncio.gather(*(codex_cancel(r.run_id) for r in active if r.status == "running"))
            await asyncio.gather(*(r.task for r in active if r.task is not None), return_exceptions=True)


def main() -> None:
    # Ensure LF-only UTF-8 stdio on Windows so strict JSON-RPC clients never hang on CRLF or buffering.
    if hasattr(sys.stdin, "reconfigure"):
        try:
            sys.stdin.reconfigure(encoding="utf-8", errors="replace", newline="\n")
        except Exception:
            pass
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", newline="\n", write_through=True)
        except Exception:
            pass
    anyio.run(_run_stdio_async)


if __name__ == "__main__":
    main()
