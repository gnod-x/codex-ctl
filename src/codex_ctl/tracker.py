"""Thread-safe observations for one Codex turn."""

from __future__ import annotations

import sys
import threading
import time
from copy import deepcopy
from typing import Any

from .rpc import AppServerClient, Json


def _short(value: Any, limit: int = 100) -> str:
    line = " ".join(str(value or "").split())
    return line if len(line) <= limit else line[: limit - 3] + "..."


def format_token_usage(usage: Json | None) -> str:
    """Report current context, cache share and cumulative output."""
    if not usage:
        return ""
    last = usage.get("last") or {}
    total = usage.get("total") or {}

    def tokens(camel: str, snake: str, *sources: Json) -> Any:
        for source in sources:
            value = source.get(camel, source.get(snake))
            if value is not None:
                return value
        return None

    inputs = tokens("inputTokens", "input_tokens", last, usage)
    cached = tokens("cachedInputTokens", "cached_input_tokens", last, usage)
    outputs = tokens("outputTokens", "output_tokens", total, last, usage)
    window = tokens("modelContextWindow", "model_context_window", usage)
    context = str(inputs) if inputs is not None else "?"
    if window is not None:
        context += f"/{window}"
    fields = [f"ctx={context}"]
    if isinstance(cached, (int, float)):
        ratio = cached / inputs if isinstance(inputs, (int, float)) and inputs > 0 else 0
        fields.append(f"cached={ratio:.0%}")
    fields.append(f"out={outputs if outputs is not None else '?'}")
    return ", ".join(fields)


def fail_safe_server_request(request_id: Any, method: str, params: Json) -> Json | None:
    """Decline known interactive requests. The RPC layer rejects unknown methods."""
    print(f"[codex-ctl] declining non-interactive request: {method}", file=sys.stderr, flush=True)
    if method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
        return {"decision": "decline"}
    if method in ("applyPatchApproval", "execCommandApproval"):
        denial = {"rejection": "codex-ctl declined interactive approval in non-TTY mode"}
        return {"decision": {"denied": denial}}
    if method == "item/permissions/requestApproval":
        return {"permissions": {}}
    if method == "mcpServer/elicitation/request":
        return {"action": "decline"}
    return None


def _error_message(error: Any) -> str | None:
    if isinstance(error, dict):
        return error.get("message")
    return str(error) if error else None


