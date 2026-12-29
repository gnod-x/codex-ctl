#!/usr/bin/env python3
"""Offline Codex test double. Speak actual newline-delimited JSON over pipes."""

import json
import os
from pathlib import Path
import select
import sys

SCENARIO = os.environ.get("FAKE_SCENARIO", "success")
LOG = os.environ.get("FAKE_LOG")
THREAD = "thread-test"
TURN = "turn-test"


def record(data):
    if not LOG:
        return
    with Path(LOG).open("a", encoding="utf-8") as output:
        print(json.dumps(data), file=output)


def write(**fields):
    print(json.dumps({"jsonrpc": "2.0", **fields}, ensure_ascii=False), flush=True)


def read():
    line = sys.stdin.readline()
    if not line:
        return None
    message = json.loads(line)
    record(message)
    return message


def notify(method, **params):
    write(method=method, params={"threadId": THREAD, "turnId": TURN, **params})


def item(kind, item_id, *, started=False, **values):
    method = "item/started" if started else "item/completed"
    notify(method, item={"type": kind, "id": item_id, **values})


def complete(status="completed", error=None):
    notify("turn/completed", turn={"id": TURN, "status": status, "error": error})


def verify_approvals():
    responses = {
        "item/commandExecution/requestApproval": {"decision": "decline"},
        "item/fileChange/requestApproval": {"decision": "decline"},
        "applyPatchApproval": "denied",
        "execCommandApproval": "denied",
        "item/permissions/requestApproval": {"permissions": {}},
        "mcpServer/elicitation/request": {"action": "decline"},
        "item/tool/requestUserInput": "unsupported",
    }
    for index, (method, expected) in enumerate(responses.items()):
        request_id = f"server-{index}"
        write(id=request_id, method=method, params={"threadId": THREAD, "turnId": TURN})
        response = read()
        assert response["id"] == request_id and response["jsonrpc"] == "2.0"
        if expected == "unsupported":
            assert response["error"]["code"] == -32601 and "result" not in response
        else:
            if expected == "denied":
                reason = response["result"]["decision"]["denied"]["rejection"]
                assert isinstance(reason, str) and reason
                expected = {"decision": {"denied": {"rejection": reason}}}
            assert response["result"] == expected and "error" not in response


def turn_events():
    if SCENARIO == "approvals":
        verify_approvals()
    notify("turn/completed", threadId="unrelated", turn={"id": TURN, "status": "failed"})
    notify("turn/completed", turnId="old", turn={"id": "old", "status": "failed"})
    item("commandExecution", "cmd", started=True, command="  echo \n   ready  ")
    if SCENARIO in ("idle", "busy", "noise"):
        record({"waiting": True})
        if SCENARIO != "idle":
            while not select.select([sys.stdin], [], [], 0.04)[0]:
                target = THREAD if SCENARIO == "busy" else "another-thread"
                notify("item/commandExecution/outputDelta", threadId=target, delta="tick")
        return

    item("commandExecution", "cmd", durationMs=1200, exitCode=0)
    item("fileChange", "files", changes=[{"path": "example.txt"}])
    item("contextCompaction", "compact", started=True)
    item("contextCompaction", "compact")
    notify("thread/compacted")
    notify("model/rerouted", fromModel="model-a", toModel="model-b", reason="capacity")
    notify(
        "item/autoApprovalReview/completed",
        review={"status": "denied", "rationale": "Needs\n manual review"},
    )
    notify("error", error={"message": "retrying"}, willRetry=True)
    notify("item/agentMessage/delta", itemId="first", delta="One ")
    notify("item/agentMessage/delta", itemId="first", delta="step.")
    if SCENARIO != "delta_only":
        item("agentMessage", "first", phase="commentary", text="One step.")
    notify("item/agentMessage/delta", itemId="second", delta="All done.")
    if SCENARIO == "eof":
        print("simulated server crash", file=sys.stderr, flush=True)
        sys.exit(9)
    if SCENARIO == "failed":
        notify("error", error={"message": "turn failed"}, willRetry=False)
        complete("failed")
        return
    if SCENARIO != "delta_only":
        item("agentMessage", "second", phase="final_answer", text="All done.")
    notify(
        "thread/tokenUsage/updated",
        tokenUsage={
            "last": {"inputTokens": 100, "cachedInputTokens": 75, "outputTokens": 4},
            "total": {"inputTokens": 300, "outputTokens": 45},
            "modelContextWindow": 4096,
        },
    )
    complete()


