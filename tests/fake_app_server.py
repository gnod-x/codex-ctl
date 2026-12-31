#!/usr/bin/env python3
"""Offline Codex test double. Speak actual newline-delimited JSON over pipes."""

import json
import os
from pathlib import Path
import select
import sys
import time

SCENARIO = os.environ.get("FAKE_SCENARIO", "success")
LOG = os.environ.get("FAKE_LOG")
THREAD = "thread-test"
TURN = "turn-test"
REQUEST_METHODS = {}


def record(data):
    if not LOG:
        return
    with Path(LOG).open("a", encoding="utf-8") as output:
        print(json.dumps(data), file=output)


def write(**fields):
    if os.environ.get("FAKE_CAPTURE_RESPONSES"):
        if "result" in fields:
            record({
                "requestMethod": REQUEST_METHODS.get(fields.get("id")),
                "response": fields,
            })
        elif "method" in fields and "id" not in fields:
            record({"notification": fields})
    print(json.dumps({"jsonrpc": "2.0", **fields}, ensure_ascii=False), flush=True)


def read():
    line = sys.stdin.readline()
    if not line:
        return None
    message = json.loads(line)
    record(message)
    if "method" in message and "id" in message:
        REQUEST_METHODS[message["id"]] = message["method"]
    return message


def notify(method, **params):
    write(method=method, params={"threadId": THREAD, "turnId": TURN, **params})


def item(item_type, item_id, *, started=False, **values):
    method = "item/started" if started else "item/completed"
    item_data = {"type": item_type, "id": item_id, **values}
    if item_type == "commandExecution":
        item_data.setdefault("status", "inProgress" if started else "completed")
        item_data.setdefault("command", "echo ready")
        item_data.setdefault("commandActions", [])
        item_data.setdefault("cwd", "/workspace")
    elif item_type == "fileChange":
        item_data.setdefault("status", "inProgress" if started else "completed")
        item_data.setdefault("changes", [])
    elif item_type == "mcpToolCall":
        item_data.setdefault("arguments", {})
        item_data.setdefault("server", "docs")
        item_data.setdefault("tool", "lookup")
        item_data.setdefault("status", "inProgress" if started else "completed")
    elif item_type == "collabAgentToolCall":
        item_data.setdefault("agentsStates", {})
        item_data.setdefault("receiverThreadIds", [])
        item_data.setdefault("senderThreadId", THREAD)
        item_data.setdefault("tool", "spawnAgent")
        item_data.setdefault("status", "inProgress" if started else "completed")
    elif item_type == "subAgentActivity":
        item_data.setdefault("agentThreadId", "thread-child")
        item_data.setdefault("agentPath", item_data["agentThreadId"])
        item_data.setdefault("kind", "started")
    timestamp = {"startedAtMs": 0} if started else {"completedAtMs": 1}
    notify(method, item=item_data, **timestamp)


