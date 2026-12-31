"""Check actual wire messages offline, optionally against a stable schema export."""

import json
import os
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests import OfflineCase
from codex_ctl import __version__, cli
from codex_ctl.runner import SANDBOX_TYPES, sandbox_policy
from codex_ctl.tracker import fail_safe_server_request

SCHEMA_DIR = os.environ.get("CODEX_CTL_SCHEMA_DIR")
THREAD_FIELDS = {"cwd", "model", "sandbox", "approvalPolicy", "approvalsReviewer", "developerInstructions"}
REQUEST_FIELDS = {
    "initialize": {"clientInfo"},
    "thread/list": {"limit", "sortKey", "sortDirection", "cwd", "searchTerm", "archived"},
    "thread/read": {"threadId", "includeTurns"},
    "thread/start": THREAD_FIELDS | {"ephemeral"},
    "thread/name/set": {"threadId", "name"},
    "thread/resume": THREAD_FIELDS | {"threadId"},
    "thread/fork": THREAD_FIELDS | {"threadId", "lastTurnId", "ephemeral"},
    "thread/compact/start": {"threadId"},
    "thread/revert": {"threadId", "beforeTurnId"},
    "turn/start": {
        "threadId", "input", "model", "cwd", "approvalPolicy", "approvalsReviewer",
        "sandboxPolicy", "effort", "outputSchema", "summary",
    },
    "turn/steer": {"threadId", "expectedTurnId", "input"},
    "turn/interrupt": {"threadId", "turnId"},
    "review/start": {"threadId", "target"},
    "model/list": {"includeHidden", "cursor"},
}
REVIEW_TARGETS = {
    "uncommittedChanges": {"type"}, "baseBranch": {"type", "branch"},
    "commit": {"type", "sha", "title"}, "custom": {"type", "instructions"},
}
DENIAL = {"decision": {"denied": {"rejection": "codex-ctl declined interactive approval in non-TTY mode"}}}
REPLIES = {
    "item/commandExecution/requestApproval": {"decision": "decline"},
    "item/fileChange/requestApproval": {"decision": "decline"},
    "applyPatchApproval": DENIAL,
    "execCommandApproval": DENIAL,
    "item/permissions/requestApproval": {"permissions": {}},
    "mcpServer/elicitation/request": {"action": "decline"},
}
NOTIFICATIONS = {
    "error": "threadId turnId error willRetry",
    "turn/completed": "threadId turn",
    "turn/plan/updated": "threadId turnId plan",
    "thread/compacted": "threadId turnId",
    "thread/tokenUsage/updated": "threadId turnId tokenUsage",
    "item/started": "threadId turnId item",
    "item/completed": "threadId turnId item",
    "item/agentMessage/delta": "threadId turnId itemId delta",
    "item/fileChange/outputDelta": "threadId turnId itemId delta",
    "item/commandExecution/outputDelta": "threadId turnId itemId delta",
    "item/autoApprovalReview/completed": "threadId turnId review action",
    "autoApprovalReview/strictReviewRequired": "threadId turnId startedAtMs",
    "model/rerouted": "threadId turnId fromModel toModel reason",
    "warning": "threadId message",
    "guardianWarning": "threadId message",
    "configWarning": "summary details",
}
ITEM_FIELDS = {
    "agentMessage": "phase text",
    "commandExecution": "status exitCode command durationMs",
    "fileChange": "status changes",
    "contextCompaction": "",
    "mcpToolCall": "server tool status",
    "collabAgentToolCall": "tool status",
    "subAgentActivity": "agentPath agentThreadId kind",
    "webSearch": "query",
    "exitedReviewMode": "review",
}


def load_schema(name):
    return json.loads((Path(SCHEMA_DIR) / f"{name}.json").read_text(encoding="utf-8"))


def methods(document):
    return {
        entry["properties"]["method"]["enum"][0]: entry["properties"]
        for entry in document["oneOf"]
    }


def params_name(entry):
    return entry["params"]["$ref"].split("/")[-1]


