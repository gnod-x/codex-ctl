"""Line-delimited JSON-RPC over a local Codex subprocess."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import threading
from collections import deque
from collections.abc import Callable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager, suppress
from typing import Any

from . import __version__, config

Json = dict[str, Any]
Notification = Callable[[str, Json], None]
ServerRequest = Callable[[Any, str, Json], Json | None]


class RpcError(RuntimeError):
    def __init__(self, code: int | None, message: str, data: Any = None) -> None:
        super().__init__(f"RPC error ({code}): {message}")
        self.code = code
        self.data = data


class AppServerClient:
    """One reader dispatches replies, notifications and server requests in wire order.

    Callbacks run on the reader thread and must not make blocking RPC calls.
    """

    def __init__(
        self,
        sock_path: str | None = None,
        on_notification: Notification | None = None,
        on_server_request: ServerRequest | None = None,
        on_eof: Callable[[str], None] | None = None,
        *,
        codex_bin: str | None = None,
    ) -> None:
        self.on_notification = on_notification
        self.on_server_request = on_server_request
        self.on_eof = on_eof
        self._lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._next_id = 1
        self._pending: dict[int, Future[Any]] = {}
        self._closed = False
        self._eof = False
        self._stderr: deque[str] = deque(maxlen=25)

        transport = ["proxy", "--sock", sock_path] if sock_path else ["--stdio"]
        self._proc = subprocess.Popen(
            [codex_bin or config.codex_bin(), "app-server", *transport],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            # Let the controller forward terminal signals as turn/interrupt.
            start_new_session=os.name == "posix",
        )
        self._stderr_thread = threading.Thread(target=self._drain_stderr, daemon=True)
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._stderr_thread.start()
        self._reader.start()

    def _drain_stderr(self) -> None:
        assert self._proc.stderr is not None
        with self._proc.stderr as stderr:
            for line in stderr:
                if line.strip():
                    with self._lock:
                        self._stderr.append(line.strip()[-1000:])

    def _write(self, message: Json) -> None:
        line = json.dumps(message, ensure_ascii=False, allow_nan=False) + "\n"
        with self._write_lock:
            stdin = self._proc.stdin
            if stdin is None or stdin.closed:
                raise RuntimeError("app-server stdin is closed")
            stdin.write(line)
            stdin.flush()

    def _handle_request(self, request_id: Any, method: str, params: Json) -> None:
        reply: Json = {"jsonrpc": "2.0", "id": request_id}
        try:
            handler = self.on_server_request
            result = handler(request_id, method, params) if handler else None
            if result is None:
                reply["error"] = {
                    "code": -32601,
                    "message": f"Unsupported non-interactive request: {method}",
                }
            else:
                reply["result"] = result
        except Exception as exc:
            reply["error"] = {"code": -32000, "message": str(exc)}
        # A late request can race stdin shutdown. Keep draining notifications.
        with suppress(OSError, RuntimeError):
            self._write(reply)

    def _dispatch(self, message: Json) -> None:
        if "id" in message and ("result" in message or "error" in message):
            with self._lock:
                future = self._pending.pop(message["id"], None)
            if future is None or not future.set_running_or_notify_cancel():
                return
            if "error" in message:
                error = message["error"]
                if not isinstance(error, dict):
                    error = {"message": str(error)}
                future.set_exception(
                    RpcError(
                        error.get("code"), error.get("message", "unknown error"), error.get("data")
                    )
                )
            else:
                future.set_result(message["result"])
        elif isinstance(method := message.get("method"), str):
            params = message.get("params") or {}
            if "id" in message:
                self._handle_request(message["id"], method, params)
            elif self.on_notification:
                self.on_notification(method, params)

    def _read_loop(self) -> None:
        assert self._proc.stdout is not None
        try:
            with self._proc.stdout as stdout:
                for line in stdout:
                    try:
                        message = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(message, dict):
                        self._dispatch(message)
        except Exception as exc:
            # A failed callback must not leave callers blocked on a dead reader.
            with self._lock:
                self._stderr.append(f"RPC reader stopped: {exc}")
        finally:
            with self._lock:
                self._eof = True
                pending, self._pending = self._pending, {}
                callback = None if self._closed else self.on_eof
                tail = "\n".join(self._stderr)
            detail = f": {tail}" if tail else ""
            for future in pending.values():
                if future.set_running_or_notify_cancel():
                    future.set_exception(RuntimeError(f"app-server stdout EOF{detail}"))
            if callback:
                self._stderr_thread.join(timeout=0.1)
                with self._lock:
                    tail = "\n".join(self._stderr)
                callback(tail)

    @contextmanager
    def pending_request(self, method: str, params: Json | None = None) -> Iterator[Future[Any]]:
        """Send once and unregister on exit, including when a caller stops waiting."""
        future: Future[Any] = Future()
        with self._lock:
            if self._closed or self._eof:
                raise RuntimeError(f"app-server is closed (EOF) while calling {method}")
            request_id = self._next_id
            self._next_id += 1
            self._pending[request_id] = future

        message: Json = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        try:
            self._write(message)
            yield future
        finally:
            with self._lock:
                self._pending.pop(request_id, None)

    def request(self, method: str, params: Json | None = None, timeout: float = 30.0) -> Any:
        with self.pending_request(method, params) as future:
            try:
                return future.result(timeout=timeout)
            except TimeoutError as exc:
                raise TimeoutError(f"RPC {method} timed out after {timeout}s") from exc

    def notify(self, method: str, params: Json | None = None) -> None:
        message: Json = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            message["params"] = params
        self._write(message)

    def initialize(self) -> Json:
        info = {"name": "codex-ctl", "title": "codex-ctl", "version": __version__}
        result = self.request("initialize", {"clientInfo": info}, timeout=15)
        self.notify("initialized")
        return result

    def _stop_process(self, *, force: bool) -> None:
        if os.name == "posix":
            # The session leader can exit while descendants still own our pipes.
            with suppress(OSError):
                os.killpg(self._proc.pid, signal.SIGKILL if force else signal.SIGTERM)
                return
        with suppress(OSError):
            if force:
                self._proc.kill()
            else:
                self._proc.terminate()

    def _join_readers(self, timeout: float) -> bool:
        self._reader.join(timeout=timeout)
        self._stderr_thread.join(timeout=timeout)
        return not (self._reader.is_alive() or self._stderr_thread.is_alive())

    def _shutdown(self) -> None:
        with self._write_lock, suppress(OSError):
            if self._proc.stdin:
                self._proc.stdin.close()
        try:
            self._proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            self._stop_process(force=False)
            try:
                self._proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self._stop_process(force=True)
                self._proc.wait(timeout=2)
        if not self._join_readers(0.25) and os.name == "posix":
            self._stop_process(force=False)
            if not self._join_readers(0.5):
                self._stop_process(force=True)
                self._join_readers(1)

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
        try:
            self._shutdown()
        except BaseException:
            # A signal can interrupt the graceful wait. Reap the child and
            # close inherited pipes before propagating the original exception.
            self._stop_process(force=True)
            with suppress(OSError):
                self._proc.kill()
            with suppress(OSError, subprocess.TimeoutExpired):
                self._proc.wait(timeout=2)
            self._join_readers(1)
            raise

    def __enter__(self) -> AppServerClient:
        return self

    def __exit__(self, *_: Any) -> None:
        self.close()
