"""Command-line interface for local Codex threads."""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import signal
import subprocess
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import TextIO

from . import __version__, config
from .rpc import AppServerClient, Json
from .runner import (
    SANDBOX_TYPES,
    run_compaction,
    run_queue_mode,
    run_rpc_turn,
    sandbox_policy,
    thread_options,
    latest_thread_usage,
)
from .tracker import fail_safe_server_request, format_warning

APPROVAL_POLICIES = ("untrusted", "on-request", "never")
APPROVALS_REVIEWERS = ("user", "auto_review", "guardian_subagent")
SUMMARIES = ("auto", "concise", "detailed", "none")
PROMPT_COMMANDS = ("start", "send", "queue", "fork", "steer")


def _log(message: str) -> None:
    print(f"[codex-ctl] {message}", file=sys.stderr, flush=True)


def _absolute(value: str) -> str:
    return os.path.abspath(os.path.expanduser(value))


def read_prompt(
    prompt_arg: str | None, prompt_file: str | None, *, optional: bool = False
) -> str | None:
    if prompt_file and prompt_file != "-":
        text = Path(prompt_file).expanduser().read_text(encoding="utf-8")
    elif prompt_file == "-" or prompt_arg == "-":
        text = sys.stdin.read()
    elif prompt_arg is not None:
        text = prompt_arg
    elif optional:
        return None
    else:
        text = "" if sys.stdin.isatty() else sys.stdin.read()
    if not text.strip():
        raise ValueError("Provide a non-empty prompt, -f FILE, or stdin")
    return text.strip()


def _images(values: list[str] | None) -> list[Json]:
    images = []
    for value in values or ():
        if value.lower().startswith(("http://", "https://", "data:")):
            images.append({"type": "image", "url": value})
        else:
            path = _absolute(value)
            if not os.path.isfile(path):
                raise ValueError(f"Local image file not found: {value}")
            images.append({"type": "localImage", "path": path})
    return images


def _output_schema(filename: str | None) -> Json | None:
    if filename is None:
        return None

    def invalid_constant(value: str) -> None:
        raise ValueError("Invalid JSON constant in --output-schema")

    schema = json.loads(
        Path(filename).expanduser().read_text(encoding="utf-8"), parse_constant=invalid_constant
    )
    if not isinstance(schema, dict):
        raise ValueError("--output-schema must contain a JSON object")
    return schema


@contextmanager
def _events(filename: str | None) -> Iterator[TextIO | None]:
    if filename is None:
        yield None
        return
    path = os.path.expanduser(filename)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    # Do not retry a failed buffered flush at close and mask the turn result.
    raw = os.fdopen(fd, "ab", buffering=0)
    with io.TextIOWrapper(raw, encoding="utf-8", write_through=True) as output:
        yield output


def _client(args: argparse.Namespace) -> AppServerClient:
    def setup_notification(method: str, params: Json) -> None:
        # Configuration warnings often arrive before a turn can subscribe.
        if not args.quiet and params.get("threadId") in (None, getattr(args, "thread_id", None)):
            if message := format_warning(method, params):
                _log(message)

    return AppServerClient(
        _effective_socket(args), on_notification=setup_notification,
        on_server_request=partial(fail_safe_server_request, quiet=args.quiet),
    )


def _effective_socket(args: argparse.Namespace) -> str | None:
    if args.sock:
        return args.sock
    if not (getattr(args, "auto_sock", False) or config.auto_socket()):
        return None
    path = config.default_socket()
    return path if os.path.exists(path) else None


