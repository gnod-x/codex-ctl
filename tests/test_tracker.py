from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from pathlib import Path
import sys
import time
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests import OfflineCase
from codex_ctl.tracker import (
    TurnTracker,
    fail_safe_server_request,
    format_token_usage,
    make_turn_tracker,
)


class TrackerTests(OfflineCase):
    def setUp(self):
        super().setUp()
        self.out = self.enterContext(redirect_stdout(StringIO()))
        self.logs = self.enterContext(redirect_stderr(StringIO()))
        self.tracker = make_turn_tracker("target", stream=True)
        self.tracker.bind_turn("current")

    def notify(self, method, **data):
        self.tracker.on_notification(method, {"threadId": "target", **data})

    def item(self, kind, identifier="item", *, started=False, **fields):
        name = "item/started" if started else "item/completed"
        self.notify(name, item={"type": kind, "id": identifier, **fields})

    def test_item_boundaries_are_the_same_in_stream_and_fallback(self):
        for key, chunk in (("a", "one"), ("a", "!"), ("b", ""), ("b", "two"), ("c", "three")):
            self.notify("item/agentMessage/delta", itemId=key, delta=chunk)
        self.assertEqual(self.out.getvalue(), "one!\n\ntwo\n\nthree")
        self.assertEqual(self.tracker.snapshot()["delta_text"], self.out.getvalue())

    def test_target_deltas_and_retry_notifications_are_counted(self):
        self.notify("item/agentMessage/delta", itemId="message", delta="reply")
        self.notify("error", turnId="other", error={"message": "unrelated"}, willRetry=True)
        self.notify("error", error={"message": "retrying"}, willRetry=True)
        state = self.tracker.snapshot()
        self.assertIsNotNone(state["last_delta_at"])
        self.assertEqual(state["retries"], 1)

    def test_final_answer_wins_over_commentary(self):
        self.item("agentMessage", phase="commentary", text="working")
        self.item("agentMessage", phase="final_answer", text="answer")
        self.item("agentMessage", phase="commentary", text="afterthought")
        self.item("agentMessage", phase="final_answer", text="   ")
        self.assertEqual(self.tracker.snapshot()["final_text"], "answer")

    def test_command_duration_single_line_and_cleanup(self):
        self.item("commandExecution", started=True, command=" echo  \n ready\t")
        self.tracker.progress(time.monotonic() + 2, 2, 1)
        self.item("commandExecution", durationMs=1300, exitCode=1)
        state = self.tracker.snapshot()
        self.assertEqual(state["active_cmds"], {})
        self.assertEqual(state["cmd_started"], {})
        logs = self.logs.getvalue()
        self.assertIn("cmd(start): echo ready", logs)
        self.assertIn("active_cmd=echo ready", logs)
        self.assertIn("cmd(exit=1, 1.3s): echo ready", logs)
        self.assertEqual(len(logs.splitlines()), 3)

    def test_concurrent_commands_keep_independent_state(self):
        def command(index):
            self.item("commandExecution", str(index), started=True, cmd=f"echo {index}")
            self.item("commandExecution", str(index), exitCode=0)

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(command, range(50)))
        self.assertFalse(self.tracker.snapshot()["active_cmds"])
        self.assertFalse(self.tracker.snapshot()["cmd_started"])
        self.assertEqual(self.logs.getvalue().count("cmd(exit=0"), 50)

    def test_compaction_dedupes_both_orders_and_repeated_items(self):
        self.notify("thread/compacted")
        self.notify("thread/compacted")
        self.item("contextCompaction", "a")
        self.item("contextCompaction", "a")
        self.item("contextCompaction", "b")
        self.notify("thread/compacted")
        self.assertEqual(self.tracker.snapshot()["compacted_count"], 2)
        self.assertEqual(self.logs.getvalue().count("compaction:"), 2)

    def test_anonymous_compactions_count_again_after_real_progress(self):
        for kind in ("agentMessage", "commandExecution", "fileChange"):
            self.notify("thread/compacted")
            self.notify("thread/compacted")
            self.item(kind)
        self.item("contextCompaction", "one")
        self.notify("thread/compacted")
        self.notify("thread/compacted")
        self.notify("item/agentMessage/delta", itemId="progress", delta="work")
        self.notify("thread/compacted")
        self.item("contextCompaction", "two")
        self.assertEqual(self.tracker.snapshot()["compacted_count"], 5)

    def test_compaction_pairing_across_progress_all_orders(self):
        traces = (
            ["n", "n", "a", "a", "b", "n"],
            ["n", "p", "n", "a", "b"],
            ["a", "n", "p", "b", "n"],
        )
        for trace in traces:
            with self.subTest(trace=trace):
                tracker = TurnTracker("target")
                tracker.bind_turn("current")
                for event in trace:
                    if event == "n":
                        tracker.on_notification("thread/compacted", {"threadId": "target"})
                    elif event == "p":
                        tracker.on_notification("item/agentMessage/delta", {
                            "threadId": "target", "itemId": "progress", "delta": "work",
                        })
                    else:
                        tracker.on_notification("item/completed", {
                            "threadId": "target", "item": {
                                "type": "contextCompaction", "id": event,
                            },
                        })
                self.assertEqual(tracker.snapshot()["compacted_count"], 2)

    def test_file_change_duplicate_is_counted_once(self):
        params = {"threadId": "target", "item": {
            "id": "file-change", "type": "fileChange", "status": "completed",
            "changes": [{"path": "example"}],
        }}
        self.tracker.on_notification("item/completed", params)
        self.tracker.on_notification("item/completed", params)
        self.assertEqual(self.tracker.snapshot()["files_changed"], 1)

    def test_compaction_binds_new_turn_before_stale_anonymous_notification(self):
        tracker = TurnTracker("target", compact_only=True, ignore_turn_ids={"historical"})
        tracker.on_notification("turn/started", {
            "threadId": "target",
            "turn": {"id": "new-turn", "status": "inProgress", "items": []},
        })
        self.assertEqual(tracker.snapshot()["turn_id"], "new-turn")
        tracker.on_notification("thread/compacted", {
            "threadId": "target", "turnId": "historical",
        })
        self.assertFalse(tracker.done.is_set())
        tracker.on_notification("thread/compacted", {
            "threadId": "target", "turnId": "new-turn",
        })
        self.assertTrue(tracker.done.is_set())
        self.assertEqual(tracker.snapshot()["status"], "compacted")
        self.assertEqual(tracker.snapshot()["compacted_count"], 1)

    def test_tools_heartbeat_and_completion(self):
        self.item("mcpToolCall", "a", started=True, server="docs", tool="lookup")
        self.item("collabAgentToolCall", "b", started=True, tool="wait")
        self.tracker.progress(time.monotonic() + 2, 2, 1)
        self.assertIn("active_tool=docs/lookup, wait", self.logs.getvalue())
        self.item("mcpToolCall", "a", status="failed")
        self.item("collabAgentToolCall", "b")
        self.assertIn("mcpToolCall(failed): docs/lookup", self.logs.getvalue())
        self.assertEqual(self.tracker.snapshot()["active_tools"], {})

    def test_failed_items_and_review_context(self):
        self.item("commandExecution", status="declined", command="test", exitCode=None)
        self.item("commandExecution", status="failed", command="test", exitCode=4)
        self.item("fileChange", changes=[{}, {}], status="failed")
        self.item("fileChange", changes=[{}], status="completed")
        self.assertEqual(self.tracker.snapshot()["files_changed"], 1)
        for action in ({"argv": ["echo", "example"]}, {"host": "example.org"}):
            self.notify("item/autoApprovalReview/completed", review={"status": "denied"}, action=action)
        for marker in ("cmd(status=declined", "cmd(exit=4", "fileChange(status=failed): 2",
                       "action=echo example", "action=example.org"):
            self.assertIn(marker, self.logs.getvalue())

    def test_review_output_overrides_commentary_but_yields_to_final_answer(self):
        self.item("agentMessage", text="progress")
        self.item("exitedReviewMode", review="review result")
        self.item("agentMessage", phase="commentary", text="more progress")
        self.assertEqual(self.tracker.snapshot()["final_text"], "review result")
        self.item("agentMessage", phase="final_answer", text="answer")
        self.item("exitedReviewMode", review="ignored")
        self.assertEqual(self.tracker.snapshot()["final_text"], "answer")

    def test_review_reason_is_short_and_approved_is_silent(self):
        self.notify("item/autoApprovalReview/completed", review={"status": "approved"})
        self.notify(
            "item/autoApprovalReview/completed",
            autoApprovalReview={"status": "denied", "rationale": "too\nlong " + "x" * 300},
        )
        text = self.logs.getvalue()
        self.assertIn("autoReview(denied): too long", text)
        self.assertTrue(text.endswith("...\n"))
        self.assertEqual(len(text.splitlines()), 1)

    def test_error_uses_outer_retry_flag_and_success_clears_error(self):
        self.notify("error", willRetry=True, error={"message": "retry", "willRetry": False})
        self.assertIsNone(self.tracker.snapshot()["error"])
        self.notify("error", error={"message": "hard error", "willRetry": True})
        self.assertEqual(self.tracker.snapshot()["error"], "hard error")
        self.notify("turn/completed", turn={"status": "completed"})
        self.tracker.on_eof("late close")
        self.assertTrue(self.tracker.done.is_set())
        self.assertIsNone(self.tracker.snapshot()["error"])
        self.assertEqual(self.tracker.snapshot()["status"], "completed")

    def test_failed_completion_includes_server_message(self):
        self.notify("turn/completed", turn={"status": "failed", "error": {"message": "failed!"}})
        self.assertEqual(self.tracker.snapshot()["error"], "failed!")

    def test_activity_is_specific_to_thread_and_completion_to_turn(self):
        previous = self.tracker.snapshot()["last_activity"]
        self.notify("turn/completed", threadId="other", turn={"id": "current"})
        self.tracker.on_notification("global/notice", {})
        self.assertEqual(self.tracker.snapshot()["last_activity"], previous)
        self.notify("unrecognized/notice")
        self.assertGreater(self.tracker.snapshot()["last_activity"], previous)
        self.notify("turn/completed", turn={"id": "unrelated"})
        self.assertFalse(self.tracker.done.is_set())

    def test_deferred_completion_wins_over_eof(self):
        tracker = TurnTracker("a", defer_until_bound=True)
        tracker.on_notification("turn/completed", {"threadId": "a", "turn": {"id": "b"}})
        tracker.on_eof("already done")
        tracker.bind_turn("b")
        self.assertEqual(tracker.snapshot()["status"], "completed")

    def test_nested_and_flat_usage(self):
        nested = {
            "last": {"inputTokens": 20, "cachedInputTokens": 10, "outputTokens": 1},
            "total": {"outputTokens": 80},
            "modelContextWindow": 2000,
        }
        self.assertEqual(format_token_usage(nested), "ctx=20/2000, cached=50%, out=80")
        flat = {"input_tokens": 0, "cached_input_tokens": 0, "output_tokens": 7}
        self.assertEqual(format_token_usage(flat), "ctx=0, cached=0%, out=7")
        self.assertEqual(format_token_usage({"inputTokens": 20, "outputTokens": 5}), "ctx=20, out=5")
        self.assertEqual(format_token_usage(None), "")

    def test_usage_snapshots_are_isolated_from_mutation(self):
        usage = {"last": {"inputTokens": 100}, "total": {"outputTokens": 5}}
        self.notify("thread/tokenUsage/updated", tokenUsage=usage)
        usage["last"]["inputTokens"] = 0
        self.tracker.snapshot()["usage"]["total"]["outputTokens"] = 0
        self.assertEqual(format_token_usage(self.tracker.snapshot()["usage"]), "ctx=100, out=5")

    def test_declines_only_known_requests(self):
        for method in ("item/commandExecution/requestApproval", "item/fileChange/requestApproval"):
            self.assertEqual(fail_safe_server_request(1, method, {}), {"decision": "decline"})
        for method in ("applyPatchApproval", "execCommandApproval"):
            denial = fail_safe_server_request(2, method, {})
            self.assertTrue(denial["decision"]["denied"]["rejection"])
        self.assertEqual(
            fail_safe_server_request(3, "item/permissions/requestApproval", {}), {"permissions": {}}
        )
        self.assertEqual(
            fail_safe_server_request(4, "mcpServer/elicitation/request", {}), {"action": "decline"}
        )
        self.assertIsNone(fail_safe_server_request(5, "unknown", {}))


if __name__ == "__main__":
    unittest.main()
