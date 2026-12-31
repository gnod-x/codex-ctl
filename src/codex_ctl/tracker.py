"""Thread-safe observations for one Codex turn."""

from __future__ import annotations

import json
import sys
import threading
import time
from collections import Counter
from copy import deepcopy
from typing import Any, TextIO

from .rpc import AppServerClient, Json


def _short(value: Any, limit: int = 100) -> str:
    line = " ".join(str(value or "").split())
    return line if len(line) <= limit else line[: limit - 3] + "..."


def format_token_usage(usage: Json | None) -> str:
    """Report current context, cache share and cumulative output."""
    if not usage:
        return ""
    last = usage.get("last") or usage.get("last_token_usage") or {}
    total = usage.get("total") or usage.get("total_token_usage") or {}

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


def fail_safe_server_request(
    request_id: Any, method: str, params: Json, *, quiet: bool = False
) -> Json | None:
    """Decline known interactive requests. The RPC layer rejects unknown methods."""
    if not quiet:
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


def format_warning(method: str, params: Json) -> str | None:
    if method == "autoApprovalReview/strictReviewRequired":
        return f"{method}: Strict review required"
    if method in ("guardianWarning", "warning", "configWarning"):
        detail = params.get("message") or params.get("summary") or params.get("details")
        return f"{method}: {_short(detail, 180)}"
    return None


