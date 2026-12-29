"""Command-line interface for local Codex threads."""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from . import __version__, config
from .rpc import AppServerClient, Json
from .runner import SANDBOX_TYPES, run_queue_mode, run_rpc_turn, thread_options
from .tracker import fail_safe_server_request


def _log(message: str) -> None:
    print(f"[codex-ctl] {message}", file=sys.stderr, flush=True)


def _json(data: Json) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def read_prompt(prompt_arg: str | None, prompt_file: str | None) -> str:
    if prompt_file and prompt_file != "-":
        text = Path(prompt_file).expanduser().read_text(encoding="utf-8")
    elif prompt_file == "-" or prompt_arg == "-" or (prompt_arg is None and not sys.stdin.isatty()):
        text = sys.stdin.read()
    else:
        text = prompt_arg or ""
    if not text.strip():
        raise ValueError("Provide a non-empty prompt, -f FILE, or stdin")
    return text.strip()


def emit_result(result: Json, args: argparse.Namespace) -> int:
    if args.json:
        _json(result)
    else:
        if result.get("status") == "queued":
            print(result.get("text") or f"Queued for thread {result['threadId']}")
        elif not args.stream:
            if result.get("text"):
                print(result["text"])
            elif result.get("turnId"):
                print(
                    f"thread={result['threadId']} turn={result['turnId']} "
                    f"status={result['status']}"
                )
        if not result.get("ok") and result.get("error"):
            _log(f"error: {result['error']}")
    if result.get("signal") in (signal.SIGINT, signal.SIGTERM):
        return 128 + int(result["signal"])
    return 0 if result.get("ok") else result.get("exitCode", 1)


def check_daemon_status(sock_path: str | None) -> Json:
    target = sock_path or config.DEFAULT_SOCKET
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


def cmd_status(args: argparse.Namespace) -> int:
    daemon = check_daemon_status(args.sock)
    threads = []
    error = None
    try:
        with AppServerClient(args.sock) as client:
            client.initialize()
            response = client.request(
                "thread/list",
                {"limit": args.limit, "sortKey": "updated_at", "sortDirection": "desc"},
                timeout=15,
            )
            threads = (response or {}).get("data") or []
    except (RuntimeError, OSError) as exc:
        error = str(exc)

    if args.json:
        _json({"daemon": daemon, "threads": threads, "error": error})
        return int(error is not None)
    print(
        f"Daemon: {daemon.get('status')} "
        f"(cli={daemon.get('cliVersion')}, server={daemon.get('appServerVersion')})"
    )
    print(f"Socket: {daemon.get('socketPath') or args.sock or config.DEFAULT_SOCKET}")
    if error:
        _log(f"error: {error}")
        return 1

    print(f"Recent threads: {len(threads)}")
    for thread in threads:
        label = thread.get("name") or thread.get("preview") or ""
        name = " ".join(label.split())[:48]
        model = thread.get("model") or thread.get("modelProvider") or ""
        updated = thread.get("updatedAt")
        stamp = "-"
        if isinstance(updated, (int, float)):
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(updated))
        print(f"  {thread.get('id', '?')}  [{stamp}]  {model}  {thread.get('cwd', '')}  {name}")
    return 0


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


def cmd_read(args: argparse.Namespace) -> int:
    with AppServerClient(args.sock) as client:
        client.initialize()
        result = client.request(
            "thread/read",
            {"threadId": args.thread_id, "includeTurns": args.turns or args.last_assistant},
            timeout=20,
        )
    thread = (result or {}).get("thread") or {}
    if args.last_assistant:
        text = extract_last_assistant_text_from_thread(thread)
        if text:
            print(text)
        return 0 if text else 1
    if args.json:
        _json(thread)
        return 0

    print(f"ID:      {thread.get('id')}")
    print(f"Name:    {thread.get('name') or '(unnamed)'}")
    print(f"CWD:     {thread.get('cwd')}")
    print(f"Model:   {thread.get('model') or thread.get('modelProvider')}")
    print(f"Source:  {thread.get('source')}")
    print(f"Status:  {_thread_status(thread)}")
    if args.turns:
        turns = thread.get("turns") or []
        print(f"Turns:   {len(turns)}")
        for index, turn in enumerate(turns, 1):
            ms = turn.get("durationMs")
            duration = f" duration={ms}ms" if ms is not None else ""
            print(f"  - #{index} {turn.get('id')} status={turn.get('status')}{duration}")
    return 0