def check_daemon_status(sock_path: str | None) -> Json:
    target = sock_path or config.default_socket()
    try:
        proc = subprocess.run(
            [config.codex_bin(), "app-server", "daemon", "version"],
            capture_output=True,
            encoding="utf-8",
            timeout=10,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return json.loads(proc.stdout)
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        return {"status": "unknown", "socketPath": target, "error": str(exc)}
    return {"status": "unavailable", "socketPath": target}


def cmd_status(args: argparse.Namespace) -> Json:
    target = args.sock or config.default_socket()
    daemon = {} if args.sock else check_daemon_status(target)
    reported = daemon.get("socketPath")
    custom = bool(args.sock or (reported and _absolute(reported) != _absolute(target)))
    if custom:
        args.sock = target
        daemon = {"status": "unreachable", "socketPath": target}
    params = {"limit": args.limit, "sortKey": "updated_at", "sortDirection": "desc"}
    if args.cwd:
        params["cwd"] = _absolute(args.cwd)
    if args.search is not None:
        params["searchTerm"] = args.search
    if args.archived:
        params["archived"] = True
    result = {"ok": True, "daemon": daemon, "threads": [], "error": None}
    try:
        with _client(args) as client:
            info = client.initialize()
            if custom:
                daemon.update(status="reachable", userAgent=info.get("userAgent"))
            response = client.request("thread/list", params, timeout=15)
            result["threads"] = response.get("data") or []
    except (RuntimeError, OSError) as exc:
        result.update(_failure(args, exc))

    if args.json:
        return result
    if custom:
        print(f"Daemon: {daemon['status']} (userAgent={daemon.get('userAgent')})")
    else:
        print(
            f"Daemon: {daemon.get('status')} "
            f"(cli={daemon.get('cliVersion')}, server={daemon.get('appServerVersion')})"
        )
    print(f"Socket: {daemon.get('socketPath') or args.sock or config.default_socket()}")
    if result["ok"]:
        print(f"Recent threads: {len(result['threads'])}")
        for thread in result["threads"]:
            label = thread.get("name") or thread.get("preview") or ""
            name = " ".join(label.split())[:48]
            model = thread.get("model") or thread.get("modelProvider") or ""
            updated = thread.get("updatedAt")
            stamp = "-"
            if isinstance(updated, (int, float)):
                stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(updated))
            print(f"  {thread.get('id', '?')}  [{stamp}]  {model}  {thread.get('cwd', '')}  {name}")
    return result


def cmd_models(args: argparse.Namespace) -> Json:
    models = []
    params = {"includeHidden": args.all}
    seen = set()
    with _client(args) as client:
        client.initialize()
        while True:
            page = client.request("model/list", params)
            models.extend(m for m in page.get("data", []) if args.all or not m.get("hidden"))
            cursor = page.get("nextCursor")
            if cursor is None:
                break
            if cursor in seen:
                raise RuntimeError("model/list repeated a pagination cursor")
            seen.add(cursor)
            params["cursor"] = cursor
    if not args.json:
        for model in models:
            default = " (default)" if model.get("isDefault") else ""
            efforts = ", ".join(
                entry["reasoningEffort"] for entry in model.get("supportedReasoningEfforts") or []
            )
            print(
                f"{model['id']}{default}  effort={model.get('defaultReasoningEffort')} "
                f"[{efforts}]  {model.get('description') or ''}"
            )
    return {"ok": True, "models": models}


def extract_last_assistant_text_from_thread(thread: Json) -> str:
    for turn in reversed(thread.get("turns") or []):
        for item in reversed(turn.get("items") or []):
            text = item.get("text")
            if item.get("type") == "agentMessage" and isinstance(text, str) and text.strip():
                return text
    return ""


def _thread_status(thread: Json) -> str:
    status = thread.get("status")
    if isinstance(status, dict):
        status = status.get("type") or status.get("status")
    if status:
        return status
    for key in ("active", "isActive"):
        if key in thread:
            return "active" if thread[key] else "inactive"
    return "-"


def cmd_read(args: argparse.Namespace) -> Json:
    with _client(args) as client:
        client.initialize()
        result = client.request(
            "thread/read",
            {"threadId": args.thread_id, "includeTurns": args.turns or args.last_assistant},
            timeout=20,
        )
    thread = result.get("thread") or {}
    if args.last_assistant:
        text = extract_last_assistant_text_from_thread(thread)
        if not text:
            raise ValueError("No assistant message found in this thread")
        return {"ok": True, "threadId": args.thread_id, "text": text}
    if args.json:
        return thread
    print(f"ID:      {thread.get('id')}")
    print(f"Name:    {thread.get('name') or '(unnamed)'}")
    print(f"CWD:     {thread.get('cwd')}")
    print(f"Model:   {thread.get('model') or thread.get('modelProvider')}")
    if thread.get("reasoningEffort"):
        print(f"Effort:  {thread['reasoningEffort']}")
    print(f"Source:  {thread.get('source')}")
    print(f"Status:  {_thread_status(thread)}")
    if args.turns:
        turns = thread.get("turns") or []
        print(f"Turns:   {len(turns)}")
        for index, turn in enumerate(turns, 1):
            fields = [f"  - #{index} {turn.get('id')} status={turn.get('status')}"]
            if (ms := turn.get("durationMs")) is not None:
                fields.append(f"duration={ms}ms")
            if turn.get("status") in ("failed", "interrupted"):
                error = turn.get("error")
                if isinstance(error, dict):
                    error = error.get("message")
                fields.append("error=" + " ".join(str(error or turn["status"]).split())[:160])
            if items := turn.get("items"):
                counts = Counter(item.get("type", "?") for item in items)
                summary = ", ".join(f"{key}={value}" for key, value in counts.items())
                fields.append(f"items={len(items)} ({summary})")
            print(" ".join(fields))
    return {"ok": True}


