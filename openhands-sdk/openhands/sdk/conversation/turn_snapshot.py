"""Request a filesystem snapshot from the sandbox capture daemon."""

import json
import os
import socket
import threading
import time
from concurrent.futures import Future
from datetime import UTC, datetime
from typing import Any, Literal


SOCKET_ENV = "OH_TURN_SNAPSHOT_SOCKET"
TIMEOUT_ENV = "OH_TURN_SNAPSHOT_TIMEOUT"

SnapshotTrigger = Literal["idle", "message"]

PING_TIMEOUT_SECONDS = 1.0
PROBE_INTERVAL_SECONDS = 10.0

_UNAVAILABLE = (TimeoutError, ConnectionError, FileNotFoundError)


class _DaemonHealth:
    """Per-daemon circuit breaker shared by every conversation in the process."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.since: str | None = None
        self.cause = ""
        self.next_probe = 0.0
        self.probing = False

    def trip(self, cause: str) -> None:
        with self.lock:
            if self.since is None:
                self.since = datetime.now(UTC).isoformat(timespec="seconds")
                self.cause = cause
            self.next_probe = time.monotonic() + PROBE_INTERVAL_SECONDS

    def recover(self) -> None:
        with self.lock:
            self.since = None
            self.cause = ""

    def skipped(self) -> dict[str, Any]:
        return {
            "status": "skipped",
            "error": f"daemon unavailable since {self.since} ({self.cause})",
        }


_HEALTH: dict[str, _DaemonHealth] = {}
_HEALTH_LOCK = threading.Lock()


def _health_for(socket_path: str) -> _DaemonHealth:
    with _HEALTH_LOCK:
        return _HEALTH.setdefault(socket_path, _DaemonHealth())


class TurnSnapshotter:
    def __init__(self, socket_path: str, timeout: float):
        self.socket_path = socket_path
        self.timeout = timeout
        self._health = _health_for(socket_path)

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
        health = self._health
        skipped = self._gate()
        if skipped is not None:
            return skipped
        try:
            reply = self._exchange(
                {
                    "op": "capture",
                    "conversation_id": conversation_id,
                    "trigger": trigger,
                    "message_ids": message_ids,
                    "message": message,
                },
                self.timeout,
            )
        except _UNAVAILABLE as e:
            health.trip(f"{type(e).__name__}: {e}")
            return _error(e)
        except Exception as e:
            return _error(e)
        health.recover()
        return reply

    def _gate(self) -> dict[str, Any] | None:
        """Return a skipped reply while degraded, probing the daemon when due."""
        health = self._health
        with health.lock:
            if health.since is None:
                return None
            if health.probing or time.monotonic() < health.next_probe:
                return health.skipped()
            health.probing = True
        try:
            reply = self.ping(PING_TIMEOUT_SECONDS)
            alive = (
                reply.get("status") == "ok"
                and reply.get("busy_ms", 0) < self.timeout * 1000
            )
        finally:
            with health.lock:
                health.probing = False
                health.next_probe = time.monotonic() + PROBE_INTERVAL_SECONDS
        if not alive:
            with health.lock:
                return health.skipped()
        health.recover()
        return None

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
            return self._exchange(request, timeout)
        except Exception as e:
            return _error(e)

    def _exchange(self, request: dict[str, Any], timeout: float) -> dict[str, Any]:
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
        if not buf.strip():
            raise ValueError("empty reply")
        reply = json.loads(buf)
        if not isinstance(reply, dict):
            raise ValueError(f"reply is not an object: {reply!r}")
        return reply


def _error(e: Exception) -> dict[str, Any]:
    return {"status": "error", "error": f"{type(e).__name__}: {e}"}
