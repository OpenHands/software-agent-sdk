import asyncio
import contextlib
import json
import math
import os
import socket
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future, wait
from queue import Full, Queue
from typing import TypedDict

from openhands.sdk.logger import get_logger


logger = get_logger(__name__)
SOCKET_ENV = "OH_TURN_SNAPSHOT_SOCKET"
TIMEOUT_ENV = "OH_TURN_SNAPSHOT_TIMEOUT"
GATE_MS_ENV = "OH_TURN_SNAPSHOT_GATE_MS"
MAX_CAPTURE_SECONDS = 2.0
MAX_GATE_MS = 50
RETRY_SECONDS = 10.0
MAX_REPLY_SIZE = 4096
_WORKERS = threading.BoundedSemaphore(4)
_DAEMONS: dict[str, "_Daemon"] = {}
_DAEMONS_LOCK = threading.Lock()
_STATUSES = {"pending", "partial", "skipped", "error"}


class CaptureResult(TypedDict):
    capture_id: str
    status: str
    reason: str


_ResultCallback = Callable[[CaptureResult], None]
_METADATA: Queue[tuple[_ResultCallback, CaptureResult]] = Queue(maxsize=64)
_METADATA_LOCK = threading.Lock()
_metadata_started = False


def _write_metadata() -> None:
    while True:
        callback, result = _METADATA.get()
        try:
            callback(result)
        except Exception:
            logger.debug("Could not record turn snapshot", exc_info=True)
        finally:
            _METADATA.task_done()
            del callback, result


def _ensure_metadata_writer() -> None:
    global _metadata_started
    if _metadata_started:
        return
    with _METADATA_LOCK:
        if not _metadata_started:
            threading.Thread(
                target=_write_metadata, name="turn-snapshot-metadata", daemon=True
            ).start()
            _metadata_started = True


def _submit_metadata(callback: _ResultCallback, result: CaptureResult) -> None:
    try:
        _METADATA.put_nowait((callback, result))
    except Full:
        pass


class _Daemon:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.active = False
        self.retry_at = 0.0


class TurnCapture:
    def __init__(
        self,
        capture_id: str,
        timeout: float,
        daemon: _Daemon,
        recovering: bool,
        on_result: _ResultCallback,
        *,
        gated: bool,
    ) -> None:
        self.id = capture_id
        self.gated = gated
        self.deadline = time.monotonic() + timeout
        self._gate_deadline: float | None = None
        self._daemon = daemon
        self._recovering = recovering
        self._on_result = on_result
        self._lock = threading.Lock()
        self._done: Future[None] = Future()
        self._socket: socket.socket | None = None

    @property
    def pending(self) -> bool:
        return not self._done.done()

    def _time_left(self) -> float:
        remaining = (self._gate_deadline or self.deadline) - time.monotonic()
        if remaining <= 0 or self._done.done():
            raise TimeoutError("capture deadline exceeded")
        return remaining

    def _gate_budget(self) -> float:
        with self._lock:
            now = time.monotonic()
            budget = 0 if self._recovering else MAX_GATE_MS / 1000
            self._gate_deadline = min(self.deadline, now + budget)
            return max(0, self._gate_deadline - now)

    def wait_before_mutation(self) -> None:
        if self.gated and self.pending:
            wait([self._done], timeout=self._gate_budget())
            self.abandon("mutation gate expired")

    async def await_before_mutation(self) -> None:
        if not self.gated or not self.pending:
            return
        try:
            budget = self._gate_budget()
            if budget > 0:
                await asyncio.wait([asyncio.wrap_future(self._done)], timeout=budget)
        finally:
            self.abandon("mutation gate expired")

    def abandon(self, reason: str) -> None:
        with self._lock:
            if self._done.done():
                return
            self._degrade()
            self._done.set_result(None)
            connection = self._socket
        if connection is not None:
            with contextlib.suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
        self._record("skipped", reason)

    def _record(self, status: str, reason: str) -> None:
        _submit_metadata(
            self._on_result, {"capture_id": self.id, "status": status, "reason": reason}
        )

    def _degrade(self) -> None:
        with self._daemon.lock:
            self._daemon.retry_at = time.monotonic() + RETRY_SECONDS

    def _settle(self, status: str, reason: str) -> None:
        with self._lock:
            if self._done.done():
                return
            now = time.monotonic()
            in_time = now < (self._gate_deadline or self.deadline)
            if status in {"pending", "partial"} and in_time:
                with self._daemon.lock:
                    self._daemon.retry_at = 0
            else:
                self._degrade()
            self._done.set_result(None)
        if not in_time:
            if now >= self.deadline:
                status, reason = "error", "capture deadline exceeded"
            else:
                status, reason = "skipped", "mutation gate expired"
        elif not self.gated and status == "pending":
            status = "partial"
            reason = reason or "background capture of live workspace"
        self._record(status, reason)

    def _exchange(self, socket_path: str, conversation_id: str) -> CaptureResult:
        request = {
            "op": "capture",
            "conversation_id": conversation_id,
            "capture_id": self.id,
        }
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
            try:
                with self._lock:
                    self._time_left()
                    self._socket = connection
                connection.settimeout(self._time_left())
                connection.connect(socket_path)
                connection.settimeout(self._time_left())
                connection.sendall(json.dumps(request).encode() + b"\n")
                buf = bytearray()
                while b"\n" not in buf:
                    connection.settimeout(self._time_left())
                    chunk = connection.recv(MAX_REPLY_SIZE - len(buf))
                    if not chunk:
                        raise ValueError("incomplete capture reply")
                    buf.extend(chunk)
                self._time_left()
            finally:
                with self._lock:
                    self._socket = None
        reply = json.loads(buf)
        if not isinstance(reply, dict) or reply.get("capture_id") != self.id:
            raise ValueError("unexpected capture reply")
        status = reply.get("status")
        reason = reply.get("reason", "")
        if not isinstance(status, str) or status not in _STATUSES:
            raise ValueError("invalid capture status")
        if not isinstance(reason, str):
            raise ValueError("invalid capture reason")
        return {"capture_id": self.id, "status": status, "reason": reason}