class TurnTracker:
    """Serialize reader callbacks and progress reporting under a single lock."""

    def __init__(
        self,
        thread_id: str,
        *,
        stream: bool = False,
        quiet: bool = False,
        defer_until_bound: bool = False,
        events_file: TextIO | None = None,
        compact_only: bool = False,
        ignore_turn_ids: set[str] | None = None,
    ) -> None:
        self.thread_id = thread_id
        self.done = threading.Event()
        self._lock = threading.Lock()
        self._stream = stream
        self._quiet = quiet
        self._events_file = events_file
        self._events_error: str | None = None
        self._compact_only = compact_only
        self._ignore_turn_ids = frozenset(ignore_turn_ids or ())
        self._turn_id: str | None = None
        # Fast servers may complete a turn before the caller of turn/start wakes.
        self._early: list[tuple[str, Json]] | None = [] if defer_until_bound else None
        self._last_activity = self._last_log = time.monotonic()
        self._last_delta_at: float | None = None
        self._retries = 0
        self._active_cmds: dict[str, str] = {}
        self._active_tools: dict[str, str] = {}
        self._work_started_count = 0
        self._cmd_started: dict[str, float] = {}
        self._files_changed = 0
        self._completed_file_change_ids: set[str] = set()
        self._chunks: list[str] = []
        self._message_id: str | None = None
        self._final_text = ""
        self._streamed_item_ids: set[str] = set()
        self._final_item_id: str | None = None
        self._final_phase: str | None = None
        self._compaction_ids: set[str] = set()
        self._compaction_starts: set[str] = set()
        self._anon_in_stretch = False
        self._unpaired_anonymous = 0
        self._unpaired_items = 0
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
                if self._active_tools:
                    suffix += f" active_tool={_short(', '.join(self._active_tools.values()))}"
                self._log(f"heartbeat elapsed={elapsed:.1f}s idle={idle:.1f}s{suffix}")
            return idle

    def snapshot(self) -> Json:
        with self._lock:
            return {
                "turn_id": self._turn_id,
                "status": self._status,
                "error": self._error,
                "events_error": self._events_error,
                "usage": deepcopy(self._usage),
                "compacted_count": self._compacted,
                "files_changed": self._files_changed,
                "delta_text": "".join(self._chunks),
                "final_text": self._final_text,
                "streamed_item_ids": self._streamed_item_ids.copy(),
                "final_item_id": self._final_item_id,
                "final_phase": self._final_phase,
                "active_cmds": self._active_cmds.copy(),
                "active_tools": self._active_tools.copy(),
                "cmd_started": self._cmd_started.copy(),
                "work_started_count": self._work_started_count,
                "last_activity": self._last_activity,
                "last_delta_at": self._last_delta_at,
                "retries": self._retries,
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
                if self._events_file is not None:
                    event = json.dumps({"method": method, "params": params}, ensure_ascii=False)
                    try:
                        self._events_file.write(event + "\n")
                        self._events_file.flush()
                    except OSError as exc:
                        self._events_error = f"events-file write failed: {exc}"
                        self._events_file = None
            elif self._compact_only:
                return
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
        if turn_id in self._ignore_turn_ids or turn.get("id") in self._ignore_turn_ids:
            return
        if self._compact_only and method == "turn/started" and self._turn_id is None and turn_id:
            self._turn_id = turn_id
        if self._turn_id and turn_id and self._turn_id != turn_id:
            return

        if method == "_eof":
            self._status = "eof"
            self._error = "app-server stdout EOF"
            if params["tail"]:
                self._error += ": " + params["tail"]
            self.done.set()
        elif method == "item/agentMessage/delta":
            self._anon_in_stretch = False
            self._delta(params.get("itemId"), params.get("delta"))
        elif method in ("item/commandExecution/outputDelta", "item/fileChange/outputDelta"):
            self._anon_in_stretch = False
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
            self._review(params)
        elif warning := format_warning(method, params):
            self._log(warning)
        elif method == "turn/plan/updated":
            self._anon_in_stretch = False
            steps = params.get("plan") or []
            counts = Counter(step.get("status", "?") for step in steps if isinstance(step, dict))
            summary = ", ".join(f"{key}={count}" for key, count in counts.items())
            self._log(f"plan: {len(steps)} step(s)" + (f" ({summary})" if summary else ""))
        elif method == "thread/tokenUsage/updated":
            self._usage = deepcopy(params.get("tokenUsage") or params.get("usage"))
        elif method == "error":
            message = _error_message(params.get("error"))
            retry = params.get("willRetry", False)
            if retry is True:
                self._retries += 1
            else:
                self._error = message
                if self._compact_only:
                    self._status = "error"
                    self.done.set()
            self._log(f"error(willRetry={retry}): {_short(message, 240)}")
        elif method == "turn/completed":
            if self._compact_only and turn.get("status") not in ("failed", "interrupted"):
                return
            self._status = turn.get("status") or "completed"
            if self._status == "completed":
                self._error = None
            else:
                self._error = _error_message(turn.get("error")) or self._error
            self.done.set()

    def _review(self, params: Json) -> None:
        review = params.get("review") or params.get("autoApprovalReview") or {}
        status = review.get("status")
        if not status or status == "approved":
            return
        context = []
        if risk := review.get("riskLevel"):
            context.append(f"risk={_short(risk)}")
        action = params.get("action")
        if isinstance(action, dict):
            action = (action.get("command") or action.get("argv") or action.get("host")
                      or action.get("toolName") or action.get("type"))
        if isinstance(action, list):
            action = " ".join(map(str, action))
        if action:
            context.append(f"action={_short(action)}")
        suffix = f" [{' '.join(context)}]" if context else ""
        self._log(f"autoReview({status}): {_short(review.get('rationale'))}{suffix}")

    def _delta(self, item_id: str | None, delta: str | None) -> None:
        if not delta:
            return
        self._last_delta_at = time.monotonic()
        if self._message_id and item_id and self._message_id != item_id:
            delta = "\n\n" + delta
        self._message_id = item_id or self._message_id
        self._chunks.append(delta)
        if self._stream:
            print(delta, end="", flush=True)
            if item_id:
                self._streamed_item_ids.add(item_id)

    def _item(self, params: Json, *, completed: bool) -> None:
        item = params.get("item") or {}
        item_id = item.get("id") or params.get("itemId") or ""
        kind = item.get("type")
        if kind and kind != "contextCompaction":
            self._anon_in_stretch = False
        if kind == "commandExecution":
            self._command(item_id, item, completed)
        elif kind == "contextCompaction":
            if completed:
                self._compaction(item_id or None)
            elif item_id not in self._compaction_starts:
                self._compaction_starts.add(item_id)
                self._log("compaction: started")
        elif completed and kind == "fileChange":
            count = len(item.get("changes") or [])
            status = item.get("status")
            suffix = ""
            if status in ("failed", "declined"):
                suffix = f"(status={status})"
            elif status in (None, "completed"):
                if item_id in self._completed_file_change_ids:
                    return
                if item_id:
                    self._completed_file_change_ids.add(item_id)
                self._files_changed += count
            self._log(f"fileChange{suffix}: {count} file(s)")
        elif kind in ("mcpToolCall", "collabAgentToolCall"):
            label = "/".join(filter(None, (item.get("server"), item.get("tool"))))
            if completed:
                previous = self._active_tools.pop(item_id, "")
                self._log(f"{kind}({item.get('status') or 'completed'}): {_short(label or previous)}")
            else:
                self._active_tools[item_id] = _short(label)
                self._work_started_count += 1
                self._log(f"{kind}(start): {_short(label)}")
        elif kind == "subAgentActivity":
            agent = item.get("agentPath") or item.get("agentThreadId") or item_id
            self._log(f"subAgentActivity({item.get('kind') or 'update'}): {_short(agent)}")
        elif kind == "webSearch":
            self._log(f"webSearch: {_short(item.get('query'))}")
        elif completed and kind == "exitedReviewMode":
            review = item.get("review")
            if isinstance(review, str) and review.strip() and self._final_phase != "final_answer":
                self._final_text, self._final_phase = review, "review"
                self._final_item_id = item_id
        elif completed and kind == "agentMessage":
            text = item.get("text")
            phase = item.get("phase")
            if isinstance(text, str) and text.strip():
                if phase == "final_answer" or self._final_phase not in ("final_answer", "review"):
                    self._final_text, self._final_phase = text, phase
                    self._final_item_id = item_id

    def _command(self, item_id: str, item: Json, completed: bool) -> None:
        now = time.monotonic()
        command = _short(item.get("command") or item.get("cmd"))
        if not completed:
            self._active_cmds[item_id] = command
            self._cmd_started[item_id] = now
            self._work_started_count += 1
            self._log(f"cmd(start): {command}")
            return
        previous = self._active_cmds.pop(item_id, "")
        started = self._cmd_started.pop(item_id, now)
        ms = item.get("durationMs")
        seconds = ms / 1000 if isinstance(ms, (float, int)) else now - started
        outcome = f"exit={item.get('exitCode')}"
        if item.get("exitCode") is None and item.get("status") in ("declined", "failed"):
            outcome = f"status={item['status']}"
        self._log(f"cmd({outcome}, {seconds:.1f}s): {command or previous}")

    def _compaction(self, item_id: str | None) -> None:
        # Progress separates anonymous events, but their matching items can
        # arrive much later. Retain unmatched counts for the entire turn.
        if item_id is None:
            if self._anon_in_stretch:
                return
            self._anon_in_stretch = True
            if self._unpaired_items:
                self._unpaired_items -= 1
                return
            self._unpaired_anonymous += 1
        else:
            if item_id in self._compaction_ids:
                return
            self._compaction_ids.add(item_id)
            if self._unpaired_anonymous:
                self._unpaired_anonymous -= 1
                return
            self._unpaired_items += 1
            self._anon_in_stretch = False
        self._compacted += 1
        self._log("compaction: completed" if item_id else "compaction: thread/compacted")
        if self._compact_only:
            self._status = "compacted"
            self.done.set()


def make_turn_tracker(
    target_thread_id: str,
    *,
    stream: bool = False,
    quiet: bool = False,
    client: AppServerClient | None = None,
    events_file: TextIO | None = None,
    compact_only: bool = False,
    ignore_turn_ids: set[str] | None = None,
) -> TurnTracker:
    """Optionally subscribe before sending turn/start, then bind its returned ID."""
    tracker = TurnTracker(
        target_thread_id, stream=stream, quiet=quiet, events_file=events_file,
        defer_until_bound=client is not None and not compact_only, compact_only=compact_only,
        ignore_turn_ids=ignore_turn_ids,
    )
    if client is not None:
        client.on_notification = tracker.on_notification
        client.on_eof = tracker.on_eof
    return tracker