def complete(status="completed", error=None):
    write(method="turn/completed", params={
        "threadId": THREAD,
        "turn": {"id": TURN, "status": status, "error": error, "items": []},
    })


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
    write(method="turn/completed", params={
        "threadId": "unrelated", "turn": {"id": TURN, "status": "failed", "items": []},
    })
    write(method="turn/completed", params={
        "threadId": THREAD, "turn": {"id": "old", "status": "failed", "items": []},
    })
    if SCENARIO == "stream_grace":
        for text in ("A ", "streaming ", "reply."):
            time.sleep(0.1)
            notify("item/agentMessage/delta", itemId="stream", delta=text)
        item("agentMessage", "stream", phase="final_answer", text="A streaming reply.")
        complete()
        return
    if SCENARIO == "stream_stall":
        time.sleep(0.08)
        notify("item/agentMessage/delta", itemId="stream", delta="Started reply.")
        record({"waiting": True})
        return
    if SCENARIO == "stream_new_command":
        time.sleep(0.08)
        notify("item/agentMessage/delta", itemId="stream", delta="Reply.")
        time.sleep(0.15)
        item("commandExecution", "late-command", started=True, command="echo later")
        record({"waiting": True})
        return
    if SCENARIO == "stream_brief_command":
        time.sleep(0.08)
        notify("item/agentMessage/delta", itemId="stream", delta="Reply.")
        time.sleep(0.15)
        item("commandExecution", "brief-command", started=True, command="echo brief")
        item("commandExecution", "brief-command", exitCode=0)
        record({"waiting": True})
        return
    if SCENARIO == "stream_brief_command":
        time.sleep(0.08)
        notify("item/agentMessage/delta", itemId="stream", delta="Reply.")
        time.sleep(0.15)
        item("commandExecution", "brief-command", started=True, command="echo brief")
        item("commandExecution", "brief-command", exitCode=0)
        record({"waiting": True})
        return
    if SCENARIO == "stream_grace_expire":
        while not select.select([sys.stdin], [], [], 0.06)[0]:
            notify("item/agentMessage/delta", itemId="stream", delta="More.")
        return
    item("commandExecution", "cmd", started=True, command="  echo \n   ready  ")
    if SCENARIO in ("idle", "busy", "noise", "race"):
        record({"waiting": True})
        if SCENARIO in ("busy", "noise"):
            while not select.select([sys.stdin], [], [], 0.04)[0]:
                target = THREAD if SCENARIO == "busy" else "another-thread"
                notify("item/commandExecution/outputDelta", threadId=target, delta="tick")
        return

    item("commandExecution", "cmd", durationMs=1200, exitCode=0)
    item("fileChange", "files", status="completed", changes=[{
        "diff": "+ example", "kind": {"type": "add"}, "path": "example.txt",
    }])
    if SCENARIO == "rich":
        item("commandExecution", "failed", status="failed", durationMs=0, command="exit 1")
        item("fileChange", "declined", status="declined", changes=[{
            "diff": "", "kind": {"type": "add"}, "path": "ignored.txt",
        }])
        item("mcpToolCall", "lookup", started=True, server="docs", tool="lookup")
        item("collabAgentToolCall", "agent", started=True, tool="spawnAgent")
        item("subAgentActivity", "activity", agentThreadId="thread-child", kind="started")
        item("webSearch", "search", query="sample query")
        notify("turn/plan/updated", plan=[{"step": "inspect", "status": "inProgress"}])
        item("mcpToolCall", "lookup", server="docs", tool="lookup", status="completed")
        item("collabAgentToolCall", "agent", tool="spawnAgent", status="completed")
        notify("autoApprovalReview/strictReviewRequired", startedAtMs=0)
        notify("guardianWarning", message="Check the action")
        notify("warning", message="Test warning")
        write(method="configWarning", params={"summary": "Test config warning"})
        notify("thread/compacted")
        notify("thread/compacted")
        item("agentMessage", "progress", text="Making progress.")
    item("contextCompaction", "compact", started=True)
    item("contextCompaction", "compact")
    notify("thread/compacted")
    notify(
        "model/rerouted", fromModel="model-a", toModel="model-b",
        reason="highRiskCyberActivity",
    )
    notify(
        "item/autoApprovalReview/completed",
        completedAtMs=2, startedAtMs=1, reviewId="review-test", targetItemId="cmd",
        decisionSource="agent",
        review={"status": "denied", "rationale": "Needs\n manual review", "riskLevel": "high"},
        action={"type": "command", "command": "echo test", "cwd": "/workspace", "source": "shell"},
    )
    notify("error", error={"message": "retrying"}, willRetry=True)
    notify("item/agentMessage/delta", itemId="first", delta="One ")
    notify("item/agentMessage/delta", itemId="first", delta="step.")
    if SCENARIO != "delta_only":
        item("agentMessage", "first", phase="commentary", text="One step.")
    if SCENARIO != "final_without_delta":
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
            "last": {
                "inputTokens": 100, "cachedInputTokens": 75, "outputTokens": 4,
                "reasoningOutputTokens": 1, "totalTokens": 104,
            },
            "total": {
                "inputTokens": 300, "cachedInputTokens": 225, "outputTokens": 45,
                "reasoningOutputTokens": 10, "totalTokens": 355,
            },
            "modelContextWindow": 4096,
        },
    )
    complete()


