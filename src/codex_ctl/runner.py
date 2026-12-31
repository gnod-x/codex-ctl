"""Run an RPC turn or follow messages appended by a local queue worker."""

from __future__ import annotations

import argparse
import glob
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from concurrent import futures
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TextIO

from . import config
from .rpc import AppServerClient, Json
from .tracker import TurnTracker, format_token_usage, make_turn_tracker

SANDBOX_TYPES = {
    "read-only": "readOnly",
    "workspace-write": "workspaceWrite",
    "danger-full-access": "dangerFullAccess",
}


def thread_options(
    cwd: str | None,
    model: str | None,
    sandbox: str | None,
    approval_policy: str | None,
    approvals_reviewer: str | None,
    developer_instructions: str | None = None,
) -> Json:
    """Omit unspecified overrides so Codex can inherit thread settings."""
    options = {
        "cwd": cwd,
        "model": model,
        "sandbox": sandbox,
        "approvalPolicy": approval_policy,
        "approvalsReviewer": approvals_reviewer,
        "developerInstructions": developer_instructions,
    }
    return {key: value for key, value in options.items() if value is not None}


def sandbox_policy(
    sandbox: str | None, roots: list[str], network: bool, inherited: Json | None = None
) -> Json | None:
    """Preserve the effective policy when adding individual turn permissions."""
    if not (sandbox or roots or network):
        return None
    policy = dict(inherited or {})
    kind = SANDBOX_TYPES[sandbox] if sandbox else policy.get("type", "workspaceWrite")
    if policy.get("type") != kind:
        policy = {"type": kind}
    if roots and kind != "workspaceWrite":
        raise ValueError("--add-dir requires workspace-write and cannot be used with read-only or full access")
    if roots:
        policy["writableRoots"] = list(dict.fromkeys([*policy.get("writableRoots", []), *roots]))
    if network and kind != "dangerFullAccess":
        policy["networkAccess"] = "enabled" if kind == "externalSandbox" else True
    return policy


@contextmanager
def _capture_signals() -> Iterator[Callable[[], int | None]]:
    """Signal handlers only record intent. RPC work runs in the wait loop."""
    received: int | None = None
    previous = {}

    def record(signum: int, frame: Any) -> None:
        nonlocal received
        received = received or signum

    try:
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous[sig] = signal.signal(sig, record)
        yield lambda: received
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _interrupt(client: AppServerClient, tracker: TurnTracker, turn_id: str) -> None:
    try:
        client.request(
            "turn/interrupt", {"threadId": tracker.thread_id, "turnId": turn_id}, timeout=5
        )
        tracker.done.wait(timeout=2)
    except (RuntimeError, OSError) as exc:
        tracker.log(f"warning: turn/interrupt failed: {exc}")


def _bind_turn(tracker: TurnTracker, response: Json, params: Json, method: str) -> str:
    turn_id = (response.get("turn") or {}).get("id")
    if not turn_id:
        raise RuntimeError(f"{method} returned no turn ID")
    fields = [f"thread={tracker.thread_id}", f"turn={turn_id}"]
    for key in ("model", "effort"):
        if params.get(key):
            fields.append(f"{key}={params[key]}")
    tracker.log(" ".join(fields))
    tracker.bind_turn(turn_id)
    return turn_id