def cmd_control(args: argparse.Namespace) -> Json:
    if not args.sock:
        args.sock = config.default_socket()
        if not os.path.exists(args.sock):
            raise ValueError(
                f"{args.command} requires a running app-server daemon socket (--sock PATH). "
                "For a local --stdio turn, send SIGINT or SIGTERM to its controller process."
            )
    params = {"threadId": args.thread_id}
    if args.command == "steer":
        text = read_prompt(args.prompt, args.prompt_file)
        params["expectedTurnId"] = args.turn_id
        params["input"] = [{"type": "text", "text": text}, *_images(args.image)]
    else:
        params["turnId"] = args.turn_id
    with _client(args) as client:
        client.initialize()
        reply = client.request(f"turn/{args.command}", params, timeout=15)
    turn_id = (reply or {}).get("turnId") or args.turn_id
    if not args.json:
        action = "Interrupt requested" if args.command == "interrupt" else "Steering sent"
        print(f"{action} for thread={args.thread_id} turn={turn_id}")
    return {"ok": True, "threadId": args.thread_id, "turnId": turn_id}


def cmd_revert(args: argparse.Namespace) -> Json:
    params = {"threadId": args.thread_id, "beforeTurnId": args.before_turn}
    with _client(args) as client:
        client.initialize()
        response = client.request("thread/revert", params)
    if not args.json:
        print(f"Reverted thread={args.thread_id} to before turn={args.before_turn}")
    return {"ok": True, **params, **response}


def cmd_compact(args: argparse.Namespace) -> Json:
    with _client(args) as client:
        client.initialize()
        response = client.request("thread/resume", {"threadId": args.thread_id})
        turns = (response.get("thread") or {}).get("turns") or []
        result = run_compaction(
            client, args.thread_id, timeout=args.timeout, quiet=args.quiet,
            ignore_turn_ids={turn["id"] for turn in turns if turn.get("id")},
        )
    if result["ok"] and not args.json:
        print(f"Compacted thread={args.thread_id} in {result['elapsedSec']}s")
    return result


def cmd_resume_tui(args: argparse.Namespace) -> None:
    executable = config.codex_bin()
    command = [executable, "resume"]
    if not args.no_approve_for_me:
        command.append("--approve-for-me")
    if args.cwd:
        command.extend(["-C", _absolute(args.cwd)])
    command.append(args.thread_id)
    os.execvp(executable, command)


def resolve_policy(args: argparse.Namespace) -> tuple[str | None, str | None, str | None]:
    if args.command == "start" or args.approve_for_me:
        return (
            args.sandbox or "workspace-write",
            args.approval_policy or "on-request",
            args.approvals_reviewer or "auto_review",
        )
    return args.sandbox, args.approval_policy, args.approvals_reviewer


def _create_thread(client: AppServerClient, options: Json, args: argparse.Namespace) -> Json:
    method = "thread/fork" if args.command == "fork" else "thread/start"
    response = client.request(method, options)
    thread_id = ((response or {}).get("thread") or {}).get("id")
    if not thread_id:
        raise RuntimeError(f"{method} returned no thread ID")
    args.thread_id = thread_id
    if args.name:
        try:
            client.request("thread/name/set", {"threadId": thread_id, "name": args.name}, timeout=10)
            response["thread"]["name"] = args.name
        except (OSError, RuntimeError) as exc:
            if not args.quiet:
                _log(f"warning: could not set thread name: {exc}")
    if args.save_id:
        path = Path(args.save_id).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(thread_id + "\n", encoding="utf-8")
    return response


def _review_target(args: argparse.Namespace) -> Json:
    if args.title is not None and args.commit is None:
        raise ValueError("--title requires --commit")
    if args.commit is not None:
        target = {"type": "commit", "sha": args.commit}
        if args.title is not None:
            target["title"] = args.title
        return target
    if args.base is not None:
        return {"type": "baseBranch", "branch": args.base}
    if args.custom is not None:
        return {"type": "custom", "instructions": args.custom}
    return {"type": "uncommittedChanges"}


