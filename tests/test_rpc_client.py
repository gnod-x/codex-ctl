import os
import signal
import subprocess
import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import call, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tests import OfflineCase
from codex_ctl import __version__
from codex_ctl.rpc import AppServerClient, RpcError


class RpcTests(OfflineCase):
    def connect(self, **kwargs):
        client = self.enterContext(AppServerClient(**kwargs))
        self.assertEqual(client.initialize()["userAgent"], "offline-test")
        return client

    def test_handshake_and_notification(self):
        events = []
        client = self.connect(on_notification=lambda method, data: events.append((method, data)))
        client.request("test/notify")
        rows = self.records()
        self.assertEqual(rows[0]["argv"], ["app-server", "--stdio"])
        self.assertEqual(rows[1]["params"]["clientInfo"]["version"], __version__)
        self.assertEqual(rows[2]["method"], "initialized")
        self.assertNotIn("id", rows[2])
        self.assertEqual(events[0][0], "test/notice")
        self.assertEqual(events[0][1]["text"], "hello")

    def test_socket_proxy(self):
        self.connect(sock_path="local.sock")
        self.assertEqual(self.records()[0]["argv"], ["app-server", "proxy", "--sock", "local.sock"])

    def test_structured_rpc_error(self):
        with self.assertRaises(RpcError) as error:
            self.connect().request("missing")
        self.assertEqual(error.exception.code, -32601)
        self.assertEqual(error.exception.data, {"method": "missing"})

    def test_malformed_error_does_not_strand_waiter_or_reader(self):
        client = self.connect()
        with self.assertRaisesRegex(RpcError, "invalid reply"):
            client.request("test/malformed_error", timeout=1)
        self.assertEqual(client.request("test/notify"), {})

    def test_timeout_does_not_break_next_request(self):
        client = self.connect()
        with self.assertRaisesRegex(TimeoutError, "test/never"):
            client.request("test/never", timeout=0.05)
        self.assertEqual(client.request("test/notify"), {})
        self.assertFalse(client._pending)

    def test_reverse_order_replies(self):
        client = self.connect()
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = [pool.submit(client.request, "test/reverse", {"i": i}, 2) for i in range(2)]
            self.assertEqual([reply.result()["i"] for reply in replies], [0, 1])

    def test_eof_wakes_all_waiters_and_preserves_stderr_tail(self):
        ended = threading.Event()
        tails = []

        def eof(tail):
            tails.append(tail)
            ended.set()

        client = self.connect(on_eof=eof)
        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(client.request, "test/crash", timeout=4) for _ in range(2)]
            self.assertTrue(ended.wait(2))
            for future in futures:
                with self.assertRaisesRegex(RuntimeError, "EOF"):
                    future.result(timeout=0.5)
        self.assertEqual(tails, ["\n".join(f"crash {num}" for num in range(3, 28))])
        with self.assertRaisesRegex(RuntimeError, "EOF"):
            client.request("test/never")

    def test_deliberate_close_is_quiet_and_idempotent(self):
        tails = []
        client = self.connect(on_eof=tails.append)
        client.close()
        client.close()
        self.assertEqual(tails, [])
        with self.assertRaises(RuntimeError):
            client.request("test/notify")

    def test_late_request_after_stdin_close_does_not_discard_notifications(self):
        events = []
        client = self.connect(on_notification=lambda method, data: events.append(data["text"]))
        client.request("test/late")
        client.close()
        self.assertEqual(events, ["after close"])

    @unittest.skipUnless(os.name == "posix", "POSIX process groups")
    def test_close_escalates_for_group_and_falls_back_on_permission_error(self):
        for denied in (False, True):
            with self.subTest(denied=denied):
                client = self.connect()
                proc = client._proc
                expired = subprocess.TimeoutExpired("test-server", 0)
                with (
                    patch.object(proc, "wait", side_effect=[expired, expired, 0]),
                    patch.object(proc, "poll", return_value=None),
                    patch("os.killpg", side_effect=PermissionError if denied else None) as group,
                    patch.object(proc, "terminate") as terminate,
                    patch.object(proc, "kill") as kill,
                ):
                    client.close()
                proc.wait(timeout=2)
                self.assertEqual(group.call_args_list, [
                    call(proc.pid, signal.SIGTERM), call(proc.pid, signal.SIGKILL),
                ])
                self.assertEqual(terminate.called, denied)
                self.assertEqual(kill.called, denied)

    @unittest.skipUnless(os.name == "posix", "POSIX process groups")
    def test_close_interrupt_force_kills_exited_leader_group_and_child(self):
        client = self.connect()
        proc = client._proc
        with (
            patch.object(client, "_shutdown", side_effect=KeyboardInterrupt("signal")),
            patch.object(client, "_stop_process") as stop_group,
            patch.object(proc, "kill") as kill,
            patch.object(proc, "wait", return_value=0),
            patch.object(client, "_join_readers", return_value=True),
        ):
            with self.assertRaises(KeyboardInterrupt):
                client.close()
        stop_group.assert_called_once_with(force=True)
        kill.assert_called_once()

    @unittest.skipUnless(os.name == "posix", "POSIX process groups")
    def test_group_escalation_runs_after_leader_exit(self):
        client = self.connect()
        with (
            patch.object(client._proc, "poll", return_value=0),
            patch("os.killpg") as kill_group,
        ):
            client._stop_process(force=True)
        kill_group.assert_called_once_with(client._proc.pid, signal.SIGKILL)

    def test_broken_or_missing_interactive_handler_sends_error(self):
        def broken(*args):
            raise ValueError("test handler")

        client = self.connect(on_server_request=broken)
        response = client.request("test/request")
        self.assertEqual(response["id"], 0)
        self.assertEqual(response["error"]["code"], -32000)
        client.on_server_request = None
        self.assertEqual(client.request("test/request")["error"]["code"], -32601)


if __name__ == "__main__":
    unittest.main()