def _result(
    tracker: TurnTracker,
    elapsed: float,
    stream: bool,
    status: str | None,
    error: str | None,
    signum: int | None,
) -> Json:
    state = tracker.snapshot()
    status = status or state["status"] or "unknown"
    delta = state["delta_text"]
    text = state["final_text"]
    use_delta = not text or (status != "completed" and len(delta.strip()) > len(text))
    if use_delta:
        text = delta.strip()
    if stream:
        if delta and not delta.endswith("\n"):
            print(flush=True)
        if text and not use_delta and state["final_item_id"] not in state["streamed_item_ids"]:
            if delta:
                print(flush=True)
            print(text, flush=True)

    if state["events_error"]:
        if status == "completed":
            status = "error"
        error = " | ".join(filter(None, (error or state["error"], state["events_error"])))

    summary = [f"status={status}", f"elapsed={elapsed:.1f}s"]
    if usage := format_token_usage(state["usage"]):
        summary.append(usage)
    if state["compacted_count"]:
        summary.append(f"compacted={state['compacted_count']}")
    if state["files_changed"]:
        summary.append(f"filesChanged={state['files_changed']}")
    if state["retries"] > 0:
        summary.append(f"retries={state['retries']}")
    tracker.log(f"done({', '.join(summary)})")
    if status != "completed":
        error = error or state["error"] or f"turn {status}"
    return {
        "ok": status == "completed",
        "threadId": tracker.thread_id,
        "turnId": state["turn_id"],
        "status": status,
        "text": text,
        "error": error,
        "usage": state["usage"],
        "elapsedSec": round(elapsed, 1),
        "compacted": state["compacted_count"],
        "filesChanged": state["files_changed"],
        "retries": state["retries"],
        "signal": signum,
    }


def run_rpc_turn(
    client: AppServerClient,
    thread_id: str,
    prompt: str = "",
    *,
    cwd: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    sandbox: str | None = None,
    approval_policy: str | None = None,
    approvals_reviewer: str | None = None,
    images: list[Json] | None = None,
    output_schema: Json | None = None,
    summary: str | None = None,
    policy: Json | None = None,
    review_target: Json | None = None,
    events_file: TextIO | None = None,
    timeout: float | None = None,
    timeout_grace: float | None = None,
    idle_timeout: float | None = None,
    heartbeat: float | None = None,
    wait: bool = True,
    stream: bool = False,
    quiet: bool = False,
) -> Json:
    if timeout is None:
        timeout = config.default_timeout(quiet=quiet)
    if timeout_grace is None:
        timeout_grace = config.default_timeout_grace(quiet=quiet)
    if idle_timeout is None:
        idle_timeout = config.default_idle_timeout(quiet=quiet)
    if heartbeat is None:
        heartbeat = config.default_heartbeat(quiet=quiet)
    if review_target is not None:
        method = "review/start"
        params = {"threadId": thread_id, "target": review_target}
    else:
        method = "turn/start"
        params = thread_options(cwd, model, None, approval_policy, approvals_reviewer)
        params.update(threadId=thread_id, input=[{"type": "text", "text": prompt}, *(images or [])])
        if effort:
            params["effort"] = effort
        if summary:
            params["summary"] = summary
        if output_schema is not None:
            params["outputSchema"] = output_schema
        if policy or sandbox:
            params["sandboxPolicy"] = policy or sandbox_policy(sandbox, [], False)

    tracker = make_turn_tracker(
        thread_id, client=client, stream=stream, quiet=quiet, events_file=events_file
    )
    started = time.monotonic()
    turn_id = status = error = None
    signum = None
    active_stream_grace = False
    strict_timeout_failure = False
    grace_work_generation: int | None = None
    # The server can stall before acknowledging turn/start. Enforce the same
    # deadlines and signals on both sides of that acknowledgement.
    with _capture_signals() as received, client.pending_request(method, params) as start:
        while True:
            if turn_id is None and start.done():
                try:
                    response = start.result() or {}
                    turn_id = _bind_turn(tracker, response, params, method)
                except (RuntimeError, OSError) as exc:
                    status = "timeout" if isinstance(exc, TimeoutError) else "error"
                    error = str(exc) or f"{method} failed"
                    break
                if not wait and not received():
                    if tracker.snapshot()["events_error"]:
                        status = "error"
                        break
                    return {
                        "ok": True,
                        "threadId": thread_id,
                        "turnId": turn_id,
                        "status": response["turn"].get("status", "inProgress"),
                        "text": "",
                        "retries": tracker.snapshot()["retries"],
                    }
            if tracker.done.is_set() and not received():
                break
            now = time.monotonic()
            elapsed = now - started
            idle = tracker.progress(now, elapsed, heartbeat)
            if signum := received():
                status = "interrupted"
                error = f"turn interrupted by signal {signum}"
                tracker.log(f"received signal {signum}, interrupting turn")
            elif idle_timeout > 0 and idle >= idle_timeout:
                status = "idle_timeout"
                error = f"turn idle timed out after {idle_timeout}s (elapsed {elapsed:.1f}s)"
                strict_timeout_failure = active_stream_grace
            elif timeout > 0 and elapsed >= timeout:
                status = "timeout"
                state = tracker.snapshot()
                last_delta_at = state["last_delta_at"]
                stream_recent = (
                    timeout_grace > 0
                    and last_delta_at is not None
                    and now - last_delta_at <= min(15.0, timeout_grace)
                )
                can_extend = (
                    timeout_grace > 0
                    and turn_id is not None
                    and not state["active_cmds"]
                    and not state["active_tools"]
                    and stream_recent
                    and (
                        not active_stream_grace
                        or state["work_started_count"] == grace_work_generation
                    )
                    and elapsed < timeout + timeout_grace
                )
                if not active_stream_grace and can_extend:
                    active_stream_grace = True
                    grace_work_generation = state["work_started_count"]
                    tracker.log(
                        "timeout reached during active stream, extending up to "
                        f"{timeout_grace:g}s to finish reply"
                    )
                if active_stream_grace and can_extend:
                    status = error = None
                    tracker.done.wait(timeout=0.1)
                    continue
                strict_timeout_failure = active_stream_grace
                if active_stream_grace and elapsed >= timeout + timeout_grace:
                    error = f"turn timed out after {timeout + timeout_grace:g}s"
                elif active_stream_grace:
                    error = "turn timed out after the active stream stalled or started work"
                else:
                    error = f"turn timed out after {timeout}s"
            else:
                if turn_id is None:
                    futures.wait([start], timeout=0.1)
                else:
                    tracker.done.wait(timeout=0.1)
                continue
            if turn_id:
                _interrupt(client, tracker, turn_id)
                if (
                    not signum and not strict_timeout_failure
                    and tracker.snapshot()["status"] == "completed"
                ):
                    status, error = "completed", None
            break
        if signum := received():
            status, error = "interrupted", f"turn interrupted by signal {signum}"
    return _result(tracker, time.monotonic() - started, stream, status, error, signum)


