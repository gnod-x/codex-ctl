import sys
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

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
        self.assertEqual(tails, ["\n".join(f"crash {num}" for num in range(3, 8))])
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
