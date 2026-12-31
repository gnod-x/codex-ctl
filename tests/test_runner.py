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
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests import OfflineCase
from codex_ctl.rpc import AppServerClient
from codex_ctl.runner import (
    find_rollout_file,
    latest_thread_usage,
    run_rpc_turn,
    wait_rollout_completion,
)
from codex_ctl.tracker import TurnTracker, fail_safe_server_request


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
        self.assertEqual(result["retries"], 1)
        self.assertIn("ctx=100/4096, cached=75%, out=45, compacted=1", self.logs.getvalue())
        self.assertIn("retries=1", self.logs.getvalue())
        self.assertEqual(self.out.getvalue(), "")

    def test_active_stream_grace_rescues_reply_past_timeout(self):
        result = self.run_turn(
            "stream_grace", timeout=0.15, timeout_grace=0.5, idle_timeout=1, heartbeat=0,
        )
        self.assertTrue(result["ok"])
        self.assertEqual(result["status"], "completed")
        self.assertIn("extending up to 0.5s to finish reply", self.logs.getvalue())
        self.assertEqual(self.logs.getvalue().count("timeout reached during active stream"), 1)

    def test_zero_timeout_grace_disables_stream_extension(self):
        result = self.run_turn(
            "stream_stall", timeout=0.15, timeout_grace=0, idle_timeout=1, heartbeat=0,
        )
        self.assertEqual(result["status"], "timeout")
        self.assertNotIn("extending up to", self.logs.getvalue())

    def test_active_stream_grace_rejects_busy_stalled_and_expired_turns(self):
        cases = (
            ("busy", 0.2, 0.4),
            ("stream_stall", 0.15, 0.4),
            ("stream_new_command", 0.15, 0.4),
            ("stream_brief_command", 0.15, 0.4),
            ("stream_grace_expire", 0.15, 0.25),
        )
        for scenario, timeout, grace in cases:
            with self.subTest(scenario=scenario):
                result = self.run_turn(
                    scenario, timeout=timeout, timeout_grace=grace,
                    idle_timeout=1, heartbeat=0,
                )
                self.assertEqual(result["status"], "timeout")
                self.assertEqual(
                    self.params("turn/interrupt")["turnId"], "turn-test"
                )
                extension_logged = "extending up to" in self.logs.getvalue()
                self.assertEqual(extension_logged, scenario != "busy")
                if scenario == "stream_brief_command":
                    self.assertLess(result["elapsedSec"], 0.4)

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

    def test_completion_wins_over_both_timeout_races(self):
        for timeout, idle in ((0.2, 0), (0, 0.2)):
            result = self.run_turn("race", timeout=timeout, idle_timeout=idle)
            self.assertTrue(result["ok"])
            self.assertEqual(result["status"], "completed")
            self.assertEqual(result["text"], "Finished in time.")
            self.assertIsNone(result["error"])
            self.assertEqual(self.params("turn/interrupt")["turnId"], "turn-test")

    def test_stream_prints_final_item_without_delta(self):
        result = self.run_turn("final_without_delta", stream=True)
        self.assertTrue(result["ok"])
        self.assertEqual(self.out.getvalue(), "One step.\n\nAll done.\n")

    def test_compaction_turn_start_filters_late_legacy_event(self):
        tracker = TurnTracker(
            "thread-test", compact_only=True, quiet=True, ignore_turn_ids={"old-turn"}
        )
        tracker.on_notification("turn/started", {
            "threadId": "thread-test",
            "turn": {"id": "new-turn", "status": "inProgress", "items": []},
        })
        tracker.on_notification("thread/compacted", {
            "threadId": "thread-test", "turnId": "old-turn",
        })
        self.assertFalse(tracker.done.is_set())
        tracker.on_notification("thread/compacted", {
            "threadId": "thread-test", "turnId": "new-turn",
        })
        self.assertTrue(tracker.done.is_set())
        self.assertEqual(tracker.snapshot()["turn_id"], "new-turn")

    def test_pre_ack_has_no_independent_sixty_second_timeout(self):
        with patch("codex_ctl.runner.time") as clock:
            clock.monotonic.side_effect = [0, 61, 121, 122]
            result = self.run_turn("stall_start", timeout=120, idle_timeout=0, heartbeat=0)
        self.assertEqual(result["status"], "timeout")
        self.assertIn("120s", result["error"])
        self.assertEqual(result["elapsedSec"], 122)

    def test_rejected_start_returns_error_with_context(self):
        result = self.run_turn("reject_start")
        self.assertEqual(result["threadId"], "thread-test")
        self.assertIsNone(result["turnId"])
        self.assertFalse(result["ok"])
        self.assertIn("rejected turn/start", result["error"])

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

    def test_rollout_uses_mtime_and_handles_disappearance_and_missing_root(self):
        other = self.sessions / "a-abc.jsonl"
        other.touch()
        os.utime(self.path, ns=(100, 100))
        os.utime(other, ns=(200, 200))
        self.assertEqual(find_rollout_file("abc"), str(other))
        os.utime(other, ns=(100, 100))
        self.assertEqual(find_rollout_file("abc"), str(self.path))
        original = Path.stat

        def flaky_stat(path, **kwargs):
            if path == self.path:
                raise FileNotFoundError()
            return original(path, **kwargs)

        with patch.object(Path, "stat", flaky_stat):
            self.assertEqual(find_rollout_file("abc"), str(other))
        os.environ["CODEX_CTL_SESSIONS_ROOT"] = str(self.work / "missing")
        self.assertIsNone(find_rollout_file("abc"))

    def test_queue_heartbeat_and_quiet_and_appearance_deadline(self):
        self.path.unlink()
        for quiet in (False, True):
            with redirect_stderr(StringIO()) as logs:
                result = wait_rollout_completion(
                    "abc", 0, 0.25, False, idle_timeout=0, appear_timeout=1,
                    heartbeat=0.05, quiet=quiet,
                )
            self.assertEqual(result["status"], "timeout")
            self.assertEqual("heartbeat elapsed=" in logs.getvalue(), not quiet)
            self.assertLess(result["elapsedSec"], 1)

    def test_preexisting_rollout_truncation_and_replacement_fail(self):
        old_content = '{"type":"event_msg","payload":{"type":"task_complete"}}\n'
        self.path.write_text(old_content, encoding="utf-8")
        identity = (self.path.stat().st_dev, self.path.stat().st_ino)
        old_offset = self.path.stat().st_size
        result = wait_rollout_completion(
            "abc", old_offset, 0.15, False, 0, previous_path=str(self.path),
            previous_identity=identity,
        )
        self.assertEqual(result["status"], "timeout")
        self.path.write_text("", encoding="utf-8")
        result = wait_rollout_completion(
            "abc", old_offset, 0.2, False, 0, previous_path=str(self.path),
            previous_identity=identity,
        )
        self.assertEqual(result["status"], "error")
        self.assertIn("truncated", result["error"])
        self.path.write_text(old_content, encoding="utf-8")
        identity = (self.path.stat().st_dev, self.path.stat().st_ino)
        old_offset = self.path.stat().st_size
        old_path = self.path.with_suffix(".old")
        self.path.rename(old_path)
        self.path.touch()
        result = wait_rollout_completion(
            "abc", old_offset, 0.2, False, 0, previous_path=str(self.path),
            previous_identity=identity,
        )
        self.assertEqual(result["status"], "error")
        self.assertIn("replaced", result["error"])

    def test_wait_stays_on_pre_submission_path(self):
        self.path.write_text('{"type":"event_msg","payload":{"type":"task_complete"}}\n')
        identity = (self.path.stat().st_dev, self.path.stat().st_ino)
        historical = self.path.with_name("rollout-historical-abc.jsonl")
        historical.write_text('{"type":"event_msg","payload":{"type":"task_complete"}}\n')
        os.utime(historical, ns=(self.path.stat().st_mtime_ns + 1_000_000,) * 2)
        self.path.unlink()
        result = wait_rollout_completion(
            "abc", 0, 0.15, False, 0, previous_path=str(self.path), previous_identity=identity,
        )
        self.assertEqual(result["status"], "error")

    def test_both_usage_record_shapes_and_matching_stream_final(self):
        for row in (
            {"type": "token_usage_record", "payload": {"usage": {"outputTokens": 7}}},
            {"type": "event_msg", "payload": {"type": "token_usage_record", "outputTokens": 7}},
        ):
            records = [
                {"type": "response_item", "payload": {
                    "type": "message", "role": "assistant", "content": [{"type": "text", "text": "done"}],
                }},
                row,
                {"type": "event_msg", "payload": {"type": "task_complete", "last_agent_message": "done"}},
            ]
            self.path.write_text("\n".join(map(json.dumps, records)))
            with redirect_stdout(StringIO()) as out:
                result = self.wait(stream=True)
            self.assertEqual(result["usage"], {"outputTokens": 7})
            self.assertEqual(out.getvalue(), "done\n")

    def test_latest_thread_usage_reads_tail_and_falls_back_to_full_scan(self):
        rows = [
            {"type": "token_usage_record", "payload": {
                "usage": {"last": {"inputTokens": 500}, "modelContextWindow": 1000},
            }},
            {"type": "event_msg", "payload": {
                "type": "token_count",
                "info": {
                    "last_token_usage": {"input_tokens": 900},
                    "model_context_window": 1000,
                },
            }},
        ]
        self.path.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
        self.assertEqual(
            latest_thread_usage("abc"),
            {"last_token_usage": {"input_tokens": 900}, "model_context_window": 1000},
        )
        self.path.write_text(json.dumps(rows[0]) + "\n" + json.dumps({
            "type": "event_msg", "payload": {"type": "other", "data": "x" * 300_000},
        }) + "\n")
        self.assertEqual(
            latest_thread_usage("abc"),
            {"last": {"inputTokens": 500}, "modelContextWindow": 1000},
        )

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