def run_compaction(
    client: AppServerClient, thread_id: str, *, timeout: float, quiet: bool,
    ignore_turn_ids: set[str] | None = None,
) -> Json:
    """Require both a successful RPC acknowledgement and a new compaction event."""
    tracker = make_turn_tracker(
        thread_id, client=client, compact_only=True, quiet=quiet, ignore_turn_ids=ignore_turn_ids
    )
    started = time.monotonic()
    status = error = signum = None
    acknowledged = False
    with _capture_signals() as received, client.pending_request(
        "thread/compact/start", {"threadId": thread_id}
    ) as request:
        while True:
            if signum := received():
                status, error = "interrupted", f"compaction interrupted by signal {signum}"
                break
            if not acknowledged and request.done():
                try:
                    request.result()
                except (RuntimeError, OSError) as exc:
                    status = "timeout" if isinstance(exc, TimeoutError) else "error"
                    error = str(exc) or "thread/compact/start failed"
                    break
                acknowledged = True
            if tracker.done.is_set():
                state = tracker.snapshot()
                if acknowledged or state["status"] != "compacted":
                    status, error = state["status"], state["error"]
                    break
            if timeout and time.monotonic() - started >= timeout:
                status, error = "timeout", f"compaction timed out after {timeout}s"
                break
            if acknowledged:
                tracker.done.wait(timeout=0.1)
            else:
                futures.wait([request], timeout=0.1)
    return {
        "ok": status == "compacted",
        "threadId": thread_id,
        "status": status,
        "error": None if status == "compacted" else error or f"compaction {status}",
        "elapsedSec": round(time.monotonic() - started, 1),
        "signal": signum,
    }