def _wait_options(args: argparse.Namespace, events_file: TextIO | None) -> Json:
    return {
        "timeout": args.timeout, "idle_timeout": args.idle_timeout, "heartbeat": args.heartbeat,
        "timeout_grace": args.timeout_grace,
        "stream": args.stream, "quiet": args.quiet, "events_file": events_file,
    }


def _usage_context(usage: Json | None) -> tuple[float, float] | None:
    if not isinstance(usage, dict):
        return None
    last = usage.get("last") or usage.get("last_token_usage") or {}
    if not isinstance(last, dict):
        last = {}

    def value(camel: str, snake: str, *sources: Json) -> object:
        for source in sources:
            found = source.get(camel, source.get(snake))
            if found is not None:
                return found
        return None

    inputs = value("inputTokens", "input_tokens", last, usage)
    window = value("modelContextWindow", "model_context_window", usage)
    if (
        isinstance(inputs, bool) or not isinstance(inputs, (int, float))
        or isinstance(window, bool) or not isinstance(window, (int, float))
        or inputs < 0 or window <= 0
    ):
        return None
    try:
        if not math.isfinite(float(inputs)) or not math.isfinite(float(window)):
            return None
    except (OverflowError, ValueError):
        return None
    return inputs, window


def _response_usages(response: Json) -> list[Json]:
    candidates = []
    thread = response.get("thread")
    if isinstance(thread, dict):
        for key in ("tokenUsage", "token_usage", "usage"):
            if isinstance(thread.get(key), dict):
                candidates.append(thread[key])
        candidates.append(thread)
    for key in ("tokenUsage", "token_usage", "usage"):
        if isinstance(response.get(key), dict):
            candidates.append(response[key])
    return candidates


def _pre_turn_usage(thread_id: str, response: Json) -> tuple[float, float] | None:
    if context := _usage_context(latest_thread_usage(thread_id)):
        return context
    for usage in _response_usages(response):
        if context := _usage_context(usage):
            return context
    return None


def _pre_turn_compaction(
    client: AppServerClient, thread_id: str, response: Json, args: argparse.Namespace
) -> Json | None:
    threshold = getattr(args, "compact_at", None)
    context = _pre_turn_usage(thread_id, response) if threshold is not None else None
    if context is None:
        return None
    inputs, window = context
    ratio = inputs / window
    if ratio < threshold:
        return None
    if not args.quiet:
        _log(
            f"pre-turn compaction: ctx={inputs:g}/{window:g} ({ratio:.0%}) "
            f">= {threshold:.0%}"
        )
    thread = response.get("thread") or {}
    turns = thread.get("turns") if isinstance(thread, dict) else []
    ignore_turn_ids = {
        turn["id"] for turn in turns or []
        if isinstance(turn, dict) and isinstance(turn.get("id"), str) and turn["id"]
    }
    return run_compaction(
        client,
        thread_id,
        timeout=args.timeout,
        quiet=args.quiet,
        ignore_turn_ids=ignore_turn_ids,
    )


def cmd_review(args: argparse.Namespace) -> Json:
    target = _review_target(args)
    new = args.new or not args.thread_id
    cwd = _absolute(args.cwd) if args.cwd else (os.getcwd() if new else None)
    options = thread_options(
        cwd, args.model, "read-only" if new else None, "never" if new else None, None
    )
    if not new and args.compact_at is None:
        args.compact_at = config.default_compact_at(quiet=args.quiet)
    compaction = None
    with _events(args.events_file) as events, _client(args) as client:
        client.initialize()
        if new:
            _create_thread(client, options, args)
        else:
            response = client.request("thread/resume", {"threadId": args.thread_id, **options})
            compaction = _pre_turn_compaction(client, args.thread_id, response, args)
            if compaction is not None and not compaction["ok"]:
                return compaction
        result = run_rpc_turn(
            client, args.thread_id, review_target=target, **_wait_options(args, events)
        )
        if not new and compaction is not None:
            result["compacted"] = result.get("compacted", 0) + 1
        return result


_TURN_FLAGS = ("image", "output_schema", "add_dir", "network_access", "summary", "events_file")
_RPC_FLAGS = (
    "model", "effort", "sandbox", "approval_policy", "approvals_reviewer", "approve_for_me",
    "developer_instructions", "timeout_grace", "compact_at", *_TURN_FLAGS,
)