def thread_data(include_turns=False):
    thread = {
        "id": THREAD,
        "name": "Sample thread",
        "sessionId": "session-test",
        "projectId": None,
        "preview": "Sample thread",
        "cliVersion": "0.177.4",
        "createdAt": 1700000000,
        "ephemeral": False,
        "modelProvider": "test-provider",
        "cwd": "/workspace",
        "model": "model-a",
        "reasoningEffort": "high",
        "source": "cli",
        "updatedAt": 1700000000,
        "status": {"type": "idle"},
        "turns": [],
    }
    if SCENARIO == "response_usage":
        thread["tokenUsage"] = {
            "last_token_usage": {"input_tokens": 900},
            "model_context_window": 1000,
        }
    if include_turns:
        thread["turns"] = [
            {
                "id": TURN,
                "status": "completed",
                "durationMs": 25,
                "items": [
                    {"type": "agentMessage", "id": "first", "text": "Earlier reply"},
                    {"type": "agentMessage", "id": "second", "text": "Last reply"},
                    {"type": "agentMessage", "id": "empty", "text": " "},
                ],
            },
        ]
        if SCENARIO == "read_failed":
            thread["turns"].append({
                "id": "turn-failed", "status": "failed", "items": [],
                "error": {"message": "test\n failure"},
            })
            thread["turns"].append({"id": "turn-stopped", "status": "interrupted", "items": []})
    return thread


def thread_response(params):
    sandbox_type = {
        "workspace-write": "workspaceWrite", "read-only": "readOnly",
        "danger-full-access": "dangerFullAccess",
    }[params.get("sandbox", "workspace-write")]
    sandbox = {"type": sandbox_type}
    if SCENARIO == "inherited":
        sandbox = {
            "type": "workspaceWrite", "writableRoots": ["/workspace"], "networkAccess": True,
            "excludeSlashTmp": True, "excludeTmpdirEnvVar": True,
        }
    elif SCENARIO == "read_only":
        sandbox = {"type": "readOnly"}
    thread = thread_data()
    thread.update(
        ephemeral=params.get("ephemeral", False), cwd=params.get("cwd", "/workspace"),
        model=params.get("model", "model-a"),
    )
    if SCENARIO.startswith("stale_"):
        thread["turns"].append({"id": "old", "status": "completed", "items": []})
    return {
        "thread": thread, "sandbox": sandbox, "model": thread["model"],
        "cwd": thread["cwd"], "modelProvider": thread["modelProvider"],
        "approvalPolicy": params.get("approvalPolicy", "on-request"),
        "approvalsReviewer": params.get("approvalsReviewer", "auto_review"),
    }


def model_page(params):
    def model(name, hidden=False):
        return {
            "id": name, "model": name, "displayName": name,
            "hidden": hidden, "isDefault": name == "model-a",
            "description": f"Description of {name}", "defaultReasoningEffort": "medium",
            "supportedReasoningEfforts": [
                {"reasoningEffort": e, "description": f"Use {e} effort"} for e in ("low", "medium")
            ],
        }

    if "cursor" not in params:
        cursor = "" if SCENARIO.startswith("empty_cursor") else "page-two"
        return {"data": [model("model-a"), model("model-hidden", True)], "nextCursor": cursor}
    if params["cursor"] == "":
        return {"data": [], "nextCursor": "" if SCENARIO == "empty_cursor_loop" else "page-two"}
    assert params["cursor"] == "page-two"
    cursor = "page-two" if SCENARIO == "cursor_loop" else None
    return {"data": [model("model-b")], "nextCursor": cursor}


def review_events():
    if SCENARIO in ("idle", "race"):
        record({"waiting": True})
        return
    item("enteredReviewMode", "entry", review="Review in progress")
    if SCENARIO == "review_delta":
        notify("item/agentMessage/delta", itemId="step", delta="Checking.")
    item("exitedReviewMode", "exit", review="Review complete.")
    complete()