def find_rollout_file(thread_id: str) -> str | None:
    root = Path(config.sessions_root())
    if not thread_id or "/" in thread_id or "\\" in thread_id or not root.is_dir():
        return None
    newest: tuple[int, str] | None = None
    for path in root.rglob(f"*{glob.escape(thread_id)}*.jsonl"):
        try:
            info = path.stat()
        except OSError:
            continue
        candidate = (info.st_mtime_ns, str(path))
        if stat.S_ISREG(info.st_mode) and (newest is None or candidate > newest):
            newest = candidate
    return newest[1] if newest else None


def _assistant_message(payload: Json) -> str:
    if payload.get("type") != "message" or payload.get("role") != "assistant":
        return ""
    return "".join(
        part.get("text", "")
        for part in payload.get("content") or []
        if isinstance(part, dict) and part.get("type") in ("output_text", "text")
    ).strip()


def _rollout_events(
    path: str, offset: int, identity: tuple[int, int] | None
) -> Iterator[Json | None]:
    """Yield a polling point even for incomplete lines or an idle worker."""
    pending = b""
    while True:
        with open(path, "rb") as rollout:
            info = os.fstat(rollout.fileno())
            current = (info.st_dev, info.st_ino)
            if identity is not None and current != identity:
                raise RuntimeError("Rollout file was replaced while waiting")
            if info.st_size < offset:
                raise RuntimeError("Rollout file was truncated while waiting")
            identity = current
            rollout.seek(offset)
            chunk = rollout.read(65536)
            offset = rollout.tell()
        if not chunk:
            time.sleep(0.1)
            yield None
            continue
        records, pending = pending + chunk, b""
        for line in records.splitlines(keepends=True):
            try:
                event = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                if not line.endswith((b"\n", b"\r")):
                    pending = line
                continue
            if isinstance(event, dict) and isinstance(event.get("payload"), dict):
                yield event
        yield {}


def _rollout_usage(payload: Json) -> Json | None:
    for key in ("info", "usage", "token_usage", "tokenUsage"):
        if isinstance(payload.get(key), dict):
            return payload[key]
    if "info" in payload:
        return None
    return {key: value for key, value in payload.items() if key != "type" and value is not None} or None


def _usage_from_rollout_line(line: bytes) -> Json | None:
    try:
        event = json.loads(line)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(event, dict):
        return None
    payload = event.get("payload")
    if not isinstance(payload, dict):
        return None
    if event.get("type") != "token_usage_record" and payload.get("type") not in (
        "token_count", "token_usage_record",
    ):
        return None
    usage = _rollout_usage(payload)
    return usage if isinstance(usage, dict) and usage else None


def latest_thread_usage(thread_id: str) -> Json | None:
    """Return the newest usable token-usage object from a thread's rollout."""
    path = find_rollout_file(thread_id)
    if path is None:
        return None
    tail_bytes = 256 * 1024
    try:
        with open(path, "rb") as rollout:
            size = os.fstat(rollout.fileno()).st_size
            offset = max(0, size - tail_bytes)
            rollout.seek(offset)
            tail = rollout.read()
    except OSError:
        return None

    lines = tail.splitlines()
    if offset and lines:
        lines = lines[1:]
    for line in reversed(lines):
        if usage := _usage_from_rollout_line(line):
            return usage

    try:
        with open(path, "rb") as rollout:
            latest = None
            for line in rollout:
                if usage := _usage_from_rollout_line(line):
                    latest = usage
            return latest
    except OSError:
        return None