def _reject_flags(args: argparse.Namespace, flags: tuple[str, ...], context: str) -> None:
    supplied = [
        "--" + flag.replace("_", "-") for flag in flags
        if getattr(args, flag) is not None and getattr(args, flag) is not False
    ]
    if supplied:
        raise ValueError(f"{context} does not support {', '.join(supplied)}")


def cmd_turn(args: argparse.Namespace) -> Json:
    if args.via == "queue":
        if args.command == "send":
            _reject_flags(args, _RPC_FLAGS, "send --via queue")
        return run_queue_mode(args, read_prompt(args.prompt, args.prompt_file))
    if args.no_wait and not args.sock:
        raise ValueError(
            "--no-wait would terminate the local --stdio turn. "
            "Use queue, send --via queue, or keep the controller running."
        )

    if args.command == "send" and args.compact_at is None:
        args.compact_at = config.default_compact_at(quiet=args.quiet)

    fork = args.command == "fork"
    prompt = read_prompt(args.prompt, args.prompt_file, optional=fork)
    if prompt is None:
        _reject_flags(args, (*_TURN_FLAGS, "effort", "no_wait", "stream"), "fork without a prompt")
    images = _images(args.image)
    schema = _output_schema(args.output_schema)
    cwd = _absolute(args.cwd) if args.cwd else None
    sandbox, approval, reviewer = resolve_policy(args)
    roots = [_absolute(value) for value in args.add_dir or ()]
    if roots and sandbox and sandbox != "workspace-write":
        raise ValueError(f"--add-dir requires workspace-write, incompatible with {sandbox}")
    options = thread_options(cwd, args.model, sandbox, approval, reviewer, args.developer_instructions)
    if args.ephemeral:
        options["ephemeral"] = True
    if fork:
        options["threadId"] = args.thread_id
        if args.last_turn:
            options["lastTurnId"] = args.last_turn

    with _events(args.events_file) as events, _client(args) as client:
        client.initialize()
        if args.command == "send":
            response = client.request("thread/resume", {"threadId": args.thread_id, **options})
        else:
            response = _create_thread(client, options, args)
        if prompt is None:
            if not args.json:
                print(args.thread_id)
            return {
                "ok": True, "threadId": args.thread_id, "forkedFrom": options["threadId"],
                "thread": response["thread"],
            }
        policy = sandbox_policy(sandbox, roots, args.network_access, response.get("sandbox"))
        compaction = (
            _pre_turn_compaction(client, args.thread_id, response, args)
            if args.command == "send" else None
        )
        if compaction is not None and not compaction["ok"]:
            return compaction
        result = run_rpc_turn(
            client, args.thread_id, prompt,
            cwd=cwd, model=args.model, effort=args.effort, policy=policy,
            approval_policy=approval, approvals_reviewer=reviewer,
            images=images, output_schema=schema, summary=args.summary,
            wait=not args.no_wait, **_wait_options(args, events),
        )
        if compaction is not None:
            result["compacted"] = result.get("compacted", 0) + 1
        return result


class _UsageError(ValueError):
    """Keep argument errors on the same JSON output path as execution errors."""

    parsed: argparse.Namespace | None = None
    json_requested = False


class _Parser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)
        self.timer_defaults: dict[str, Callable[..., int]] = {}
        self.json_help = False

    def parse_known_args(self, args=None, namespace=None):
        # argparse calls this only for the selected subparser, including --help.
        args = list(sys.argv[1:] if args is None else args)
        # argparse normally rejects a second option in place of a text value.
        # Bind a literal --json to the preceding text option just like --name=--json.
        for index in range(len(args) - 1, 0, -1):
            if args[index] != "--json":
                continue
            action = self._option_string_actions.get(args[index - 1])
            if action and action.nargs is None and action.type is None and action.choices is None:
                args[index - 1:index + 1] = [args[index - 1] + "=--json"]
        quiet = "-q" in args or "--quiet" in args
        self.set_defaults(**{key: default(quiet=quiet) for key, default in self.timer_defaults.items()})
        self.json_help = "--json" in args and ("--help" in args or "-h" in args)
        if namespace is None:
            namespace = argparse.Namespace()
        try:
            return super().parse_known_args(args, namespace)
        except _UsageError as exc:
            # argparse copies a subparser's namespace to its parent only on success.
            if exc.parsed is None:
                exc.parsed = namespace
                exc.json_requested = "--json" in args
            raise

    def print_help(self, file=None) -> None:
        if self.json_help:
            print(json.dumps({"ok": True, "help": self.format_help()}), file=file)
        else:
            super().print_help(file)

    def error(self, message: str) -> None:
        raise _UsageError(message)