def compact(request_id):
    notify("thread/compacted", threadId="unrelated")
    if SCENARIO == "stale_success":
        notify("thread/compacted", turnId="old")
        notify("item/completed", turnId="old", item={"type": "contextCompaction", "id": "prior"})
    elif SCENARIO == "stale_failure":
        notify("error", turnId="old", error={"message": "old failure"}, willRetry=False)
        write(method="turn/completed", params={
            "threadId": THREAD, "turn": {"id": "old", "status": "failed", "items": []},
        })
    if SCENARIO in ("early", "early_rejected", "early_unacked"):
        item("contextCompaction", "compact")
        if SCENARIO == "early_unacked":
            return
        if SCENARIO == "early_rejected":
            time.sleep(0.2)
            write(id=request_id, error={"code": -32000, "message": "compaction rejected"})
            return
    write(id=request_id, result={})
    if SCENARIO == "idle":
        record({"waiting": True})
    elif SCENARIO == "eof":
        sys.exit(9)
    elif SCENARIO == "failed":
        notify("error", error={"message": "compaction failed"}, willRetry=False)
    elif SCENARIO == "stale_failure":
        record({"waiting": True})
    elif SCENARIO != "early":
        notify("error", error={"message": "retrying"}, willRetry=True)
        notify("thread/compacted")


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
        if SCENARIO == "stall_initialize" and method == "initialize":
            record({"waiting": True})
            continue
        if ((SCENARIO == "init_error" and method == "initialize")
                or (SCENARIO == "rpc_error" and method != "initialize")
                or (SCENARIO == "reject_start" and method in ("turn/start", "review/start"))):
            write(id=request_id, error={"code": -32000, "message": f"rejected {method}"})
            continue
        if method == "initialize":
            if SCENARIO == "init_warning":
                write(method="configWarning", params={"summary": "Setup warning"})
            write(id=request_id, result={
                "userAgent": "offline-test", "codexHome": "/workspace/codex",
                "platformFamily": "unix", "platformOs": "linux",
            })
        elif method == "model/list":
            write(id=request_id, result=model_page(params))
        elif method == "thread/list":
            write(id=request_id, result={"data": [thread_data()][:params["limit"]]})
        elif method == "thread/read":
            write(id=request_id, result={"thread": thread_data(params["includeTurns"])})
        elif method in ("thread/start", "thread/resume", "thread/fork"):
            if method == "thread/fork":
                THREAD = "thread-fork"
            write(id=request_id, result=thread_response(params))
        elif method == "thread/revert":
            write(id=request_id, result={"thread": thread_data()})
        elif method == "thread/compact/start":
            compact(request_id)
        elif method == "thread/name/set":
            write(id=request_id, result={})
        elif method in ("turn/start", "review/start"):
            events = review_events if method == "review/start" else turn_events
            if SCENARIO == "stall_start":
                record({"waiting": True})
                continue
            if SCENARIO == "early":
                events()
            result = {"turn": {"id": TURN, "status": "inProgress", "items": []}}
            if method == "review/start":
                result["reviewThreadId"] = THREAD
            write(id=request_id, result=result)
            if SCENARIO != "early":
                events()
        elif method == "turn/steer":
            write(id=request_id, result={"turnId": params["expectedTurnId"]})
        elif method == "turn/interrupt":
            if SCENARIO == "race":
                item("agentMessage", "last", phase="final_answer", text="Finished in time.")
                complete()
            write(id=request_id, result={})
            if SCENARIO != "race":
                complete("interrupted")
        elif method == "test/late":
            write(id=request_id, result={})
            sys.stdin.read()
            write(id="late", method="test/request", params={})
            notify("test/notice", text="after close")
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
                for count in range(28):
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
    if SCENARIO == "queue_idle":
        record({"waiting": True})
    if SCENARIO not in ("no_rollout", "delayed") and os.environ.get("CODEX_CTL_SESSIONS_ROOT"):
        path = Path(os.environ["CODEX_CTL_SESSIONS_ROOT"]) / f"rollout-{thread}.jsonl"
        if SCENARIO == "queue_replace":
            path.rename(path.with_suffix(".old"))
        elif SCENARIO == "queue_truncate":
            path.write_bytes(b"")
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
            elif SCENARIO == "queue_final":
                event("token_count", info={"last_token_usage": {"input_tokens": 10}})
                event("task_complete", turn_id=TURN, last_agent_message="Final reply")
            elif SCENARIO != "queue_idle":
                event("task_complete")
        if SCENARIO == "queue_switch":
            (path.parent / f"prior-{thread}.jsonl").touch()
    print("accepted")
    return 0


def main():
    args = sys.argv[1:]
    record({"argv": args})
    if args == ["app-server", "daemon", "version"]:
        daemon = {"status": "running", "cliVersion": "0.177.4", "appServerVersion": "0.177.4"}
        if SCENARIO == "socket_mismatch":
            daemon["socketPath"] = "/workspace/builtin.sock"
        print(json.dumps(daemon))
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