def wait_rollout_completion(
    thread_id: str,
    start_offset: int,
    timeout: float,
    stream: bool,
    idle_timeout: float | None = None,
    *,
    heartbeat: float | None = None,
    quiet: bool = False,
    appear_timeout: float = 0.0,
    previous_path: str | None = None,
    previous_identity: tuple[int, int] | None = None,
) -> Json:
    """Follow new JSONL records only, allowing a first rollout to appear after submission."""
    if idle_timeout is None:
        idle_timeout = config.default_idle_timeout(quiet=quiet)
    if heartbeat is None:
        heartbeat = config.default_heartbeat(quiet=quiet)
    started = last_activity = last_log = time.monotonic()
    last_text = ""
    usage = turn_id = None

    def finish(status: str, error: str | None = None, signum: int | None = None) -> Json:
        return {
            "ok": status == "completed",
            "threadId": thread_id,
            "turnId": turn_id,
            "status": status,
            "text": last_text,
            "error": error,
            "elapsedSec": round(time.monotonic() - started, 1),
            "usage": usage,
            "signal": signum,
        }

    events = None
    with _capture_signals() as received:
        while True:
            now = time.monotonic()
            elapsed, idle = now - started, now - last_activity
            if signum := received():
                return finish("interrupted", f"queue wait interrupted by signal {signum}", signum)
            if timeout and elapsed >= timeout:
                return finish("timeout", f"queue wait timed out after {timeout}s")
            if idle_timeout and idle >= idle_timeout:
                return finish("idle_timeout", f"queue idle timed out after {idle_timeout}s")
            if heartbeat and not quiet and now - last_log >= heartbeat:
                print(
                    f"[codex-ctl] heartbeat elapsed={elapsed:.1f}s idle={idle:.1f}s",
                    file=sys.stderr, flush=True,
                )
                last_log = now
            if events is None:
                path = previous_path or find_rollout_file(thread_id)
                if path is None:
                    if elapsed >= appear_timeout:
                        return finish("no_rollout", "No local rollout found for this thread")
                    time.sleep(min(0.1, appear_timeout - elapsed))
                    continue
                events = _rollout_events(path, start_offset, previous_identity)
            try:
                event = next(events)
            except (OSError, RuntimeError) as exc:
                return finish("error", f"Cannot follow local rollout: {exc}")
            if event is None:
                continue
            last_activity = time.monotonic()
            if not event:
                continue
            payload = event["payload"]
            kind = payload.get("type")
            turn_id = payload.get("turn_id") or payload.get("turnId") or turn_id
            if event.get("type") == "token_usage_record" or kind in ("token_count", "token_usage_record"):
                usage = _rollout_usage(payload) or usage
            elif event.get("type") == "response_item":
                if text := _assistant_message(payload):
                    last_text = text
                    if stream:
                        print(text, flush=True)
            elif event.get("type") == "event_msg":
                if kind == "task_complete":
                    final = payload.get("last_agent_message")
                    if isinstance(final, str) and final.strip():
                        if stream and final.strip() != last_text.strip():
                            print(final, flush=True)
                        last_text = final
                    return finish("completed")
                if kind == "turn_aborted":
                    return finish("aborted", payload.get("message") or "turn aborted")
                if kind == "error" and not payload.get("will_retry", payload.get("willRetry", False)):
                    return finish("error", payload.get("message") or "rollout error")


def run_queue_mode(args: argparse.Namespace, prompt: str) -> Json:
    """Record the byte offset before submitting, even for a very fast worker."""
    rollout = find_rollout_file(args.thread_id) if not args.no_wait else None
    start_offset = 0
    identity = None
    if rollout:
        try:
            info = os.stat(rollout)
        except FileNotFoundError:
            rollout = None
        else:
            start_offset = info.st_size
            identity = (info.st_dev, info.st_ino)
    command = [config.codex_bin(), "queue"]
    if args.cwd:
        command.extend(["-C", os.path.abspath(os.path.expanduser(args.cwd))])
    command.extend(["--thread", args.thread_id, "--resume", "--message", prompt])
    proc = subprocess.run(command, capture_output=True, encoding="utf-8", check=False)
    if proc.returncode:
        return {
            "ok": False,
            "threadId": args.thread_id,
            "status": "error",
            "error": (proc.stderr or proc.stdout).strip() or "codex queue failed",
            "exitCode": proc.returncode,
        }
    if args.no_wait:
        return {
            "ok": True,
            "threadId": args.thread_id,
            "status": "queued",
            "via": "queue",
            "text": proc.stdout.strip(),
        }
    return wait_rollout_completion(
        args.thread_id, start_offset, args.timeout, args.stream, args.idle_timeout,
        heartbeat=args.heartbeat, quiet=args.quiet, previous_path=rollout, previous_identity=identity,
        appear_timeout=0.5 if rollout is None else 0,
    )