def _seconds(value: str) -> int:
    seconds = int(value)
    if seconds < 0:
        raise argparse.ArgumentTypeError("expected a non-negative integer")
    return seconds


def _ratio(value: str) -> float:
    try:
        ratio = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expected a number in (0, 1]") from exc
    if not 0.0 < ratio <= 1.0:
        raise argparse.ArgumentTypeError("expected a number in (0, 1]")
    return ratio


def _add_wait_flags(
    parser: _Parser, *, compact: bool = False, timeout_grace: bool = False
) -> None:
    parser.timer_defaults["timeout"] = config.default_timeout
    parser.add_argument(
        "--timeout", type=_seconds, help="Total wait in seconds (default: %(default)s, 0 disables)"
    )
    if compact:
        return
    parser.timer_defaults.update(
        idle_timeout=config.default_idle_timeout, heartbeat=config.default_heartbeat
    )
    parser.add_argument(
        "--idle-timeout", type=_seconds, help="Idle limit in seconds (default: %(default)s, 0 disables)"
    )
    parser.add_argument(
        "--heartbeat", type=_seconds, help="Heartbeat in seconds (default: %(default)s, 0 disables)"
    )
    parser.add_argument("--stream", action="store_true", help="Print assistant text as it arrives")
    if timeout_grace:
        parser.add_argument(
            "--timeout-grace", type=_seconds,
            help="Extend a timed-out active text stream by this many seconds (default: 120, 0 disables)",
        )


def _add_prompt_flags(parser: _Parser, *, images: bool = True) -> None:
    parser.add_argument("-f", "--prompt-file", help="Read UTF-8 text from a file or - for stdin")
    if images:
        parser.add_argument("-i", "--image", action="append", help="Attach a file or image URL (repeatable)")
    parser.add_argument("prompt", nargs="?", help="Prompt text or - for stdin (use -- before a leading dash)")


def _add_events_flag(parser: _Parser) -> None:
    parser.add_argument("--events-file", metavar="FILE", help="Append raw thread notifications as JSONL")


def _add_rpc_flags(parser: _Parser, *, start: bool = False) -> None:
    _add_prompt_flags(parser)
    _add_wait_flags(parser, timeout_grace=True)
    _add_events_flag(parser)
    parser.add_argument(
        "-C", "--cwd", default=os.getcwd() if start else None,
        help="Working directory (default: current directory)" if start else "Override the thread directory",
    )
    parser.add_argument(
        "-m", "--model", default=config.default_model() if start else None,
        help="Override the configured model",
    )
    parser.add_argument(
        "--effort", default=config.default_effort() if start else None,
        help="Override reasoning effort",
    )
    parser.add_argument("-s", "--sandbox", choices=tuple(SANDBOX_TYPES), help="Sandbox mode")
    parser.add_argument(
        "-a", "--approval-policy", choices=APPROVAL_POLICIES, help="When Codex may request approval"
    )
    parser.add_argument(
        "--approvals-reviewer", choices=APPROVALS_REVIEWERS, help="Who reviews approval requests"
    )
    parser.add_argument(
        "--approve-for-me", action="store_true",
        help="Use workspace-write, on-request and auto_review unless overridden (start defaults)",
    )
    parser.add_argument("--output-schema", metavar="FILE", help="Constrain the final answer with a JSON schema")
    parser.add_argument("--add-dir", action="append", metavar="DIR", help="Add a writable root (repeatable)")
    parser.add_argument("--network-access", action="store_true", help="Enable sandbox network access")
    parser.add_argument("--summary", choices=SUMMARIES, help="Reasoning summary style")
    parser.add_argument("--developer-instructions", metavar="TEXT", help="Set thread developer instructions")
    parser.add_argument("--no-wait", action="store_true", help="Return immediately (queue or proxy only)")
    parser.set_defaults(ephemeral=False)


def _add_creation_flags(parser: _Parser) -> None:
    parser.add_argument("--name", help="Set a thread name")
    parser.add_argument("--save-id", metavar="FILE", help="Write the new thread ID to this file")
    parser.add_argument("--ephemeral", action="store_true", help="Create an ephemeral thread")
    parser.set_defaults(via="rpc")