class TurnSnapshotter:
    def __init__(
        self,
        socket_path: str,
        timeout: float = MAX_CAPTURE_SECONDS,
        *,
        gated: bool = True,
    ) -> None:
        self.socket_path = socket_path
        self.timeout = min(timeout, MAX_CAPTURE_SECONDS)
        self.gated = gated
        with _DAEMONS_LOCK:
            self._daemon = _DAEMONS.setdefault(socket_path, _Daemon())
        with contextlib.suppress(Exception):
            _ensure_metadata_writer()

    @property
    def gate_ms(self) -> int:
        return MAX_GATE_MS if self.gated else 0

    @classmethod
    def from_env(cls) -> "TurnSnapshotter | None":
        path = os.environ.get(SOCKET_ENV)
        if not path or not hasattr(socket, "AF_UNIX"):
            return None
        try:
            timeout = float(os.environ.get(TIMEOUT_ENV, str(MAX_CAPTURE_SECONDS)))
            gate_ms = int(os.environ.get(GATE_MS_ENV, str(MAX_GATE_MS)))
            if (
                not math.isfinite(timeout)
                or timeout <= 0
                or gate_ms not in {0, MAX_GATE_MS}
            ):
                return None
            return cls(path, timeout, gated=bool(gate_ms))
        except (ValueError, OSError):
            return None

    def start(
        self, conversation_id: str, on_result: _ResultCallback
    ) -> TurnCapture | None:
        capture_id = uuid.uuid4().hex
        daemon = self._daemon
        with daemon.lock:
            recovering = daemon.retry_at != 0
            if daemon.active:
                reason = "capture already in flight"
            elif time.monotonic() < daemon.retry_at:
                reason = "capture daemon cooling down"
            elif not _WORKERS.acquire(blocking=False):
                reason = "capture worker capacity reached"
            else:
                reason = ""
                daemon.active = True
        if reason:
            _submit_metadata(
                on_result,
                {"capture_id": capture_id, "status": "skipped", "reason": reason},
            )
            return None

        try:
            capture = TurnCapture(
                capture_id,
                self.timeout,
                daemon,
                recovering,
                on_result,
                gated=self.gated,
            )
            threading.Thread(
                target=self._capture,
                args=(capture, conversation_id),
                name="turn-snapshot",
                daemon=True,
            ).start()
            return capture
        except Exception:
            with daemon.lock:
                daemon.active = False
                daemon.retry_at = time.monotonic() + RETRY_SECONDS
            _WORKERS.release()
            _submit_metadata(
                on_result,
                {
                    "capture_id": capture_id,
                    "status": "error",
                    "reason": "capture worker unavailable",
                },
            )
            return None

    def _capture(self, capture: TurnCapture, conversation_id: str) -> None:
        try:
            try:
                result = capture._exchange(self.socket_path, conversation_id)
            except Exception:
                capture._settle("error", "capture request failed")
            else:
                capture._settle(result["status"], result["reason"])
        finally:
            capture.abandon("capture worker interrupted")
            with self._daemon.lock:
                self._daemon.active = False
            _WORKERS.release()