def enum_values(schema):
    values = set(schema.get("enum", []))
    for variant in schema.get("oneOf", []):
        values.update(enum_values(variant))
    return values


class SchemaContractTests(OfflineCase):
    def exchange(self):
        """Exercise every outbound method, including optional and nested fields."""
        (self.work / "schema.json").write_text('{"type":"object"}')
        (self.work / "image.png").touch()
        thread = (
            "-C", "/workspace", "-m", "model-a", "-s", "workspace-write", "-a", "on-request",
            "--approvals-reviewer", "auto_review", "--developer-instructions", "Inspect",
        )
        images = ("-i", "image.png", "--image", "https://example.org/image")
        for argv in (
            ("status", "-C", "/workspace", "--search", "sample", "--archived"),
            ("read", "t", "--turns"),
            ("models", "--all"),
            ("start", *thread, "--timeout-grace", "2", "--ephemeral", "--name", "sample", *images, "--network-access",
             "--add-dir", "/workspace/extra", "--output-schema", "schema.json", "--effort", "high",
             "--summary", "auto", "work"),
            ("send", "t", *thread, "--timeout-grace", "2", "--compact-at", "0.8", "work"),
            ("fork", "t", "--last-turn", "u", *thread, "--ephemeral"),
            ("compact", "t"),
            ("revert", "t", "--before-turn", "u"),
            ("interrupt", "t", "u"),
            ("steer", "t", "u", *images, "adjust"),
            ("review",),
            ("review", "t", "--base", "main", "--timeout-grace", "2", "--compact-at", "0.8"),
            ("review", "t", "--commit", "abc", "--title", "Sample"),
            ("review", "t", "--custom", "Inspect"),
        ):
            self.cli(*argv, "--json", "-q", FAKE_CAPTURE_RESPONSES="1")
        return self.records()

    def test_builtin_methods_and_wire_shapes(self):
        captured = self.exchange()
        requests = [row for row in captured if "method" in row]
        seen = {}
        targets = set()
        for row in requests:
            method = row["method"]
            self.assertEqual(row["jsonrpc"], "2.0")
            if method == "initialized":
                self.assertEqual(set(row), {"method", "jsonrpc"})
                continue
            self.assertIsInstance(row["id"], int)
            params = row["params"]
            seen.setdefault(method, set()).update(params)
            self.assertLessEqual(params.keys(), REQUEST_FIELDS[method])
            if "threadId" in REQUEST_FIELDS[method]:
                self.assertTrue(params["threadId"])
            if method == "initialize":
                self.assertEqual(params["clientInfo"], {
                    "name": "codex-ctl", "title": "codex-ctl", "version": __version__,
                })
            if method in ("turn/start", "turn/steer"):
                inputs = params["input"]
                self.assertEqual(inputs[0]["type"], "text")
                for item in inputs:
                    field = {"text": "text", "image": "url", "localImage": "path"}[item["type"]]
                    self.assertEqual(set(item), {"type", field})
                    self.assertIsInstance(item[field], str)
                if "sandboxPolicy" in params:
                    self.assertIn(params["sandboxPolicy"]["type"], SANDBOX_TYPES.values())
                if "outputSchema" in params:
                    self.assertIsInstance(params["outputSchema"], dict)
            if method == "review/start":
                target = params["target"]
                targets.add(target["type"])
                self.assertEqual(target.keys(), REVIEW_TARGETS[target["type"]])
            for key, choices in (("sandbox", SANDBOX_TYPES), ("approvalPolicy", cli.APPROVAL_POLICIES),
                                 ("approvalsReviewer", cli.APPROVALS_REVIEWERS), ("summary", cli.SUMMARIES)):
                if key in params:
                    self.assertIn(params[key], choices)
        self.assertEqual(seen, REQUEST_FIELDS)
        self.assertEqual(targets, REVIEW_TARGETS.keys())
        self.assertIn("initialized", [row["method"] for row in requests])

    def test_builtin_enums_and_non_interactive_replies(self):
        self.assertEqual(SANDBOX_TYPES, {
            "workspace-write": "workspaceWrite", "read-only": "readOnly",
            "danger-full-access": "dangerFullAccess",
        })
        self.assertEqual(set(cli.APPROVAL_POLICIES), {"untrusted", "on-request", "never"})
        self.assertEqual(set(cli.APPROVALS_REVIEWERS), {"user", "auto_review", "guardian_subagent"})
        self.assertEqual(set(cli.SUMMARIES), {"auto", "concise", "detailed", "none"})
        for method, expected in REPLIES.items():
            self.assertEqual(fail_safe_server_request(1, method, {}, quiet=True), expected)
        self.assertIsNone(fail_safe_server_request(1, "unknown", {}, quiet=True))

    def check_value(self, value, schema, definitions, path):
        """Check the draft-07 subset used by our messages, rejecting undeclared keys."""
        if schema is True:
            return
        if schema is False:
            self.fail(f"{path} is forbidden by its schema")
        if "$ref" in schema:
            schema = definitions[schema["$ref"].split("/")[-1]]
        for part in schema.get("allOf", []):
            self.check_value(value, part, definitions, path)
        branches = schema.get("oneOf")
        if branches is None:
            branches = schema.get("anyOf")
        if branches is not None:
            failures, matches = [], 0
            for branch in branches:
                # Image inputs declare 'type' outside the URL/file ID alternatives.
                if "properties" in schema:
                    branch = {
                        **branch,
                        "properties": {**schema["properties"], **branch.get("properties", {})},
                        "required": schema.get("required", []) + branch.get("required", []),
                    }
                try:
                    self.check_value(value, branch, definitions, path)
                except AssertionError as exc:
                    failures.append(str(exc))
                else:
                    matches += 1
            if "oneOf" in schema:
                self.assertEqual(matches, 1, f"{path}={value!r} must match exactly one schema branch: {failures}")
            else:
                self.assertGreaterEqual(matches, 1, f"{path}={value!r} must match at least one schema branch")
            # Applicators already checked the wrapper's shared properties by
            # merging them into each alternative where they are declared.
            return
        if value is None:
            if "type" in schema:
                types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
                self.assertIn("null", types, path)
            if "enum" in schema:
                self.assertIn(None, schema["enum"], path)
            return
        if "enum" in schema:
            self.assertIn(value, schema["enum"], path)
        if "type" in schema:
            types = schema["type"]
            kind = {
                str: "string", int: "integer", float: "number", bool: "boolean",
                list: "array", dict: "object", type(None): "null",
            }
            self.assertIn(kind[type(value)], types if isinstance(types, list) else [types], path)
        if isinstance(value, str) and "minLength" in schema:
            self.assertGreaterEqual(len(value), schema["minLength"], path)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and "minimum" in schema:
            self.assertGreaterEqual(value, schema["minimum"], path)
        if isinstance(value, dict) and "properties" in schema:
            self.assertLessEqual(set(schema.get("required", [])), value.keys(), path)
            self.assertLessEqual(value.keys(), schema["properties"].keys(), path)
            for key, child in value.items():
                self.check_value(child, schema["properties"][key], definitions, f"{path}.{key}")
        if isinstance(value, list):
            for child in value:
                self.check_value(child, schema["items"], definitions, f"{path}[]")

    @unittest.skipUnless(SCHEMA_DIR, "Set CODEX_CTL_SCHEMA_DIR for official schema comparison")
    def test_official_requests_and_notifications(self):
        client = methods(load_schema("ClientRequest"))
        notifications = methods(load_schema("ClientNotification"))
        captured = self.exchange()
        for row in (row for row in captured if "method" in row):
            name = row["method"]
            if name == "initialized":
                self.assertIn(name, notifications)
                continue
            self.assertIn(name, client)
            version = "v1" if name == "initialize" else "v2"
            doc = load_schema(f"{version}/{params_name(client[name])}")
            self.check_value(row["params"], doc, doc.get("definitions", {}), name)

        response_schemas = {
            "initialize": "v1/InitializeResponse",
            "thread/list": "v2/ThreadListResponse",
            "thread/read": "v2/ThreadReadResponse",
            "thread/start": "v2/ThreadStartResponse",
            "thread/resume": "v2/ThreadResumeResponse",
            "thread/fork": "v2/ThreadForkResponse",
            "thread/name/set": "v2/ThreadSetNameResponse",
            "thread/compact/start": "v2/ThreadCompactStartResponse",
            "thread/revert": "v2/ThreadRevertResponse",
            "turn/start": "v2/TurnStartResponse",
            "turn/interrupt": "v2/TurnInterruptResponse",
            "turn/steer": "v2/TurnSteerResponse",
            "review/start": "v2/ReviewStartResponse",
            "model/list": "v2/ModelListResponse",
        }
        for row in (row for row in captured if "response" in row):
            method = row["requestMethod"]
            self.assertIn(method, response_schemas)
            doc = load_schema(response_schemas[method])
            self.check_value(row["response"]["result"], doc, doc.get("definitions", {}), method)

        server_notifications = methods(load_schema("ServerNotification"))
        for row in (row for row in captured if "notification" in row):
            notification = row["notification"]
            name = notification["method"]
            self.assertIn(name, server_notifications)
            doc = load_schema(f"v2/{params_name(server_notifications[name])}")
            self.check_value(notification["params"], doc, doc.get("definitions", {}), name)

        for name in ("ThreadStartParams", "ThreadResumeParams", "ThreadForkParams", "TurnStartParams"):
            definitions = load_schema(f"v2/{name}")["definitions"]
            self.assertLessEqual(set(cli.APPROVAL_POLICIES), enum_values(definitions["AskForApproval"]))
            self.assertLessEqual(set(cli.APPROVALS_REVIEWERS), enum_values(definitions["ApprovalsReviewer"]))
            if name != "TurnStartParams":
                self.assertLessEqual(SANDBOX_TYPES.keys(), enum_values(definitions["SandboxMode"]))
                continue
            self.assertLessEqual(set(cli.SUMMARIES), enum_values(definitions["ReasoningSummary"]))
            policies = [sandbox_policy(mode, [], True) for mode in SANDBOX_TYPES]
            policies.append(sandbox_policy(None, [], True, {"type": "externalSandbox"}))
            for policy in policies:
                self.check_value(policy, definitions["SandboxPolicy"], definitions, name)

        requests = methods(load_schema("ServerRequest"))
        for method in REPLIES:
            self.assertIn(method, requests)
            reply = fail_safe_server_request(1, method, {}, quiet=True)
            doc = load_schema(params_name(requests[method]).removesuffix("Params") + "Response")
            self.check_value(reply, doc, doc["definitions"], method)

        server = load_schema("ServerNotification")
        events = methods(server)
        definitions = server["definitions"]
        for method, fields in NOTIFICATIONS.items():
            self.assertIn(method, events)
            name = params_name(events[method])
            self.assertLessEqual(set(fields.split()), definitions[name]["properties"].keys(), method)
            self.assertLessEqual(set(fields.split()), load_schema(f"v2/{name}")["properties"].keys(), method)
        items = {
            item["properties"]["type"]["enum"][0]: item["properties"]
            for item in definitions["ThreadItem"]["oneOf"]
        }
        for kind, fields in ITEM_FIELDS.items():
            self.assertLessEqual({"id", "type", *fields.split()}, items[kind].keys(), kind)
        for key, values in (
            ("MessagePhase", {"final_answer"}), ("TurnStatus", {"completed", "failed", "interrupted"}),
            ("CommandExecutionStatus", {"failed", "declined"}), ("PatchApplyStatus", {"failed", "declined"}),
            ("GuardianApprovalReviewStatus", {"approved", "denied"}),
        ):
            self.assertLessEqual(values, enum_values(definitions[key]), key)


if __name__ == "__main__":
    unittest.main()