def cmd_interrupt(args: argparse.Namespace) -> int:
    with AppServerClient(args.sock) as client:
        client.initialize()
        client.request(
            "turn/interrupt",
            {"threadId": args.thread_id, "turnId": args.turn_id},
            timeout=15,
        )
    print(f"Interrupt requested for thread={args.thread_id} turn={args.turn_id}")
    return 0


def cmd_resume_tui(args: argparse.Namespace) -> int:
    executable = config.codex_bin()
    command = [executable, "resume"]
    if not args.no_approve_for_me:
        command.append("--approve-for-me")
    if args.cwd:
        command.extend(["-C", os.path.abspath(args.cwd)])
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


def _start_thread(client: AppServerClient, options: Json, args: argparse.Namespace) -> str:
    response = client.request("thread/start", options)
    thread_id = ((response or {}).get("thread") or {}).get("id")
    if not thread_id:
        raise RuntimeError("thread/start returned no thread ID")
    if args.name:
        try:
            client.request("thread/name/set", {"threadId": thread_id, "name": args.name}, timeout=10)
        except (OSError, RuntimeError) as exc:
            _log(f"warning: could not set thread name: {exc}")
    if args.save_id:
        path = Path(args.save_id).expanduser()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(thread_id + "\n", encoding="utf-8")
    return thread_id


def cmd_turn(args: argparse.Namespace) -> int:
    if args.no_wait and args.via == "rpc" and not args.sock:
        raise ValueError(
            "--no-wait would terminate the local --stdio turn. "
            "Use queue, send --via queue, or keep the controller running."
        )
    prompt = read_prompt(args.prompt, args.prompt_file)
    if args.json:
        args.stream = False
    if args.via == "queue":
        return emit_result(run_queue_mode(args, prompt), args)

    cwd = os.path.abspath(args.cwd) if args.cwd else None
    sandbox, policy, reviewer = resolve_policy(args)
    options = thread_options(cwd, args.model, sandbox, policy, reviewer)
    with AppServerClient(args.sock, on_server_request=fail_safe_server_request) as client:
        client.initialize()
        if args.command == "start":
            thread_id = _start_thread(client, options, args)
        else:
            thread_id = args.thread_id
            client.request("thread/resume", {"threadId": thread_id, **options})
        result = run_rpc_turn(
            client,
            thread_id,
            prompt,
            cwd=cwd,
            model=args.model,
            effort=args.effort,
            sandbox=sandbox,
            approval_policy=policy,
            approvals_reviewer=reviewer,
            timeout=args.timeout,
            idle_timeout=args.idle_timeout,
            heartbeat=args.heartbeat,
            wait=not args.no_wait,
            stream=args.stream,
            quiet=args.quiet,
        )
    return emit_result(result, args)


def _seconds(value: str) -> int:
    seconds = int(value)
    if seconds < 0:
        raise argparse.ArgumentTypeError("seconds must be non-negative")
    return seconds


def _add_prompt_flags(parser: argparse.ArgumentParser, *, start: bool = False) -> None:
    cwd_help = (
        "Working directory (default: current directory)"
        if start else "Override the thread's working directory"
    )
    parser.add_argument("-C", "--cwd", default=os.getcwd() if start else None, help=cwd_help)
    parser.add_argument("-f", "--prompt-file", help="Read UTF-8 text from a file or - for stdin")
    parser.add_argument(
        "--timeout", type=_seconds, default=config.DEFAULT_TIMEOUT,
        help="Total wait in seconds (default: %(default)s, 0 disables)",
    )
    parser.add_argument(
        "--idle-timeout", type=_seconds, default=config.DEFAULT_IDLE_TIMEOUT,
        help="Idle limit in seconds (default: %(default)s, 0 disables)",
    )
    parser.add_argument("--stream", action="store_true", help="Print assistant text as it arrives")
    parser.add_argument("--json", action="store_true", help="Print one JSON result (overrides --stream)")
    parser.add_argument("prompt", nargs="?", help="Prompt text or - for stdin")
    parser.set_defaults(func=cmd_turn)