def build_parser() -> argparse.ArgumentParser:
    parser = _Parser(
        prog="codex-ctl",
        description="Control local Codex threads over app-server JSON-RPC or codex queue.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--sock", help="Connect RPC through app-server proxy at this Unix socket")
    parser.add_argument(
        "--auto-sock", action="store_true",
        help="Reuse the configured default daemon socket when it exists",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name: str, description: str, handler: Callable) -> _Parser:
        sub = commands.add_parser(name, help=description, description=description)
        sub.add_argument("--json", action="store_true", help="Print one JSON object (overrides --stream)")
        sub.add_argument("-q", "--quiet", action="store_true", help="Suppress progress on stderr")
        sub.add_argument(
            "--auto-sock", action="store_true", default=argparse.SUPPRESS,
            help="Reuse the configured default daemon socket when it exists",
        )
        if name != "queue":
            sub.add_argument("--sock", default=argparse.SUPPRESS, help="App-server daemon socket path")
        sub.set_defaults(func=handler)
        return sub

    status = command("status", "Show daemon status and recent threads", cmd_status)
    status.add_argument("-n", "--limit", type=_seconds, default=10, help="Number of threads (default: 10)")
    status.add_argument("-C", "--cwd", help="Filter by working directory")
    status.add_argument("--search", help="Filter by search term")
    status.add_argument("--archived", action="store_true", help="List archived threads")

    models = command("models", "List available models and reasoning efforts", cmd_models)
    models.add_argument("--all", action="store_true", help="Include hidden models")

    start = command("start", "Create a thread and run its first turn", cmd_turn)
    _add_rpc_flags(start, start=True)
    _add_creation_flags(start)

    send = command("send", "Continue an existing thread", cmd_turn)
    send.add_argument("thread_id", help="Thread ID")
    send.add_argument("--via", choices=("rpc", "queue"), default="rpc", help="Transport (default: rpc)")
    send.add_argument(
        "--compact-at", type=_ratio, metavar="RATIO",
        help="Compact the thread before this turn at or above the context-window ratio",
    )
    _add_rpc_flags(send)

    fork = command("fork", "Fork a thread, optionally running a turn (use - or -f - for stdin)", cmd_turn)
    fork.add_argument("thread_id", help="Source thread ID")
    fork.add_argument("--last-turn", metavar="TURN_ID", help="Last turn to include in the fork")
    _add_rpc_flags(fork)
    _add_creation_flags(fork)

    review = command("review", "Review changes in a new or existing thread", cmd_review)
    review.add_argument("thread_id", nargs="?", help="Resume this thread for the review")
    review.add_argument("--new", action="store_true", help="Always use a new read-only thread")
    review.add_argument("-C", "--cwd", help="Working directory for the review")
    review.add_argument("-m", "--model", help="Override the configured model")
    target = review.add_mutually_exclusive_group()
    target.add_argument("--uncommitted", action="store_true", help="Review uncommitted changes (default)")
    target.add_argument("--base", metavar="BRANCH", help="Compare with a base branch")
    target.add_argument("--commit", metavar="SHA", help="Review one commit")
    target.add_argument("--custom", metavar="TEXT", help="Use custom review instructions")
    review.add_argument("--title", help="Label for --commit")
    _add_wait_flags(review, timeout_grace=True)
    review.add_argument(
        "--compact-at", type=_ratio, metavar="RATIO",
        help="Compact the thread before this review at or above the context-window ratio",
    )
    _add_events_flag(review)
    review.set_defaults(name=None, save_id=None)

    compact = command("compact", "Compact a thread and wait for confirmation", cmd_compact)
    compact.add_argument("thread_id")
    _add_wait_flags(compact, compact=True)

    revert = command("revert", "Truncate paginated thread history before the selected turn", cmd_revert)
    revert.add_argument("thread_id")
    revert.add_argument("--before-turn", required=True, metavar="TURN_ID", help="First turn to remove")

    queue = command("queue", "Submit a message to a local queue worker", cmd_turn)
    queue.add_argument("thread_id", help="Thread ID or exact name (use an ID with --wait)")
    queue.add_argument("-C", "--cwd", help="Override the thread's working directory")
    _add_prompt_flags(queue, images=False)
    _add_wait_flags(queue)
    wait = queue.add_mutually_exclusive_group()
    wait.add_argument("--wait", dest="no_wait", action="store_false", help="Follow the local rollout")
    wait.add_argument("--no-wait", action="store_true", help="Return after submission (default)")
    queue.set_defaults(via="queue", no_wait=True)

    read = command("read", "Inspect a thread or its last assistant message", cmd_read)
    read.add_argument("thread_id")
    read.add_argument("--turns", action="store_true", help="Include turn history")
    read.add_argument("--last-assistant", action="store_true", help="Print only the last assistant text")

    interrupt = command("interrupt", "Request interruption of a running daemon turn", cmd_control)
    interrupt.add_argument("thread_id")
    interrupt.add_argument("turn_id")

    steer = command("steer", "Add input to a running daemon turn", cmd_control)
    steer.add_argument("thread_id")
    steer.add_argument("turn_id")
    _add_prompt_flags(steer)

    tui = commands.add_parser("resume-tui", help="Hand a thread to the interactive Codex TUI")
    tui.add_argument("thread_id")
    tui.add_argument("-C", "--cwd", help="Override the working directory")
    tui.add_argument("--no-approve-for-me", action="store_true", help="Omit --approve-for-me")
    tui.set_defaults(func=cmd_resume_tui)
    return parser