def thread_data(include_turns=False):
    thread = {
        "id": THREAD,
        "name": "Sample thread",
        "cwd": "/workspace",
        "model": "model-a",
        "source": "cli",
        "updatedAt": 1700000000,
        "status": {"type": "idle"},
    }
    if include_turns:
        thread["turns"] = [
            {
                "id": TURN,
                "status": "completed",
                "durationMs": 25,
                "items": [
                    {"type": "agentMessage", "text": "Earlier reply"},
                    {"type": "agentMessage", "text": "Last reply"},
                    {"type": "agentMessage", "text": " "},
                ],
            },
        ]
    return thread


def serve():
    global THREAD
    initialized = False
    pending = []
    while message := read():
        method = message["method"]
        params = message.get("params", {})
        if method == "initialized":
            initialized = True
            continue
        request_id = message["id"]
        assert method == "initialize" or initialized
        if "threadId" in params:
            THREAD = params["threadId"]
        if method == "initialize":
            write(id=request_id, result={"userAgent": "offline-test"})
        elif method == "thread/list":
            write(id=request_id, result={"data": [thread_data()][:params["limit"]]})
        elif method == "thread/read":
            write(id=request_id, result={"thread": thread_data(params["includeTurns"])})
        elif method in ("thread/start", "thread/resume"):
            write(id=request_id, result={"thread": thread_data()})
        elif method == "thread/name/set":
            write(id=request_id, result={})
        elif method == "turn/start":
            if SCENARIO == "stall_start":
                record({"waiting": True})
                continue
            if SCENARIO == "early":
                turn_events()
            write(id=request_id, result={"turn": {"id": TURN, "status": "inProgress"}})
            if SCENARIO != "early":
                turn_events()
        elif method == "turn/interrupt":
            write(id=request_id, result={})
            complete("interrupted")
        elif method == "test/notify":
            print("ignored diagnostic", flush=True)
            notify("test/notice", text="hello")
            write(id=request_id, result={})
        elif method == "test/never":
            continue
        elif method == "test/malformed_error":
            write(id=request_id, error="invalid reply")
        elif method == "test/request":
            write(id=0, method="test/server", params={})
            write(id=request_id, result=read())
        elif method in ("test/reverse", "test/crash"):
            pending.append((request_id, params))
            if len(pending) < 2:
                continue
            if method == "test/crash":
                for count in range(8):
                    print(f"crash {count}", file=sys.stderr)
                return 8
            for identifier, payload in reversed(pending):
                write(id=identifier, result=payload)
            pending.clear()
        else:
            write(id=request_id, error={"code": -32601, "message": "unknown", "data": {"method": method}})
    return 0


def queue(args):
    if SCENARIO == "queue_error":
        print("queue refused", file=sys.stderr)
        return 7
    thread = args[args.index("--thread") + 1]
    assert "--resume" in args and "--message" in args
    if SCENARIO != "no_rollout" and os.environ.get("CODEX_CTL_SESSIONS_ROOT"):
        path = Path(os.environ["CODEX_CTL_SESSIONS_ROOT"]) / f"rollout-{thread}.jsonl"
        with path.open("a", encoding="utf-8") as output:
            def event(kind, **fields):
                row = {"type": "event_msg", "payload": {"type": kind, **fields}}
                print(json.dumps(row), file=output)

            event("error", message="temporary", will_retry=True)
            payload = {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "Queued "}, {"type": "text", "text": "reply"}],
            }
            print(json.dumps({"type": "response_item", "payload": payload}), file=output)
            if SCENARIO == "queue_abort":
                event("turn_aborted", message="aborted by worker")
            elif SCENARIO == "queue_failed":
                event("error", message="worker failed", will_retry=False)
            elif SCENARIO != "queue_idle":
                event("task_complete")
    print("accepted")
    return 0


def main():
    args = sys.argv[1:]
    record({"argv": args})
    if args == ["app-server", "daemon", "version"]:
        print(json.dumps({"status": "running", "cliVersion": "0.177", "appServerVersion": "0.177"}))
        return 0
    if args[:1] == ["queue"]:
        return queue(args)
    if args[:1] == ["resume"]:
        print("TUI")
        return 0
    assert args == ["app-server", "--stdio"] or args[:3] == ["app-server", "proxy", "--sock"]
    return serve()


if __name__ == "__main__":
    raise SystemExit(main())