class TurnTracker:
    """Serialize reader callbacks and progress reporting under a single lock."""

    def __init__(
        self,
        thread_id: str,
        *,
        stream: bool = False,
        quiet: bool = False,
        defer_until_bound: bool = False,
    ) -> None:
        self.thread_id = thread_id
        self.done = threading.Event()
        self._lock = threading.Lock()
        self._stream = stream
        self._quiet = quiet
        self._turn_id: str | None = None
        # Fast servers may complete a turn before the caller of turn/start wakes.
        self._early: list[tuple[str, Json]] | None = [] if defer_until_bound else None
        self._last_activity = self._last_log = time.monotonic()
        self._active_cmds: dict[str, str] = {}
        self._cmd_started: dict[str, float] = {}
        self._chunks: list[str] = []
        self._message_id: str | None = None
        self._final_text = ""
        self._final_phase: str | None = None
        self._compaction_ids: set[str] = set()
        self._compaction_starts: set[str] = set()
        self._compacted = 0
        self._status: str | None = None
        self._error: str | None = None
        self._usage: Json | None = None

    def _log(self, message: str) -> None:
        if not self._quiet:
            print(f"[codex-ctl] {message}", file=sys.stderr, flush=True)
            self._last_log = time.monotonic()

    def log(self, message: str) -> None:
        with self._lock:
            self._log(message)

    def bind_turn(self, turn_id: str) -> None:
        with self._lock:
            self._turn_id = turn_id
            for method, params in self._early or ():
                self._handle(method, params)
            self._early = None

    def progress(self, now: float, elapsed: float, heartbeat: float) -> float:
        """Emit a heartbeat after a quiet interval and return seconds idle."""
        with self._lock:
            idle = max(0.0, now - self._last_activity)
            if heartbeat > 0 and now - self._last_log >= heartbeat and not self.done.is_set():
                cmd = next(reversed(self._active_cmds.values()), "")
                suffix = f" active_cmd={cmd}" if cmd else ""
                self._log(f"heartbeat elapsed={elapsed:.1f}s idle={idle:.1f}s{suffix}")
            return idle

    def snapshot(self) -> Json:
        with self._lock:
            return {
                "turn_id": self._turn_id,
                "status": self._status,
                "error": self._error,
                "usage": deepcopy(self._usage),
                "compacted_count": self._compacted,
                "delta_text": "".join(self._chunks),
                "final_text": self._final_text,
                "active_cmds": self._active_cmds.copy(),
                "cmd_started": self._cmd_started.copy(),
                "last_activity": self._last_activity,
            }

    def on_eof(self, stderr_tail: str) -> None:
        with self._lock:
            self._receive("_eof", {"tail": stderr_tail})

    def on_notification(self, method: str, params: Json) -> None:
        thread_id = params.get("threadId")
        if not thread_id and isinstance(params.get("thread"), dict):
            thread_id = params["thread"].get("id")
        if thread_id and thread_id != self.thread_id:
            return
        with self._lock:
            if thread_id == self.thread_id:
                self._last_activity = time.monotonic()
            self._receive(method, params)

    def _receive(self, method: str, params: Json) -> None:
        if self._early is not None:
            self._early.append((method, params))
        else:
            self._handle(method, params)

    def _handle(self, method: str, params: Json) -> None:
        if self.done.is_set():
            return
        turn = params["turn"] if isinstance(params.get("turn"), dict) else {}
        turn_id = params.get("turnId") or turn.get("id")
        if self._turn_id and turn_id and self._turn_id != turn_id:
            return

        if method == "_eof":
            self._status = "eof"
            self._error = "app-server stdout EOF"
            if params["tail"]:
                self._error += ": " + params["tail"]
            self.done.set()
        elif method == "item/agentMessage/delta":
            self._delta(params.get("itemId"), params.get("delta"))
        elif method in ("item/started", "item/completed"):
            self._item(params, completed=method == "item/completed")
        elif method == "thread/compacted":
            self._compaction(None)
        elif method == "model/rerouted":
            self._log(
                f"modelRerouted: {params.get('fromModel')} -> {params.get('toModel')} "
                f"(reason={_short(params.get('reason'))})"
            )
        elif method == "item/autoApprovalReview/completed":
            review = params.get("review") or params.get("autoApprovalReview") or {}
            status = review.get("status")
            if status and status != "approved":
                self._log(f"autoReview({status}): {_short(review.get('rationale'))}")
        elif method == "thread/tokenUsage/updated":
            self._usage = deepcopy(params.get("tokenUsage") or params.get("usage"))
        elif method == "error":
            message = _error_message(params.get("error"))
            retry = params.get("willRetry", False)
            if not retry:
                self._error = message
            self._log(f"error(willRetry={retry}): {_short(message, 240)}")
        elif method == "turn/completed":
            self._status = turn.get("status") or "completed"
            if self._status == "completed":
                self._error = None
            else:
                self._error = _error_message(turn.get("error")) or self._error
            self.done.set()

    def _delta(self, item_id: str | None, delta: str | None) -> None:
        if not delta:
            return
        if self._message_id and item_id and self._message_id != item_id:
            delta = "\n\n" + delta
        self._message_id = item_id or self._message_id
        self._chunks.append(delta)
        if self._stream:
            print(delta, end="", flush=True)

    def _item(self, params: Json, *, completed: bool) -> None:
        item = params.get("item") or {}
        item_id = item.get("id") or params.get("itemId") or ""
        kind = item.get("type")
        if kind == "commandExecution":
            self._command(item_id, item, completed)
        elif kind == "contextCompaction":
            if completed:
                self._compaction(item_id)
            elif item_id not in self._compaction_starts:
                self._compaction_starts.add(item_id)
                self._log("compaction: started")
        elif completed and kind == "fileChange":
            self._log(f"fileChange: {len(item.get('changes') or [])} file(s)")
        elif completed and kind == "agentMessage":
            text = item.get("text")
            phase = item.get("phase")
            if isinstance(text, str) and text.strip():
                if phase == "final_answer" or self._final_phase != "final_answer":
                    self._final_text, self._final_phase = text, phase

    def _command(self, item_id: str, item: Json, completed: bool) -> None:
        now = time.monotonic()
        command = _short(item.get("command") or item.get("cmd"))
        if not completed:
            self._active_cmds[item_id] = command
            self._cmd_started[item_id] = now
            self._log(f"cmd(start): {command}")
            return
        previous = self._active_cmds.pop(item_id, "")
        started = self._cmd_started.pop(item_id, now)
        ms = item.get("durationMs")
        seconds = ms / 1000 if isinstance(ms, (float, int)) else now - started
        self._log(f"cmd(exit={item.get('exitCode')}, {seconds:.1f}s): {command or previous}")

    def _compaction(self, item_id: str | None) -> None:
        # thread/compacted has no item ID. It can precede or follow the item.
        if item_id is not None:
            self._compaction_ids.add(item_id)
        count = max(1, len(self._compaction_ids))
        if count > self._compacted:
            self._compacted = count
            self._log("compaction: completed" if item_id is not None else "compaction: thread/compacted")


def make_turn_tracker(
    target_thread_id: str,
    *,
    stream: bool = False,
    quiet: bool = False,
    client: AppServerClient | None = None,
) -> TurnTracker:
    """Optionally subscribe before sending turn/start, then bind its returned ID."""
    tracker = TurnTracker(
        target_thread_id, stream=stream, quiet=quiet, defer_until_bound=client is not None
    )
    if client is not None:
        client.on_notification = tracker.on_notification
        client.on_eof = tracker.on_eof
    return tracker