@contextmanager
def _interruptible() -> Iterator[None]:
    """Cover argument processing, stdin and RPC setup outside the runner's wait loops."""
    def interrupt(signum, frame):
        raise KeyboardInterrupt(signum)

    previous = {}
    try:
        if threading.current_thread() is threading.main_thread():
            for sig in (signal.SIGINT, signal.SIGTERM):
                previous[sig] = signal.signal(sig, interrupt)
        yield
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _failure(args: argparse.Namespace, exc: BaseException) -> Json:
    result = {"ok": False, "status": "error", "error": str(exc) or type(exc).__name__}
    if isinstance(exc, KeyboardInterrupt):
        sig = exc.args[0] if exc.args and exc.args[0] in (signal.SIGINT, signal.SIGTERM) else signal.SIGINT
        result.update(status="interrupted", signal=int(sig), error=f"interrupted by signal {int(sig)}")
    elif isinstance(exc, (TimeoutError, subprocess.TimeoutExpired)):
        result["status"] = "timeout"
    elif isinstance(exc, _UsageError):
        result["exitCode"] = 2
        args = exc.parsed or args
    for key, attr in (("threadId", "thread_id"), ("turnId", "turn_id")):
        if value := getattr(args, attr, None):
            result[key] = value
    return result


def emit_result(result: Json, args: argparse.Namespace) -> int:
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        if result.get("status") == "queued":
            print(result.get("text") or f"Queued for thread {result['threadId']}")
        elif not args.stream and "text" in result:
            if result["text"]:
                print(result["text"])
            elif result.get("turnId"):
                print(f"thread={result['threadId']} turn={result['turnId']} status={result['status']}")
        if result.get("ok") is False:
            _log(f"error: {result['error']}")
    if result.get("signal") in (signal.SIGINT, signal.SIGTERM):
        return 128 + int(result["signal"])
    return 0 if result.get("ok", True) else result.get("exitCode", 1)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    split = argv.index("--") if "--" in argv else len(argv)
    flags, literal = argv[:split], argv[split + 1:]
    args = argparse.Namespace(json=False, stream=False)
    try:
        with _interruptible():
            parser = build_parser()
            args, extra = parser.parse_known_args(flags, namespace=args)
            # An option after the thread ID may have consumed the optional
            # positional as absent. Only a literal after -- can start with '-'.
            if extra or literal:
                tail = extra + literal
                if (args.command in PROMPT_COMMANDS and args.prompt is None and len(tail) == 1
                        and (literal or tail[0] == "-" or not tail[0].startswith("-"))):
                    args.prompt = tail[0]
                else:
                    parser.error("unrecognized arguments: " + " ".join(tail))
            if args.sock:
                args.sock = os.path.expanduser(args.sock)
            if args.json:
                args.stream = False
            result = args.func(args)
    except (KeyboardInterrupt, RuntimeError, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        if isinstance(exc, _UsageError) and exc.parsed is not None:
            args.json = exc.json_requested
        result = _failure(args, exc)
    except Exception as exc:
        if not args.json:
            raise
        result = _failure(args, exc)
    return emit_result(result, args)
