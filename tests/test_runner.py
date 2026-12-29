from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import signal
import sys
import threading
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests import OfflineCase
from codex_ctl.rpc import AppServerClient
from codex_ctl.runner import find_rollout_file, run_rpc_turn, wait_rollout_completion
from codex_ctl.tracker import fail_safe_server_request


class RunnerTests(OfflineCase):
    def run_turn(self, scenario, **options):
        os.environ["FAKE_SCENARIO"] = scenario
        self.out = StringIO()
        self.logs = StringIO()
        options.setdefault("timeout", 3)
        with redirect_stdout(self.out), redirect_stderr(self.logs):
            with AppServerClient(on_server_request=fail_safe_server_request) as client:
                client.initialize()
                return run_rpc_turn(client, "thread-test", "work", **options)

    def test_success_uses_final_text_and_reports_usage(self):
        result = self.run_turn("success")
        self.assertTrue(result["ok"])
        self.assertEqual(result["text"], "All done.")
        self.assertIsNone(result["error"])
        self.assertEqual(result["compacted"], 1)
        self.assertIn("ctx=100/4096, cached=75%, out=45, compacted=1", self.logs.getvalue())
        self.assertEqual(self.out.getvalue(), "")

    def test_fast_notifications_are_replayed_for_requested_turn(self):
        result = self.run_turn("early", stream=True, quiet=True)
        self.assertTrue(result["ok"])
        self.assertEqual(self.out.getvalue(), "One step.\n\nAll done.\n")
        self.assertEqual(self.logs.getvalue(), "")

    def test_success_without_final_text_uses_deltas(self):
        result = self.run_turn("delta_only")
        self.assertEqual(result["text"], "One step.\n\nAll done.")

    def test_failure_returns_partial_deltas_and_error(self):
        result = self.run_turn("failed")
        self.assertFalse(result["ok"])
        self.assertEqual(result["text"], "One step.\n\nAll done.")
        self.assertEqual(result["error"], "turn failed")

    def test_unexpected_eof_returns_promptly(self):
        result = self.run_turn("eof")
        self.assertEqual(result["status"], "eof")
        self.assertIn("simulated server crash", result["error"])
        self.assertEqual(result["text"], "One step.\n\nAll done.")
        self.assertNotIn("turn/interrupt", [row.get("method") for row in self.records()])

    def test_only_target_activity_defers_idle_timeout(self):
        result = self.run_turn("noise", timeout=0, idle_timeout=0.25, heartbeat=0.05)
        self.assertEqual(result["status"], "idle_timeout")
        self.assertEqual(self.params("turn/interrupt"), {"threadId": "thread-test", "turnId": "turn-test"})
        self.assertRegex(
            self.logs.getvalue(), r"heartbeat elapsed=\d+\.\ds idle=\d+\.\ds active_cmd=echo ready"
        )

    def test_busy_turn_hits_total_timeout_and_restores_handlers(self):
        before = [signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)]
        result = self.run_turn("busy", timeout=0.65, idle_timeout=0.4, heartbeat=0)
        self.assertEqual(result["status"], "timeout")
        self.assertEqual(self.params("turn/interrupt")["turnId"], "turn-test")
        self.assertNotIn("heartbeat", self.logs.getvalue())
        self.assertEqual(before, [signal.getsignal(sig) for sig in (signal.SIGINT, signal.SIGTERM)])

    def test_idle_limit_can_be_disabled(self):
        result = self.run_turn("idle", timeout=0.15, idle_timeout=0)
        self.assertEqual(result["status"], "timeout")

    def test_start_acknowledgement_obeys_deadlines_without_guessing_turn_id(self):
        for timeout, idle, expected in ((0.15, 0, "timeout"), (0, 0.15, "idle_timeout")):
            with self.subTest(status=expected):
                result = self.run_turn("stall_start", timeout=timeout, idle_timeout=idle)
                self.assertEqual(result["status"], expected)
                self.assertIsNone(result["turnId"])
                self.assertNotIn("turn/interrupt", [row.get("method") for row in self.records()])

    def test_approval_replies_checked_by_server(self):
        result = self.run_turn("approvals")
        self.assertTrue(result["ok"], result)
        responses = [row for row in self.records() if str(row.get("id")).startswith("server-")]
        self.assertEqual(len(responses), 7)
        self.assertEqual(responses[-1]["error"]["code"], -32601)
        self.assertEqual(self.logs.getvalue().count("declining non-interactive request"), 7)


class RolloutTests(OfflineCase):
    def setUp(self):
        super().setUp()
        self.path = self.sessions / "year" / "day" / "rollout-abc.jsonl"
        self.path.parent.mkdir(parents=True)
        self.path.touch()

    def wait(self, offset=0, timeout=2, idle=1, stream=False):
        return wait_rollout_completion("abc", offset, timeout, stream, idle)

    def test_missing_rollout_and_literal_identifier(self):
        self.assertEqual(find_rollout_file("abc"), str(self.path))
        self.assertIsNone(find_rollout_file("*"))
        self.assertIsNone(find_rollout_file("../abc"))
        self.path.unlink()
        self.assertEqual(self.wait()["status"], "no_rollout")

    def test_byte_offset_and_split_utf8_record(self):
        previous = '{"type":"event_msg","payload":{"type":"task_complete","message":"π"}}' + "\n"
        self.path.write_text(previous, encoding="utf-8")
        offset = self.path.stat().st_size
        event = {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "✓"}}
        data = (json.dumps(event, ensure_ascii=False) + "\n").encode()
        cut = data.index("✓".encode()) + 1
        with self.path.open("ab") as output:
            output.write(b"malformed\n" + data[:cut])

        def append_rest():
            time.sleep(0.15)
            with self.path.open("ab") as output:
                output.write(data[cut:])

        writer = threading.Thread(target=append_rest)
        writer.start()
        self.addCleanup(writer.join)
        with redirect_stdout(StringIO()) as stdout:
            result = self.wait(offset, stream=True)
        self.assertEqual(result["text"], "✓")
        self.assertEqual(stdout.getvalue(), "✓\n")

    def test_aborted_and_non_retry_error(self):
        for kind, status in (("turn_aborted", "aborted"), ("error", "error")):
            with self.subTest(kind=kind):
                row = {"type": "event_msg", "payload": {"type": kind, "message": "stopped"}}
                self.path.write_text(json.dumps(row) + "\n", encoding="utf-8")
                result = self.wait()
                self.assertEqual(result["status"], status)
                self.assertEqual(result["error"], "stopped")

    def test_malformed_payload_and_complete_final_record_without_newline(self):
        self.path.write_text(
            '{"type":"event_msg","payload":"bad"}\n'
            '{"type":"event_msg","payload":{"type":"task_complete"}}',
            encoding="utf-8",
        )
        self.assertEqual(self.wait()["status"], "completed")

    def test_idle_timeout(self):
        self.assertEqual(self.wait(idle=0.1, timeout=0)["status"], "idle_timeout")

    def test_total_timeout(self):
        self.assertEqual(self.wait(idle=0, timeout=0.1)["status"], "timeout")


if __name__ == "__main__":
    unittest.main()
