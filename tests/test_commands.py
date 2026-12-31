"""Offline command, transport, and error contracts."""

import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests import CLI, ROOT, OfflineCase
from codex_ctl import cli, config


class CommandTests(OfflineCase):
    def last(self, method):
        return next(row["params"] for row in reversed(self.records()) if row.get("method") == method)

    def test_defaults_are_lazy_and_follow_the_current_environment(self):
        self.assertEqual(config.default_timeout_grace(), 120)
        self.assertIsNone(config.default_compact_at())
        with patch.dict(os.environ, CODEX_CTL_TIMEOUT="9", CODEX_CTL_MODEL="model-a"):
            self.assertEqual(config.DEFAULT_TIMEOUT, 9)
            self.assertEqual(config.default_model(), "model-a")
            os.environ["CODEX_CTL_TIMEOUT"] = "11"
            self.assertEqual(config.default_timeout(), 11)
            self.assertEqual(config.DEFAULT_TIMEOUT, 11)
            self.assertEqual(config.DEFAULT_SOCKET, str(self.socket))
            os.environ["CODEX_CTL_TIMEOUT_GRACE"] = "7"
            self.assertEqual(config.DEFAULT_TIMEOUT_GRACE, 7)
            os.environ["CODEX_CTL_COMPACT_AT"] = "0.75"
            self.assertEqual(config.DEFAULT_COMPACT_AT, 0.75)
            with self.assertRaises(AttributeError):
                getattr(config, "UNKNOWN")
        env = {
            "CODEX_CTL_TIMEOUT": "bad", "CODEX_CTL_IDLE_TIMEOUT": "-1", "CODEX_CTL_HEARTBEAT": "bad",
        }
        result = subprocess.run(
            [sys.executable, "-B", "-c", "import codex_ctl, codex_ctl.cli, codex_ctl.runner"],
            env={**os.environ, **env, "PYTHONPATH": str(ROOT / "src")},
            cwd=self.work, text=True, capture_output=True, check=True,
        )
        self.assertEqual(result.stderr, "")
        for argv in (("--version",), ("--help",), ("read", "--help"), ("read", "thread-test"),
                     ("models",), ("status",), ("interrupt", "thread-test", "turn-test")):
            with self.subTest(argv=argv):
                self.assertEqual(self.cli(*argv, **env).stderr, "")
        for name in ("start", "send", "queue", "fork", "review", "compact"):
            result = self.cli(name, "--help", **env)
            self.assertIn("default: 1800", result.stdout)
            self.assertEqual(result.stderr.count("invalid CODEX_CTL_TIMEOUT"), 1)
            self.assertEqual("invalid CODEX_CTL_HEARTBEAT" in result.stderr, name != "compact")

    def test_all_commands_emit_one_json_object_on_rpc_or_queue_error(self):
        for argv in (
            ("status",), ("start", "work"), ("send", "thread-test", "work"),
            ("read", "thread-test"), ("models",), ("fork", "thread-test"),
            ("review",), ("compact", "thread-test"), ("revert", "thread-test", "--before-turn", "t"),
            ("interrupt", "thread-test", "t"), ("steer", "thread-test", "t", "change"),
            ("queue", "thread-test", "work"),
        ):
            with self.subTest(argv=argv):
                queue = argv[0] == "queue"
                proc = self.cli(
                    *argv, "--json", "-q", scenario="queue_error" if queue else "rpc_error",
                    code=7 if queue else 1,
                )
                data = json.loads(proc.stdout)
                self.assertFalse(data["ok"])
                self.assertEqual(data["status"], "error")
                self.assertIn("refused" if queue else "rejected", data["error"])
                self.assertEqual(proc.stderr, "")
                if "thread-test" in argv:
                    self.assertEqual(data["threadId"], "thread-test")
                if argv[0] in ("steer", "interrupt"):
                    self.assertEqual(data["turnId"], "t")

    def test_preflight_and_argument_failures_are_json(self):
        for argv, code in (
            (("start", ""), 1), (("send", "t", "--no-wait"), 1), (("fork", "t", "-"), 1),
            (("start", "--summary", "invalid", "text"), 2),
            (("revert", "t"), 2), (("review", "--commit", "abc", "--base", "main"), 2),
            (("review", "--title", "wrong"), 1), (("steer", "t", "u", "-f", "missing"), 1),
            (("start", "--events-file", ".", "work"), 1), (("start", "text", "extra"), 2),
            (("send", "t", "--unknown"), 2), (("start", "--timeout", "-1", "text"), 2),
        ):
            with self.subTest(argv=argv):
                proc = self.cli(*argv, "-q", "--json", code=code)
                data = json.loads(proc.stdout)
                self.assertFalse(data["ok"])
                self.assertEqual(data["status"], "error")
                self.assertTrue(data["error"])
                self.assertEqual(proc.stderr, "")
        self.assertFalse(self.trace.exists())
        proc = self.cli("send", "thread-test", "--json", "--timeout", "bad", code=2)
        self.assertEqual(json.loads(proc.stdout)["threadId"], "thread-test")
        proc = self.cli("review", "--help", "--json")
        self.assertIn("--uncommitted", json.loads(proc.stdout)["help"])
        proc = self.cli("models", "--json", code=1, CODEX_CTL_BIN=str(self.work / "absent"))
        self.assertFalse(json.loads(proc.stdout)["ok"])

    def test_exception_paths_and_signal_handlers(self):
        from contextlib import redirect_stderr, redirect_stdout
        from io import StringIO

        previous = signal.getsignal(signal.SIGTERM)
        for exc, status, code in (
            (TimeoutError("deadline"), "timeout", 1),
            (KeyboardInterrupt(), "interrupted", 130),
            (ValueError("bad input"), "error", 1),
        ):
            with patch.object(cli, "_client", side_effect=exc):
                with redirect_stdout(StringIO()) as out, redirect_stderr(StringIO()) as err:
                    self.assertEqual(cli.main(["read", "thread-test", "--json", "-q"]), code)
                data = json.loads(out.getvalue())
                self.assertEqual(data["status"], status)
                self.assertEqual(data["threadId"], "thread-test")
                self.assertEqual(err.getvalue(), "")
                self.assertEqual(signal.getsignal(signal.SIGTERM), previous)

    def test_model_pagination_filtering_and_loop_detection(self):
        text = self.cli("models").stdout
        self.assertIn("model-a (default)  effort=medium [low, medium]  Description of model-a", text)
        self.assertIn("model-b", text)
        self.assertNotIn("model-hidden", text)
        self.assertEqual(self.last("model/list"), {"includeHidden": False, "cursor": "page-two"})
        data = json.loads(self.cli("models", "--all", "--json").stdout)
        self.assertEqual([m["id"] for m in data["models"]], ["model-a", "model-hidden", "model-b"])
        self.assertTrue(self.last("model/list")["includeHidden"])
        result = self.cli("models", "--json", scenario="cursor_loop", code=1)
        self.assertIn("cursor", json.loads(result.stdout)["error"])
        result = self.cli("models", "--json", scenario="empty_cursor")
        self.assertTrue(json.loads(result.stdout)["ok"])
        result = self.cli("models", "--json", scenario="empty_cursor_loop", code=1)
        self.assertIn("repeated", json.loads(result.stdout)["error"])

    def test_custom_status_handshake_filters_and_failure(self):
        args = ("--sock", "other.sock", "status", "-C", "src", "--search", "term", "--archived")
        status = json.loads(self.cli(*args, "--json").stdout)
        self.assertEqual(status["daemon"], {
            "status": "reachable", "userAgent": "offline-test", "socketPath": "other.sock",
        })
        self.assertEqual(self.params("thread/list"), {
            "cwd": str(self.work / "src"), "searchTerm": "term", "archived": True,
            "limit": 10, "sortKey": "updated_at", "sortDirection": "desc",
        })
        self.assertIn("userAgent=offline-test", self.cli(*args).stdout)
        status = json.loads(self.cli(*args, "--json", scenario="init_error", code=1).stdout)
        self.assertEqual(status["daemon"]["status"], "unreachable")
        self.assertFalse(status["ok"])
        self.assertFalse(any("daemon" in row.get("argv", []) for row in self.records()))

    def test_read_history_context_and_json_last_message(self):
        text = self.cli("read", "thread-test", "--turns", scenario="read_failed").stdout
        for marker in ("Effort:  high", "items=3 (agentMessage=3)", "error=test failure",
                       "status=interrupted error=interrupted"):
            self.assertIn(marker, text)
        result = self.cli("read", "thread-test", "--last-assistant", "--json")
        self.assertEqual(json.loads(result.stdout)["text"], "Last reply")

    def test_active_turn_controls_require_or_detect_socket(self):
        for name in ("interrupt", "steer"):
            argv = [name, "thread-test", "turn-test", "--json"]
            if name == "steer":
                argv.append("new detail")
            result = self.cli(*argv, CODEX_CTL_SOCKET=str(self.work / "absent.sock"), code=1)
            error = json.loads(result.stdout)["error"]
            for word in ("--sock PATH", "--stdio", "SIGINT", "SIGTERM"):
                self.assertIn(word, error)
        self.assertFalse(self.trace.exists())
        result = self.cli("interrupt", "thread-test", "turn-test", "--json")
        self.assertTrue(json.loads(result.stdout)["ok"])
        self.assertEqual(self.records()[0]["argv"], ["app-server", "proxy", "--sock", str(self.socket)])
        (self.work / "image.png").touch()
        result = self.cli(
            "steer", "thread-test", "turn-test", "--sock", "explicit.sock", "-i", "image.png",
            "-f", "-", "--json", stdin="adjust",
        )
        self.assertEqual(json.loads(result.stdout)["turnId"], "turn-test")
        self.assertIn(["app-server", "proxy", "--sock", "explicit.sock"],
                      [row.get("argv") for row in self.records()])
        self.assertEqual(self.params("turn/steer"), {
            "threadId": "thread-test", "expectedTurnId": "turn-test",
            "input": [{"type": "text", "text": "adjust"},
                      {"type": "localImage", "path": str(self.work / "image.png")}],
        })

    def test_auto_socket_is_opt_in_and_falls_back_to_stdio(self):
        self.cli("start", "work")
        self.assertEqual(self.records()[0]["argv"], ["app-server", "--stdio"])
        for argv, environment in (
            (("--auto-sock", "start", "work"), {}),
            (("start", "--auto-sock", "work"), {}),
            (("start", "work"), {"CODEX_CTL_AUTO_SOCKET": "TrUe"}),
        ):
            self.trace.unlink(missing_ok=True)
            self.cli(*argv, **environment)
            self.assertEqual(
                self.records()[0]["argv"],
                ["app-server", "proxy", "--sock", str(self.socket)],
            )
        self.trace.unlink(missing_ok=True)
        self.socket.unlink()
        self.cli("--auto-sock", "start", "work")
        self.assertEqual(self.records()[0]["argv"], ["app-server", "--stdio"])
        self.trace.unlink(missing_ok=True)
        self.cli("start", "work", CODEX_CTL_AUTO_SOCKET="yes")
        self.assertEqual(self.records()[0]["argv"], ["app-server", "--stdio"])

    def test_separator_preserves_dash_prompt_after_flags(self):
        for argv in (("start",), ("send", "t", "--stream"), ("fork", "t"),
                     ("queue", "t"), ("steer", "t", "u")):
            with self.subTest(command=argv[0]):
                literal = "---\nmarkdown" if argv[0] != "start" else "- list item"
                self.cli(*argv, "--json", "--", literal)
                if argv[0] == "queue":
                    self.assertEqual(self.records()[-1]["argv"][-1], literal)
                else:
                    method = "turn/steer" if argv[0] == "steer" else "turn/start"
                    self.assertEqual(self.last(method)["input"][0]["text"], literal)
        self.assertEqual(self.cli("start", "--", "--json").stdout, "All done.\n")

    def test_images_schema_roots_and_thread_settings(self):
        (self.work / "picture").touch()
        (self.work / "schema").write_text('{"type":"object","title":"✓"}', encoding="utf-8")
        for name, method in (("start", "thread/start"), ("send", "thread/resume"), ("fork", "thread/fork")):
            with self.subTest(command=name):
                argv = [name] if name == "start" else [name, "thread-test"]
                if name != "send":
                    argv.append("--ephemeral")
                self.cli(
                    *argv, "-i", "picture", "--image", "https://example.org/image",
                    "-i", "data:image/png;base64,AA==", "-i", "http://example.org/other",
                    "--output-schema", "schema", "--summary", "detailed", "--add-dir", "extra",
                    "--add-dir", "src/../other", "--network-access", "--developer-instructions",
                    "Be concise.", "--json", "hello",
                )
                options = self.last(method)
                self.assertEqual(options["developerInstructions"], "Be concise.")
                self.assertEqual(options.get("ephemeral"), True if name != "send" else None)
                turn = self.last("turn/start")
                self.assertEqual(turn["input"], [
                    {"type": "text", "text": "hello"},
                    {"type": "localImage", "path": str(self.work / "picture")},
                    {"type": "image", "url": "https://example.org/image"},
                    {"type": "image", "url": "data:image/png;base64,AA=="},
                    {"type": "image", "url": "http://example.org/other"},
                ])
                self.assertEqual(turn["outputSchema"], {"type": "object", "title": "✓"})
                self.assertEqual(turn["sandboxPolicy"], {
                    "type": "workspaceWrite", "networkAccess": True,
                    "writableRoots": [str(self.work / "extra"), str(self.work / "other")],
                })
                self.assertEqual(turn["summary"], "detailed")
                self.assertNotIn("ephemeral", turn)
                self.assertNotIn("developerInstructions", turn)

    def test_bad_inputs_never_start_rpc(self):
        for content in ("[]", "{invalid"):
            (self.work / "schema").write_text(content)
            self.cli("start", "--json", "--output-schema", "schema", "hello", code=1)
        for flags in (("-s", "read-only", "--add-dir", "extra"), ("-i", "missing"), ("-i", ".")):
            self.cli("start", "--json", *flags, "hello", code=1)
        self.cli("steer", "t", "u", "-i", "absent", "test", code=1)
        self.assertFalse(self.trace.exists())

    def test_sandbox_inheritance(self):
        self.cli("send", "t", "--network-access", "test", scenario="read_only")
        self.assertEqual(self.last("turn/start")["sandboxPolicy"], {"type": "readOnly", "networkAccess": True})
        self.cli("fork", "t", "--add-dir", "add", "test", scenario="inherited")
        self.assertEqual(self.last("turn/start")["sandboxPolicy"]["writableRoots"],
                         ["/workspace", str(self.work / "add")])
        result = self.cli("send", "t", "--add-dir", "add", "test", scenario="read_only", code=1)
        self.assertIn("read-only", result.stderr)

    def test_queue_rejects_rpc_overrides_before_reading_prompt(self):
        for flags in (
            ("-m", "model-a"), ("--effort", "high"), ("-s", "workspace-write"), ("-a", "never"),
            ("--approvals-reviewer", "user"), ("--approve-for-me",), ("-i", "picture"),
            ("--output-schema", "schema"), ("--add-dir", "."), ("--network-access",),
            ("--summary", "none"), ("--developer-instructions", "text"), ("--events-file", "events"),
        ):
            with self.subTest(flags=flags):
                result = self.cli("send", "t", "--via", "queue", "--json", *flags, code=1)
                self.assertIn("send --via queue", json.loads(result.stdout)["error"])
        self.assertFalse(self.trace.exists())
        result = self.cli(
            "send", "t", "--via", "queue", "test", CODEX_CTL_MODEL="model-a", CODEX_CTL_EFFORT="high",
        )
        self.assertEqual(result.stdout, "Queued reply\n")

    def test_compact_at_triggers_pre_turn_compaction_and_skips_below_threshold(self):
        rollout = self.sessions / "rollout-thread-test.jsonl"
        rollout.write_text(json.dumps({
            "type": "token_usage_record",
            "payload": {
                "usage": {
                    "last": {"inputTokens": 900},
                    "modelContextWindow": 1000,
                },
            },
        }) + "\n")
        result = self.cli("send", "thread-test", "--compact-at", "0.8", "work", "--json")
        data = json.loads(result.stdout)
        self.assertTrue(data["ok"])
        self.assertEqual(data["compacted"], 2)
        self.assertIn("pre-turn compaction: ctx=900/1000 (90%) >= 80%", result.stderr)
        methods = [row.get("method") for row in self.records()]
        self.assertLess(methods.index("thread/compact/start"), methods.index("turn/start"))

        self.trace.unlink()
        rollout.write_text(json.dumps({
            "type": "event_msg",
            "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 500},
                    "model_context_window": 1000,
                },
            },
        }) + "\n")
        result = self.cli("send", "thread-test", "--compact-at", "0.8", "work", "--json")
        self.assertTrue(json.loads(result.stdout)["ok"])
        methods = [row.get("method") for row in self.records()]
        self.assertNotIn("thread/compact/start", methods)
        self.assertLess(methods.index("thread/resume"), methods.index("turn/start"))

        self.trace.unlink()
        rollout.write_text(json.dumps({
            "type": "token_usage_record",
            "payload": {
                "usage": {"last": {"inputTokens": 900}, "modelContextWindow": 1000},
            },
        }) + "\n")
        result = self.cli(
            "send", "thread-test", "--compact-at", "0.8", "work", "--json",
            CODEX_CTL_COMPACT_AT="0.8",
        )
        self.assertTrue(json.loads(result.stdout)["ok"])
        self.assertIn("thread/compact/start", [row.get("method") for row in self.records()])

    def test_review_precompacts_only_when_resuming_existing_thread(self):
        rollout = self.sessions / "rollout-thread-test.jsonl"
        rollout.write_text(json.dumps({
            "type": "token_usage_record",
            "payload": {
                "usage": {"last": {"inputTokens": 900}, "modelContextWindow": 1000},
            },
        }) + "\n")
        result = self.cli("review", "thread-test", "--compact-at", "0.8", "--json")
        self.assertTrue(json.loads(result.stdout)["ok"])
        methods = [row.get("method") for row in self.records()]
        self.assertLess(methods.index("thread/compact/start"), methods.index("review/start"))

        self.trace.unlink()
        result = self.cli("review", "--new", "--compact-at", "0.8", "--json")
        self.assertTrue(json.loads(result.stdout)["ok"])
        self.assertNotIn("thread/compact/start", [row.get("method") for row in self.records()])

        self.trace.unlink()
        result = self.cli(
            "review", "thread-test", "--compact-at", "0.8", "--json",
            scenario="failed", code=1,
        )
        self.assertFalse(json.loads(result.stdout)["ok"])
        methods = [row.get("method") for row in self.records()]
        self.assertIn("thread/compact/start", methods)
        self.assertNotIn("review/start", methods)

    def test_compact_at_uses_response_usage_and_aborts_after_failed_compaction(self):
        result = self.cli(
            "send", "thread-test", "--compact-at", "0.8", "work", "--json",
            scenario="response_usage",
        )
        self.assertTrue(json.loads(result.stdout)["ok"])
        self.assertIn("thread/compact/start", [row.get("method") for row in self.records()])

        self.trace.unlink()
        rollout = self.sessions / "rollout-thread-test.jsonl"
        rollout.write_text(json.dumps({
            "type": "token_usage_record",
            "payload": {
                "usage": {"last": {"inputTokens": 950}, "modelContextWindow": 1000},
            },
        }) + "\n")
        result = self.cli(
            "send", "thread-test", "--compact-at", "0.8", "work", "--json",
            scenario="failed", code=1,
        )
        data = json.loads(result.stdout)
        self.assertFalse(data["ok"])
        self.assertEqual(data["status"], "error")
        methods = [row.get("method") for row in self.records()]
        self.assertIn("thread/compact/start", methods)
        self.assertNotIn("turn/start", methods)

    def test_compact_at_validation_and_queue_rejection(self):
        for value in ("0", "-0.5", "1.5"):
            result = self.cli(
                "send", "thread-test", "--compact-at", value, "work", "--json", "-q", code=2,
            )
            self.assertIn("expected a number in (0, 1]", json.loads(result.stdout)["error"])
        result = self.cli(
            "send", "thread-test", "--via", "queue", "--compact-at", "0.8", "work",
            "--json", "-q", code=1,
        )
        self.assertIn("--compact-at", json.loads(result.stdout)["error"])
        result = self.cli(
            "send", "thread-test", "--via", "queue", "--timeout-grace", "3", "work",
            "--json", "-q", code=1,
        )
        self.assertIn("--timeout-grace", json.loads(result.stdout)["error"])
        self.assertFalse(self.trace.exists())


    def test_fork_metadata_and_first_turn(self):
        result = self.cli(
            "fork", "thread-source", "--last-turn", "turn-old", "--name", "Branch",
            "--save-id", "ids/fork", "--ephemeral", "-C", "src", "-m", "model-b", "-s", "read-only",
            "-a", "never", "--approvals-reviewer", "user", "--developer-instructions", "Read", "--json",
        )
        data = json.loads(result.stdout)
        self.assertEqual(data["forkedFrom"], "thread-source")
        self.assertEqual(data["thread"]["id"], data["threadId"])
        self.assertEqual(data["threadId"], "thread-fork")
        self.assertEqual((self.work / "ids/fork").read_text(), "thread-fork\n")
        self.assertEqual(self.params("thread/fork"), {
            "threadId": "thread-source", "lastTurnId": "turn-old", "ephemeral": True,
            "cwd": str(self.work / "src"), "model": "model-b", "sandbox": "read-only",
            "approvalPolicy": "never", "approvalsReviewer": "user", "developerInstructions": "Read",
        })
        self.assertEqual(self.params("thread/name/set"), {"threadId": "thread-fork", "name": "Branch"})
        self.assertFalse(any(row.get("method") == "turn/start" for row in self.records()))
        self.assertEqual(self.cli("fork", "t").stdout, "thread-fork\n")
        (self.work / "prompt").write_text("from file")
        for flags, stdin, expected in (
            (["-f", "prompt"], "", "from file"),
            (["-f", "-"], "explicit", "explicit"), (["-"], "stdin", "stdin"),
        ):
            proc = self.cli("fork", "t", *flags, "--json", stdin=stdin, CODEX_CTL_MODEL="model-a")
            self.assertEqual(json.loads(proc.stdout)["text"], "All done.")
            self.assertEqual(self.last("thread/fork"), {"threadId": "t"})
            self.assertEqual(self.last("turn/start"), {
                "threadId": "thread-fork", "input": [{"type": "text", "text": expected}],
            })
        self.trace.unlink(missing_ok=True)
        self.cli("fork", "t", "--json", stdin="must be ignored")
        self.assertFalse(any(row.get("method") == "turn/start" for row in self.records()))

    def test_fork_does_not_wait_on_open_stdin(self):
        with subprocess.Popen(
            [CLI, "fork", "thread-source"], cwd=self.work, stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as proc:
            try:
                self.assertEqual(proc.wait(timeout=4), 0)
                self.assertEqual(proc.stdout.read(), "thread-fork\n")
            finally:
                if proc.poll() is None:
                    proc.kill()

    def test_fork_ignores_nonempty_unclosed_ambient_pipe(self):
        with subprocess.Popen(
            [CLI, "fork", "thread-source", "--json"], cwd=self.work,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as proc:
            proc.stdin.write("this remains open")
            proc.stdin.flush()
            try:
                self.assertEqual(proc.wait(timeout=4), 0)
                data = json.loads(proc.stdout.read())
                self.assertEqual(data["forkedFrom"], "thread-source")
                self.assertFalse(any(row.get("method") == "turn/start" for row in self.records()))
            finally:
                if proc.poll() is None:
                    proc.kill()

    def test_review_targets_and_early_completion(self):
        for flags, target in (
            ([], {"type": "uncommittedChanges"}),
            (["--uncommitted"], {"type": "uncommittedChanges"}),
            (["--base", "main"], {"type": "baseBranch", "branch": "main"}),
            (["--commit", "abc", "--title", "Sample"], {"type": "commit", "sha": "abc", "title": "Sample"}),
            (["--custom", "Inspect"], {"type": "custom", "instructions": "Inspect"}),
        ):
            with self.subTest(flags=flags):
                result = self.cli("review", "thread-source", *flags, "--json", scenario="early")
                data = json.loads(result.stdout)
                self.assertEqual(data["turnId"], "turn-test")
                self.assertEqual(data["text"], "Review complete.")
                self.assertEqual(self.last("thread/resume"), {"threadId": "thread-source"})
                self.assertEqual(self.last("review/start"), {"threadId": "thread-source", "target": target})
        self.cli("review", "thread-source", "--new", "-C", "src", "-m", "model-a")
        self.assertEqual(self.last("thread/start"), {
            "cwd": str(self.work / "src"), "model": "model-a",
            "sandbox": "read-only", "approvalPolicy": "never",
        })
        self.assertEqual(self.last("review/start")["threadId"], "thread-test")
        output = self.cli("review", "--stream", scenario="review_delta")
        self.assertEqual(self.last("thread/start")["cwd"], str(self.work))
        self.assertEqual(output.stdout, "Checking.\n\nReview complete.\n")

    def test_events_are_appended_for_target_notifications_only(self):
        path = self.work / "events.jsonl"
        for argv in (("start", "work"), ("send", "t", "work"), ("fork", "t", "work"), ("review", "t")):
            proc = self.cli(*argv, "--json", "--events-file", path, "--stream", "-q", scenario="early")
            self.assertTrue(json.loads(proc.stdout)["ok"])
            self.assertEqual(proc.stderr, "")
        rows = [json.loads(line) for line in path.read_text().splitlines()]
        self.assertTrue(all(row.keys() == {"method", "params"} for row in rows))
        self.assertFalse(any(row["params"]["threadId"] == "unrelated" for row in rows))
        self.assertEqual(
            [row["params"]["threadId"] for row in rows if row["method"] == "turn/completed"
             and row["params"]["turn"]["status"] == "completed"],
            ["thread-test", "t", "thread-fork", "t"],
        )
        self.assertTrue(any(row["params"].get("item", {}).get("type") == "exitedReviewMode"
                            for row in rows))
        self.assertTrue(any(row["params"].get("turn", {}).get("id") == "old" for row in rows))

    def test_compaction_waits_for_target_event_or_error(self):
        for scenario, status in (("success", "compacted"), ("early", "compacted"), ("idle", "timeout"),
                                 ("eof", "eof"), ("failed", "error")):
            with self.subTest(scenario=scenario):
                proc = self.cli(
                    "compact", "t", "--timeout", "1", "-q", "--json",
                    scenario=scenario, code=0 if status == "compacted" else 1,
                )
                data = json.loads(proc.stdout)
                self.assertEqual(data["status"], status)
                self.assertEqual(data["threadId"], "t")
                self.assertIn("elapsedSec", data)
                self.assertEqual(proc.stderr, "")
                self.assertEqual(self.last("thread/resume"), {"threadId": "t"})
                self.assertEqual(self.last("thread/compact/start"), {"threadId": "t"})
        self.assertIn("Compacted thread=t", self.cli("compact", "t").stdout)
        for scenario, status in (
            ("stale_success", "compacted"), ("stale_failure", "timeout"),
            ("early_rejected", "error"), ("early_unacked", "timeout"),
        ):
            proc = self.cli(
                "compact", "t", "--timeout", "1", "--json", "-q",
                scenario=scenario, code=0 if status == "compacted" else 1,
            )
            self.assertEqual(json.loads(proc.stdout)["status"], status)

    def test_revert_reports_server_response(self):
        data = json.loads(self.cli("revert", "t", "--before-turn", "u", "--json").stdout)
        self.assertEqual(self.params("thread/revert"), {"threadId": "t", "beforeTurnId": "u"})
        self.assertEqual(data["thread"]["id"], "t")
        self.assertTrue(data["ok"])

    def test_rich_observability_and_completion_metrics(self):
        setup = self.cli("start", "test", scenario="init_warning")
        self.assertIn("configWarning: Setup warning", setup.stderr)
        result = self.cli("start", "test", "--json", scenario="rich")
        data = json.loads(result.stdout)
        self.assertEqual(data["filesChanged"], 1)
        self.assertEqual(data["compacted"], 2)
        for marker in (
            "cmd(status=failed, 0.0s): exit 1", "fileChange(status=declined): 1 file(s)",
            "mcpToolCall(start): docs/lookup", "mcpToolCall(completed): docs/lookup",
            "collabAgentToolCall(start): spawnAgent", "collabAgentToolCall(completed): spawnAgent",
            "subAgentActivity(started): thread-child", "webSearch: sample query",
            "plan: 1 step(s) (inProgress=1)", "autoApprovalReview/strictReviewRequired",
            "guardianWarning: Check the action", "warning: Test warning", "configWarning: Test config warning",
            "autoReview(denied): Needs manual review [risk=high action=echo test]", "filesChanged=1",
        ):
            self.assertIn(marker, result.stderr)
        self.assertEqual(self.cli("start", "test", "-q", "--json", scenario="approvals").stderr, "")

    def test_preserves_resolved_policy_fields_for_all_thread_modes(self):
        expected = {
            "type": "workspaceWrite", "writableRoots": ["/workspace", str(self.work / "extra")],
            "networkAccess": True, "excludeSlashTmp": True, "excludeTmpdirEnvVar": True,
        }
        for argv in (
            ("start", "--network-access", "--add-dir", "extra", "work"),
            ("send", "thread-test", "--network-access", "--add-dir", "extra", "work"),
            ("fork", "source", "--network-access", "--add-dir", "extra", "work"),
        ):
            self.cli(*argv, scenario="inherited")
            self.assertEqual(self.last("turn/start")["sandboxPolicy"], expected)

    def test_option_values_are_not_json_flags_and_quiet_skips_timer_warnings(self):
        result = self.cli("status", "--search", "--json")
        self.assertIn("Daemon: running", result.stdout)
        self.assertEqual(self.params("thread/list")["searchTerm"], "--json")
        result = self.cli("start", "--name", "--json", "work")
        self.assertIn("All done", result.stdout)
        self.assertEqual(self.params("thread/name/set")["name"], "--json")
        help_result = self.cli("review", "--help", "--json")
        self.assertIn("--uncommitted", json.loads(help_result.stdout)["help"])
        for command, rest in (
            ("start", ["work"]), ("send", ["t", "work"]), ("queue", ["t", "work"]),
            ("fork", ["t", "work"]), ("review", ["t"]), ("compact", ["t"]),
        ):
            result = self.cli(
                command, *rest, "--json", "-q", CODEX_CTL_TIMEOUT="invalid",
                CODEX_CTL_IDLE_TIMEOUT="invalid", CODEX_CTL_HEARTBEAT="invalid",
                scenario="queue_error" if command == "queue" else "success",
                code=7 if command == "queue" else 0,
            )
            self.assertEqual(result.stderr, "")

    def test_nonstandard_json_constants_and_rpc_numbers_are_rejected(self):
        for constant in ("NaN", "Infinity", "-Infinity"):
            (self.work / "schema").write_text('{"value":' + constant + "}")
            result = self.cli("start", "--output-schema", "schema", "test", "--json", code=1)
            self.assertIn("Invalid JSON constant", json.loads(result.stdout)["error"])
            self.assertFalse(self.trace.exists())
        from codex_ctl.rpc import AppServerClient
        client = self.enterContext(AppServerClient())
        client.initialize()
        with self.assertRaises(ValueError):
            client.notify("test/notice", {"value": float("nan")})

    def test_status_custom_socket_matches_env_and_detects_conflicting_version_path(self):
        result = self.cli("--sock", str(self.socket), "status", "--json")
        self.assertEqual(json.loads(result.stdout)["daemon"]["status"], "reachable")
        result = self.cli("status", "--json", scenario="socket_mismatch")
        data = json.loads(result.stdout)["daemon"]
        self.assertEqual(data["status"], "reachable")
        self.assertEqual(data["userAgent"], "offline-test")
        self.assertEqual(data["socketPath"], str(self.socket))

    def test_events_file_write_failure_does_not_lose_completion(self):
        from codex_ctl.rpc import AppServerClient
        from codex_ctl.runner import run_rpc_turn
        class BrokenEvents:
            def write(self, value):
                raise OSError("synthetic write failure")
            def flush(self):
                raise OSError("synthetic flush failure")
        with AppServerClient() as client:
            client.initialize()
            data = run_rpc_turn(
                client, "thread-test", "work", timeout=2, events_file=BrokenEvents(), quiet=True,
            )
        self.assertEqual(data["status"], "error")
        self.assertIn("events-file write failed", data["error"])

    def test_fork_ignores_nonempty_open_ambient_pipe(self):
        with subprocess.Popen(
            [CLI, "fork", "thread-source", "--json"], cwd=self.work,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        ) as proc:
            proc.stdin.write("text without EOF")
            proc.stdin.flush()
            try:
                self.assertEqual(proc.wait(timeout=4), 0)
                self.assertEqual(json.loads(proc.stdout.read())["forkedFrom"], "thread-source")
                self.assertFalse(any(row.get("method") == "turn/start" for row in self.records()))
            finally:
                if proc.poll() is None:
                    proc.kill()

    def test_preserves_resolved_policy_fields_for_all_thread_modes(self):
        expected = {
            "type": "workspaceWrite", "writableRoots": ["/workspace", str(self.work / "extra")],
            "networkAccess": True, "excludeSlashTmp": True, "excludeTmpdirEnvVar": True,
        }
        for argv in (
            ("start", "--network-access", "--add-dir", "extra", "work"),
            ("send", "thread-test", "--network-access", "--add-dir", "extra", "work"),
            ("fork", "source", "--network-access", "--add-dir", "extra", "work"),
        ):
            self.cli(*argv, scenario="inherited")
            self.assertEqual(self.last("turn/start")["sandboxPolicy"], expected)

    def test_option_values_and_quiet_timer_defaults(self):
        result = self.cli("status", "--search", "--json")
        self.assertIn("Daemon: running", result.stdout)
        self.assertEqual(self.params("thread/list")["searchTerm"], "--json")
        result = self.cli("start", "--name", "--json", "work")
        self.assertIn("All done", result.stdout)
        self.assertEqual(self.params("thread/name/set")["name"], "--json")
        help_data = json.loads(self.cli("review", "--help", "--json").stdout)
        self.assertIn("--uncommitted", help_data["help"])
        for command, rest in (
            ("start", ["work"]), ("send", ["t", "work"]), ("queue", ["t", "work"]),
            ("fork", ["t", "work"]), ("review", ["t"]), ("compact", ["t"]),
        ):
            proc = self.cli(
                command, *rest, "--json", "-q",
                CODEX_CTL_TIMEOUT="invalid", CODEX_CTL_IDLE_TIMEOUT="invalid",
                CODEX_CTL_HEARTBEAT="invalid",
                CODEX_CTL_TIMEOUT_GRACE="invalid", CODEX_CTL_COMPACT_AT="invalid",
                scenario="queue_error" if command == "queue" else "success",
                code=7 if command == "queue" else 0,
            )
            self.assertEqual(proc.stderr, "")
        self.assertEqual(
            self.cli("read", "t", CODEX_CTL_TIMEOUT_GRACE="invalid").stderr, ""
        )
        result = self.cli("start", "work", CODEX_CTL_TIMEOUT_GRACE="invalid")
        self.assertIn("invalid CODEX_CTL_TIMEOUT_GRACE", result.stderr)

    def test_nan_schema_and_outbound_rpc_are_rejected(self):
        for constant in ("NaN", "Infinity", "-Infinity"):
            (self.work / "schema").write_text('{"value":' + constant + "}")
            result = self.cli("start", "--output-schema", "schema", "test", "--json", code=1)
            self.assertIn("Invalid JSON constant", json.loads(result.stdout)["error"])
            self.assertFalse(self.trace.exists())
        from codex_ctl.rpc import AppServerClient
        client = self.enterContext(AppServerClient())
        client.initialize()
        with self.assertRaises(ValueError):
            client.notify("test/notice", {"value": float("nan")})

    def test_custom_socket_detection(self):
        result = self.cli("--sock", str(self.socket), "status", "--json")
        self.assertEqual(json.loads(result.stdout)["daemon"]["status"], "reachable")
        result = self.cli("status", "--json", scenario="socket_mismatch")
        data = json.loads(result.stdout)["daemon"]
        self.assertEqual(data["status"], "reachable")
        self.assertEqual(data["userAgent"], "offline-test")
        self.assertEqual(data["socketPath"], str(self.socket))

    def test_queue_wait_handles_late_file_and_prefers_final_text(self):
        path = self.sessions / "rollout-thread-test.jsonl"

        def create_later():
            deadline = time.monotonic() + 4
            while not self.trace.exists() and time.monotonic() < deadline:
                time.sleep(0.01)
            time.sleep(0.2)
            event = {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "Delayed"}}
            path.write_text(json.dumps(event) + "\n")

        writer = threading.Thread(target=create_later)
        writer.start()
        self.addCleanup(writer.join)
        argv = ("queue", "thread-test", "--wait", "text")
        self.assertEqual(self.cli(*argv, scenario="delayed").stdout, "Delayed\n")
        result = self.cli(*argv, "--stream", scenario="queue_final")
        self.assertEqual(result.stdout, "Queued reply\nFinal reply\n")
        data = json.loads(self.cli(*argv, "--json", scenario="queue_final").stdout)
        self.assertEqual(data["text"], "Final reply")
        self.assertEqual(data["usage"]["last_token_usage"]["input_tokens"], 10)
        self.assertEqual(data["turnId"], "turn-test")
        self.assertIsNone(data["signal"])
        self.assertIn("elapsedSec", data)

    def test_review_timeout_interrupt_and_pre_ack_errors(self):
        proc = self.cli("review", "t", "--timeout", "1", "--json", code=1, scenario="idle")
        self.assertEqual(json.loads(proc.stdout)["status"], "timeout")
        self.assertEqual(self.params("turn/interrupt"), {"threadId": "t", "turnId": "turn-test"})
        for argv in (("review",), ("start", "work"), ("fork", "thread-source", "continue")):
            proc = self.cli(*argv, "--json", "-q", code=1, scenario="reject_start")
            data = json.loads(proc.stdout)
            self.assertEqual(data["status"], "error")
            self.assertIn("rejected", data["error"])
            self.assertEqual(data["threadId"], "thread-fork" if argv[0] == "fork" else "thread-test")
            self.assertEqual(proc.stderr, "")

    def test_real_signals_across_setup_review_compaction_and_queue(self):
        for argv, scenario, sig in (
            (("models",), "stall_initialize", signal.SIGTERM),
            (("read", "t"), "stall_initialize", signal.SIGINT),
            (("compact", "t"), "idle", signal.SIGTERM),
            (("review", "t"), "idle", signal.SIGINT),
            (("send", "t", "work"), "race", signal.SIGTERM),
            (("queue", "t", "--wait", "text"), "queue_idle", signal.SIGINT),
            (("send", "t", "--via", "queue", "text"), "queue_idle", signal.SIGTERM),
        ):
            with self.subTest(argv=argv, sig=sig):
                self.trace.unlink(missing_ok=True)
                with subprocess.Popen(
                    [CLI, *argv, "--json", "-q"], cwd=self.work, stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                    env={**os.environ, "FAKE_SCENARIO": scenario},
                ) as proc:
                    try:
                        deadline = time.monotonic() + 4
                        while not (self.trace.exists() and '"waiting": true' in self.trace.read_text()):
                            self.assertIsNone(proc.poll())
                            self.assertLess(time.monotonic(), deadline)
                            time.sleep(0.02)
                        time.sleep(0.12)
                        proc.send_signal(sig)
                        stdout, stderr = proc.communicate(timeout=6)
                    finally:
                        if proc.poll() is None:
                            proc.kill()
                            proc.communicate()
                self.assertEqual(proc.returncode, 128 + sig)
                data = json.loads(stdout)
                self.assertFalse(data["ok"])
                self.assertEqual(data["status"], "interrupted")
                self.assertEqual(data["signal"], sig)
                self.assertEqual(stderr, "")
                if argv[0] == "review" or scenario == "race":
                    self.assertEqual(self.params("turn/interrupt")["turnId"], "turn-test")


if __name__ == "__main__":
    unittest.main()
