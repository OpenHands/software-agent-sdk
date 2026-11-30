"""Request a filesystem snapshot from the sandbox capture daemon."""

import json
import os
import socket
import threading
from concurrent.futures import Future
from typing import Any, Literal


SOCKET_ENV = "OH_TURN_SNAPSHOT_SOCKET"
TIMEOUT_ENV = "OH_TURN_SNAPSHOT_TIMEOUT"

SnapshotTrigger = Literal["idle", "message"]


class TurnSnapshotter:
    def __init__(self, socket_path: str, timeout: float):
        self.socket_path = socket_path
        self.timeout = timeout

    @classmethod
    def from_env(cls) -> "TurnSnapshotter | None":
        path = os.environ.get(SOCKET_ENV)
        if not path:
            return None
        return cls(path, float(os.environ.get(TIMEOUT_ENV, "30")))

    def capture(
        self,
        conversation_id: str,
        message_ids: list[str],
        message: str,
        trigger: SnapshotTrigger = "message",
    ) -> dict[str, Any]:
        return self._request(
            {
                "op": "capture",
                "conversation_id": conversation_id,
                "trigger": trigger,
                "message_ids": message_ids,
                "message": message,
            },
            self.timeout,
        )

    def start(
        self,
        conversation_id: str,
        message_ids: list[str],
        message: str,
        trigger: SnapshotTrigger = "message",
    ) -> Future[dict[str, Any]]:
        """Run :meth:`capture` on a daemon thread; the future never raises."""
        future: Future[dict[str, Any]] = Future()
        future.set_running_or_notify_cancel()
        threading.Thread(
            target=lambda: future.set_result(
                self.capture(conversation_id, message_ids, message, trigger)
            ),
            name="turn-snapshot",
            daemon=True,
        ).start()
        return future

    def flush(self, timeout: float) -> dict[str, Any]:
        return self._request({"op": "flush", "timeout": timeout}, timeout + 5)

    def ping(self, timeout: float = 1.0) -> dict[str, Any]:
        return self._request({"op": "ping"}, timeout)

    def _request(self, request: dict[str, Any], timeout: float) -> dict[str, Any]:
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(timeout)
                s.connect(self.socket_path)
                s.sendall(json.dumps(request).encode() + b"\n")
                buf = b""
                while not buf.endswith(b"\n"):
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
            reply = json.loads(buf or b"{}")
            if not isinstance(reply, dict):
                raise ValueError(f"reply is not an object: {reply!r}")
            return reply
        except Exception as e:
            return {"status": "error", "error": f"{type(e).__name__}: {e}"}
