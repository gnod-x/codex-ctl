"""Run an RPC turn or follow messages appended by a local queue worker."""

from __future__ import annotations

import argparse
import glob
import json
import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from concurrent import futures
from contextlib import contextmanager
from pathlib import Path
from typing import Any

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
) -> Json:
    """Omit unspecified overrides so Codex can inherit thread settings."""
    options = {
        "cwd": cwd,
        "model": model,
        "sandbox": sandbox,
        "approvalPolicy": approval_policy,
        "approvalsReviewer": approvals_reviewer,
    }
    return {key: value for key, value in options.items() if value}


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


def _bind_turn(tracker: TurnTracker, response: Json, params: Json) -> str:
    turn_id = (response.get("turn") or {}).get("id")
    if not turn_id:
        raise RuntimeError("turn/start returned no turn ID")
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
    if not text or (status != "completed" and len(delta.strip()) > len(text)):
        text = delta.strip()
    if stream:
        if delta and not delta.endswith("\n"):
            print(flush=True)
        elif not delta and text:
            print(text, flush=True)

    summary = [f"status={status}", f"elapsed={elapsed:.1f}s"]
    if usage := format_token_usage(state["usage"]):
        summary.append(usage)
    if state["compacted_count"]:
        summary.append(f"compacted={state['compacted_count']}")
    tracker.log(f"done({', '.join(summary)})")
    return {
        "ok": status == "completed",
        "threadId": tracker.thread_id,
        "turnId": state["turn_id"],
        "status": status,
        "text": text,
        "error": error or state["error"],
        "usage": state["usage"],
        "elapsedSec": round(elapsed, 1),
        "compacted": state["compacted_count"],
        "signal": signum,
    }


def run_rpc_turn(
    client: AppServerClient,
    thread_id: str,
    prompt: str,
    *,
    cwd: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    sandbox: str | None = None,
    approval_policy: str | None = None,
    approvals_reviewer: str | None = None,
    timeout: float = config.DEFAULT_TIMEOUT,
    idle_timeout: float = config.DEFAULT_IDLE_TIMEOUT,
    heartbeat: float = config.DEFAULT_HEARTBEAT,
    wait: bool = True,
    stream: bool = False,
    quiet: bool = False,
) -> Json:
    params = thread_options(cwd, model, None, approval_policy, approvals_reviewer)
    params.update(threadId=thread_id, input=[{"type": "text", "text": prompt}])
    if effort:
        params["effort"] = effort
    if sandbox:
        params["sandboxPolicy"] = {"type": SANDBOX_TYPES[sandbox]}

    tracker = make_turn_tracker(thread_id, client=client, stream=stream, quiet=quiet)
    started = time.monotonic()
    turn_id = status = error = None
    signum = None
    # The server can stall before acknowledging turn/start. Enforce the same
    # deadlines and signals on both sides of that acknowledgement.
    with _capture_signals() as received, client.pending_request("turn/start", params) as start:
        while True:
            if turn_id is None and start.done():
                response = start.result() or {}
                turn_id = _bind_turn(tracker, response, params)
                if not wait and not received():
                    return {
                        "ok": True,
                        "threadId": thread_id,
                        "turnId": turn_id,
                        "status": response["turn"].get("status", "inProgress"),
                        "text": "",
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
            elif timeout > 0 and elapsed >= timeout:
                status = "timeout"
                error = f"turn timed out after {timeout}s"
            elif turn_id is None and elapsed >= 60:
                status = "timeout"
                error = "RPC turn/start timed out after 60s"
            else:
                if turn_id is None:
                    futures.wait([start], timeout=0.1)
                else:
                    tracker.done.wait(timeout=0.1)
                continue
            if turn_id:
                _interrupt(client, tracker, turn_id)
            break
    return _result(tracker, time.monotonic() - started, stream, status, error, signum)


def find_rollout_file(thread_id: str) -> str | None:
    root = Path(config.sessions_root())
    pattern = f"*{glob.escape(thread_id)}*.jsonl"
    if not thread_id or "/" in thread_id or "\\" in thread_id:
        return None
    match = max((path for path in root.rglob(pattern) if path.is_file()), default=None)
    return str(match) if match else None


def _assistant_message(payload: Json) -> str:
    if payload.get("type") != "message" or payload.get("role") != "assistant":
        return ""
    return "".join(
        part.get("text", "")
        for part in payload.get("content") or []
        if isinstance(part, dict) and part.get("type") in ("output_text", "text")
    ).strip()


def wait_rollout_completion(
    thread_id: str,
    start_offset: int,
    timeout: float,
    stream: bool,
    idle_timeout: float = config.DEFAULT_IDLE_TIMEOUT,
) -> Json:
    """Read only new JSONL records, retaining partial lines across writes."""
    last_text = ""

    def finish(status: str, error: str | None = None) -> Json:
        result = {
            "ok": status == "completed",
            "threadId": thread_id,
            "status": status,
            "text": last_text,
        }
        if error:
            result["error"] = error
        return result

    path = find_rollout_file(thread_id)
    if path is None:
        return finish("no_rollout", "No local rollout found for this thread")
    started = last_activity = time.monotonic()
    pos = start_offset
    pending = b""
    while True:
        now = time.monotonic()
        if timeout > 0 and now - started >= timeout:
            return finish("timeout", f"queue wait timed out after {timeout}s")
        if idle_timeout > 0 and now - last_activity >= idle_timeout:
            return finish("idle_timeout", f"queue idle timed out after {idle_timeout}s")
        try:
            with open(path, "rb") as rollout:
                rollout.seek(pos)
                chunk = rollout.read(65536)
                pos = rollout.tell()
        except OSError:
            chunk = b""
        if not chunk:
            time.sleep(0.1)
            continue
        last_activity = time.monotonic()
        records, pending = pending + chunk, b""
        for line in records.splitlines(keepends=True):
            try:
                event = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                if not line.endswith((b"\n", b"\r")):
                    pending = line
                continue
            if not isinstance(event, dict) or not isinstance(event.get("payload"), dict):
                continue
            payload = event["payload"]
            if event.get("type") == "response_item":
                if text := _assistant_message(payload):
                    last_text = text
                    if stream:
                        print(text, flush=True)
            elif event.get("type") == "event_msg":
                kind = payload.get("type")
                if kind == "task_complete":
                    if not last_text and payload.get("last_agent_message"):
                        last_text = payload["last_agent_message"]
                        if stream:
                            print(last_text, flush=True)
                    return finish("completed")
                if kind == "turn_aborted":
                    return finish("aborted", payload.get("message") or "turn aborted")
                if kind == "error" and not payload.get("will_retry", payload.get("willRetry", False)):
                    return finish("error", payload.get("message") or "rollout error")


def run_queue_mode(args: argparse.Namespace, prompt: str) -> Json:
    """Record the byte offset before submitting, even for a very fast worker."""
    rollout = find_rollout_file(args.thread_id) if not args.no_wait else None
    start_offset = os.path.getsize(rollout) if rollout else 0
    command = [config.codex_bin(), "queue"]
    if args.cwd:
        command.extend(["-C", os.path.abspath(args.cwd)])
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
        args.thread_id, start_offset, args.timeout, args.stream, args.idle_timeout
    )