def _add_rpc_flags(parser: argparse.ArgumentParser, *, start: bool) -> None:
    _add_prompt_flags(parser, start=start)
    parser.add_argument(
        "-m", "--model", default=config.DEFAULT_MODEL if start else None,
        help="Override the configured model",
    )
    parser.add_argument(
        "--effort", default=config.DEFAULT_EFFORT if start else None,
        help="Override reasoning effort",
    )
    parser.add_argument("-s", "--sandbox", choices=tuple(SANDBOX_TYPES), help="Sandbox mode")
    parser.add_argument(
        "-a", "--approval-policy", choices=("untrusted", "on-request", "never"),
        help="When Codex may request approval",
    )
    parser.add_argument(
        "--approvals-reviewer", choices=("user", "auto_review", "guardian_subagent"),
        help="Who reviews approval requests",
    )
    parser.add_argument(
        "--approve-for-me", action="store_true",
        help="Use workspace-write, on-request and auto_review unless overridden (start defaults)",
    )
    parser.add_argument(
        "--heartbeat", type=_seconds, default=config.DEFAULT_HEARTBEAT,
        help="Progress interval in seconds (default: %(default)s, 0 disables)",
    )
    parser.add_argument("--no-wait", action="store_true", help="Return immediately (queue or proxy only)")
    parser.add_argument("-q", "--quiet", action="store_true", help="Suppress progress on stderr")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="codex-ctl",
        description="Control local Codex threads over app-server JSON-RPC or codex queue.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--sock", help="Connect RPC through app-server proxy at this Unix socket")
    commands = parser.add_subparsers(dest="command", required=True)

    status = commands.add_parser("status", help="Show daemon status and recent threads")
    status.add_argument("-n", "--limit", type=int, default=10, help="Number of threads (default: 10)")
    status.add_argument("--json", action="store_true", help="Print JSON")
    status.set_defaults(func=cmd_status)

    start = commands.add_parser("start", help="Create a thread and run its first turn")
    _add_rpc_flags(start, start=True)
    start.add_argument("--name", help="Set a thread name")
    start.add_argument("--save-id", help="Write the new thread ID to this file")
    start.set_defaults(via="rpc")

    send = commands.add_parser("send", help="Continue an existing thread")
    send.add_argument("thread_id", help="Thread ID")
    send.add_argument("--via", choices=("rpc", "queue"), default="rpc", help="Transport (default: rpc)")
    _add_rpc_flags(send, start=False)

    queue = commands.add_parser("queue", help="Submit a message to a local queue worker")
    queue.add_argument("thread_id", help="Thread ID or exact name (use an ID with --wait)")
    _add_prompt_flags(queue)
    wait = queue.add_mutually_exclusive_group()
    wait.add_argument("--wait", dest="no_wait", action="store_false", help="Follow the local rollout")
    wait.add_argument("--no-wait", action="store_true", help="Return after submission (default)")
    queue.set_defaults(via="queue", no_wait=True)

    read = commands.add_parser("read", help="Inspect a thread or its last assistant message")
    read.add_argument("thread_id")
    read.add_argument("--turns", action="store_true", help="Include turn history")
    read.add_argument("--last-assistant", action="store_true", help="Print only the last assistant text")
    read.add_argument("--json", action="store_true", help="Print the thread as JSON")
    read.set_defaults(func=cmd_read)

    interrupt = commands.add_parser("interrupt", help="Request interruption of a running turn")
    interrupt.add_argument("thread_id")
    interrupt.add_argument("turn_id")
    interrupt.set_defaults(func=cmd_interrupt)

    tui = commands.add_parser("resume-tui", help="Hand a thread to the interactive Codex TUI")
    tui.add_argument("thread_id")
    tui.add_argument("-C", "--cwd", help="Override the working directory")
    tui.add_argument("--no-approve-for-me", action="store_true", help="Omit --approve-for-me")
    tui.set_defaults(func=cmd_resume_tui)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args, extra = parser.parse_known_args(argv)
    # argparse can consume the optional prompt as absent before parsing flags
    # between the thread ID and prompt, e.g. send ID --stream "follow up".
    if extra:
        if (
            args.command in ("send", "queue") and args.prompt is None and len(extra) == 1
            and (extra[0] == "-" or not extra[0].startswith("-"))
        ):
            args.prompt = extra[0]
        else:
            parser.error("unrecognized arguments: " + " ".join(extra))
    try:
        return args.func(args)
    except (RuntimeError, OSError, ValueError) as exc:
        _log(f"error: {exc}")
        return 1
    except KeyboardInterrupt:
        _log("interrupted")
        return 130
