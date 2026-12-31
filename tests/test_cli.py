import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests import CLI, ROOT, OfflineCase
from codex_ctl import __version__


class CliTests(OfflineCase):
    def test_version_help_and_module_entry(self):
        expected = f"codex-ctl {__version__}\n"
        self.assertEqual(self.cli("--version").stdout, expected)
        self.assertIn("resume-tui", self.cli("--help").stdout)
        result = subprocess.run(
            [sys.executable, "-B", "-m", "codex_ctl", "--version"],
            cwd=self.work,
            env={**os.environ, "PYTHONPATH": str(ROOT / "src")},
            text=True,
            capture_output=True,
            check=True,
        )
        self.assertEqual(result.stdout, expected)
        self.assertFalse(self.trace.exists())

    def test_symlink_resolves_checkout_in_another_directory(self):
        link = self.work / "alias"
        link.symlink_to(CLI)
        text = subprocess.check_output([link, "--version"], cwd=self.work, text=True)
        self.assertIn(__version__, text)

    def test_invalid_environment_warns_and_falls_back(self):
        result = self.cli(
            "start", "--help",
            CODEX_CTL_TIMEOUT="bad", CODEX_CTL_IDLE_TIMEOUT="-4", CODEX_CTL_HEARTBEAT="",
        )
        self.assertIn("invalid CODEX_CTL_TIMEOUT, using 1800", result.stderr)
        self.assertIn("invalid CODEX_CTL_IDLE_TIMEOUT, using 600", result.stderr)
        self.assertNotIn("CODEX_CTL_HEARTBEAT", result.stderr)
        self.assertIn("60", result.stdout)
        quiet = self.cli(
            "start", "-q", "--help", CODEX_CTL_TIMEOUT="bad",
            CODEX_CTL_IDLE_TIMEOUT="-4", CODEX_CTL_HEARTBEAT="bad",
        )
        self.assertEqual(quiet.stderr, "")

    def test_zero_timers_are_valid_and_negative_flags_are_rejected(self):
        result = self.cli(
            "start", "-q", "hello", CODEX_CTL_TIMEOUT="0", CODEX_CTL_IDLE_TIMEOUT="0",
            CODEX_CTL_HEARTBEAT="0",
        )
        self.assertEqual(result.stderr, "")
        self.assertIn("non-negative", self.cli("start", "--timeout", "-1", "work", code=2).stderr)

    def test_status_and_json(self):
        text = self.cli("status", "-n", "3").stdout
        self.assertIn("Daemon: running", text)
        self.assertIn("Sample thread", text)
        self.assertEqual(self.params("thread/list"), {
            "limit": 3, "sortKey": "updated_at", "sortDirection": "desc"
        })
        data = json.loads(self.cli("status", "--json").stdout)
        self.assertEqual(data["threads"][0]["id"], "thread-test")
        self.assertIsNone(data["error"])

    def test_read_turns_and_last_assistant(self):
        text = self.cli("read", "thread-test", "--turns").stdout
        self.assertIn("Status:  idle", text)
        self.assertIn("Turns:   1", text)
        self.assertIn("turn-test status=completed duration=25ms", text)
        self.assertTrue(self.params("thread/read")["includeTurns"])
        self.assertEqual(self.cli("read", "thread-test", "--last-assistant").stdout, "Last reply\n")
        data = json.loads(self.cli("read", "thread-test", "--json").stdout)
        self.assertEqual(data["turns"], [])

    def test_start_defaults_and_progress(self):
        result = self.cli("start", "hello", CODEX_CTL_MODEL="", CODEX_CTL_EFFORT="")
        self.assertEqual(self.params("thread/start"), {
            "cwd": str(self.work),
            "sandbox": "workspace-write",
            "approvalPolicy": "on-request",
            "approvalsReviewer": "auto_review",
        })
        turn = self.params("turn/start")
        self.assertEqual(turn["sandboxPolicy"], {"type": "workspaceWrite"})
        self.assertNotIn("model", turn)
        self.assertNotIn("effort", turn)
        self.assertEqual(result.stdout, "All done.\n")
        for marker in (
            "thread=thread-test turn=turn-test", "fileChange: 1", "cmd(exit=0, 1.2s)",
            "compaction: started", "modelRerouted: model-a -> model-b",
            "autoReview(denied): Needs manual review", "error(willRetry=True)",
            "done(status=completed", "cached=75%",
        ):
            self.assertIn(marker, result.stderr)
        self.assertTrue(all(line.startswith("[codex-ctl] ") for line in result.stderr.splitlines()))

    def test_start_with_environment_name_prompt_file_and_save_id(self):
        prompt = self.work / "prompt.txt"
        prompt.write_text("  prepare\nreport ✓\n", encoding="utf-8")
        result = self.cli(
            "start", "--name", "Review", "--save-id", "ids/new", "-C", "src",
            "-f", prompt, "--json", "--stream", "-q",
            CODEX_CTL_MODEL="test-model", CODEX_CTL_EFFORT="high",
        )
        self.assertEqual(result.stderr, "")
        self.assertEqual(json.loads(result.stdout)["text"], "All done.")
        self.assertEqual((self.work / "ids/new").read_text(), "thread-test\n")
        self.assertEqual(self.params("thread/name/set")["name"], "Review")
        self.assertEqual(self.params("thread/start")["model"], "test-model")
        turn = self.params("turn/start")
        self.assertEqual(turn["cwd"], str(self.work / "src"))
        self.assertEqual(turn["effort"], "high")
        self.assertEqual(turn["input"], [{"type": "text", "text": "prepare\nreport ✓"}])

    def test_send_inherits_thread_including_directory_and_policies(self):
        result = self.cli(
            "send", "thread-test", "--stream", "-", stdin="  continue\n",
            CODEX_CTL_MODEL="for-new-threads", CODEX_CTL_EFFORT="medium",
        )
        self.assertEqual(result.stdout, "One step.\n\nAll done.\n")
        self.assertEqual(self.params("thread/resume"), {"threadId": "thread-test"})
        self.assertEqual(self.params("turn/start"), {
            "threadId": "thread-test", "input": [{"type": "text", "text": "continue"}],
        })

    def test_send_explicit_overrides_and_approval_shortcut(self):
        self.cli(
            "send", "thread-test", "--approve-for-me", "-C", "src", "-m", "test-model",
            "--effort", "medium", "-s", "read-only", "--approvals-reviewer", "user", "continue",
        )
        resume = self.params("thread/resume")
        self.assertEqual(resume["sandbox"], "read-only")
        self.assertEqual(resume["approvalsReviewer"], "user")
        self.assertEqual(resume["approvalPolicy"], "on-request")
        turn = self.params("turn/start")
        self.assertEqual(turn["sandboxPolicy"], {"type": "readOnly"})
        self.assertEqual(turn["effort"], "medium")
        for options in (resume, turn):
            self.assertEqual(options["cwd"], str(self.work / "src"))
            self.assertEqual(options["model"], "test-model")

    def test_implicit_and_file_stdin(self):
        self.cli("start", stdin="implicit")
        self.cli("send", "thread-test", "-f", "-", stdin="explicit")
        prompts = [row["params"]["input"][0]["text"] for row in self.records()
                   if row.get("method") == "turn/start"]
        self.assertEqual(prompts, ["implicit", "explicit"])

    def test_empty_prompt_or_missing_file_stops_before_rpc(self):
        self.assertIn("non-empty", self.cli("start", stdin="  ", code=1).stderr)
        self.assertNotIn("Traceback", self.cli("send", "thread-test", "-f", "missing", code=1).stderr)
        self.assertFalse(self.trace.exists())

    def test_no_wait_rejected_before_prompt_or_stdio_launch(self):
        for args in (("start",), ("send", "thread-test")):
            result = self.cli(*args, "--no-wait", code=1)
            self.assertIn("--stdio", result.stderr)
            self.assertIn("--no-wait", result.stderr)
        self.assertFalse(self.trace.exists())

    def test_no_wait_for_proxy(self):
        result = self.cli(
            "--sock", "local.sock", "send", "thread-test", "--json", "--no-wait", "work",
            scenario="idle",
        )
        self.assertEqual(json.loads(result.stdout)["status"], "inProgress")
        self.assertEqual(self.records()[0]["argv"], ["app-server", "proxy", "--sock", "local.sock"])

    def test_partial_failure_always_writes_stderr(self):
        for flags in ([], ["--stream"]):
            with self.subTest(flags=flags):
                result = self.cli("start", "-q", *flags, "work", scenario="failed", code=1)
                self.assertEqual(result.stdout, "One step.\n\nAll done.\n")
                self.assertIn("[codex-ctl] error: turn failed", result.stderr)

    def test_json_eof_error_is_structured(self):
        result = self.cli("start", "-q", "--json", "work", scenario="eof", code=1)
        data = json.loads(result.stdout)
        self.assertEqual(result.stderr, "")
        self.assertEqual(data["status"], "eof")
        self.assertIn("simulated server crash", data["error"])

    def test_idle_timeout_in_cli_interrupts_active_turn(self):
        result = self.cli(
            "start", "--timeout", "0", "--idle-timeout", "1", "--json", "work",
            scenario="idle", code=1,
        )
        self.assertEqual(json.loads(result.stdout)["status"], "idle_timeout")
        self.assertEqual(self.params("turn/interrupt")["turnId"], "turn-test")

    def test_busy_turn_prints_heartbeat_and_obeys_total_timeout(self):
        result = self.cli(
            "send", "thread-test", "--timeout", "2", "--heartbeat", "1", "continue",
            scenario="busy", code=1, CODEX_CTL_IDLE_TIMEOUT="1",
        )
        self.assertIn("heartbeat elapsed=", result.stderr)
        self.assertIn("active_cmd=echo ready", result.stderr)
        self.assertIn("error: turn timed out after 2s", result.stderr)
        self.assertEqual(self.params("turn/interrupt")["threadId"], "thread-test")

    def test_queue_returns_immediately_without_overriding_cwd(self):
        result = self.cli("queue", "thread-test", "--json", "do this")
        self.assertEqual(json.loads(result.stdout)["status"], "queued")
        self.assertEqual(self.records()[0]["argv"], [
            "queue", "--thread", "thread-test", "--resume", "--message", "do this"
        ])

    def test_queue_wait_skips_previous_turn_and_forwards_explicit_cwd(self):
        path = self.sessions / "rollout-thread-test.jsonl"
        path.write_text('{"type":"event_msg","payload":{"type":"task_complete"}}\n')
        result = self.cli("queue", "thread-test", "-C", "sub", "--wait", "--stream", "work")
        self.assertEqual(result.stdout, "Queued reply\n")
        self.assertEqual(self.records()[0]["argv"][1:3], ["-C", str(self.work / "sub")])

    def test_send_via_queue_waits_unless_no_wait(self):
        result = self.cli("send", "thread-test", "--via", "queue", "next")
        self.assertEqual(result.stdout, "Queued reply\n")
        result = self.cli("send", "thread-test", "--via", "queue", "--no-wait", "next")
        self.assertEqual(result.stdout, "accepted\n")
        self.assertTrue(all("-C" not in row["argv"] for row in self.records()))

    def test_queue_failures_and_missing_rollout(self):
        failed = self.cli("queue", "thread-test", "work", scenario="queue_error", code=7)
        self.assertIn("queue refused", failed.stderr)
        for scenario, status in (
            ("no_rollout", "no_rollout"), ("queue_abort", "aborted"), ("queue_failed", "error")
        ):
            result = self.cli(
                "queue", "thread-test", "--wait", "--json", "work", scenario=scenario, code=1
            )
            self.assertEqual(json.loads(result.stdout)["status"], status)

    def test_interrupt_and_resume_tui(self):
        self.cli("interrupt", "thread-test", "turn-test")
        self.assertEqual(self.params("turn/interrupt"), {"threadId": "thread-test", "turnId": "turn-test"})
        self.cli("resume-tui", "thread-test")
        self.assertEqual(self.records()[-1]["argv"], ["resume", "--approve-for-me", "thread-test"])
        self.cli("resume-tui", "thread-test", "--no-approve-for-me", "-C", ".")
        self.assertEqual(self.records()[-1]["argv"], ["resume", "-C", str(self.work), "thread-test"])

    def assert_signal_result(self, signum, exit_code, scenario="idle"):
        with subprocess.Popen(
            [CLI, "start", "--json", "--idle-timeout", "3", "work"],
            cwd=self.work,
            env={**os.environ, "FAKE_SCENARIO": scenario},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
        ) as process:
            try:
                deadline = time.monotonic() + 4
                while not (self.trace.exists() and '"waiting": true' in self.trace.read_text()):
                    self.assertIsNone(process.poll())
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.02)
                process.send_signal(signum)
                stdout, stderr = process.communicate(timeout=6)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.communicate()
        self.assertEqual(process.returncode, exit_code, stderr)
        data = json.loads(stdout)
        self.assertEqual(data["status"], "interrupted")
        self.assertEqual(data["signal"], signum)
        self.assertIn(f"signal {signum}", data["error"])
        if scenario == "idle":
            self.assertEqual(
                self.params("turn/interrupt"), {"threadId": "thread-test", "turnId": "turn-test"}
            )
        else:
            self.assertIsNone(data["turnId"])
            self.assertNotIn("turn/interrupt", [row.get("method") for row in self.records()])

    def test_sigint(self):
        self.assert_signal_result(signal.SIGINT, 130)

    def test_sigterm(self):
        self.assert_signal_result(signal.SIGTERM, 143)

    def test_sigterm_before_start_acknowledgement(self):
        self.assert_signal_result(signal.SIGTERM, 143, scenario="stall_start")


if __name__ == "__main__":
    unittest.main()
