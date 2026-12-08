import contextlib
import json
import math
import os
import socket
import threading
import time
import uuid
from collections.abc import Callable
from queue import Full, Queue
from typing import NotRequired, TypedDict

from pydantic import TypeAdapter

from openhands.sdk.event.turn_pickup import TurnPickupReceipt, TurnPickupStatus
from openhands.sdk.logger import get_logger


logger = get_logger(__name__)
SOCKET_ENV = "OH_TURN_PICKUP_SOCKET"
TIMEOUT_ENV = "OH_TURN_PICKUP_TIMEOUT"
MAX_HOOK_SECONDS = 2.0
RETRY_SECONDS = 10.0
MAX_REPLY_SIZE = 4096
_WORKERS = threading.BoundedSemaphore(4)
_ENDPOINTS: dict[str, "_Endpoint"] = {}
_ENDPOINTS_LOCK = threading.Lock()
_RECEIPT_ADAPTER = TypeAdapter(TurnPickupReceipt)


class PickupResult(TypedDict):
    pickup_id: str
    status: TurnPickupStatus
    reason: NotRequired[str]
    receipt: NotRequired[TurnPickupReceipt]


class _PickupRequest(TypedDict):
    op: str
    conversation_id: str
    pickup_id: str
    message_ids: list[str]
    pickup_realtime_ns: int


_ResultCallback = Callable[[PickupResult], None]
_METADATA: Queue[tuple[_ResultCallback, PickupResult]] = Queue(maxsize=64)
_METADATA_LOCK = threading.Lock()
_metadata_started = False
_dropped_metadata = 0


def _write_metadata() -> None:
    global _dropped_metadata
    while True:
        callback, result = _METADATA.get()
        with _METADATA_LOCK:
            dropped, _dropped_metadata = _dropped_metadata, 0
        if dropped:
            logger.warning("Turn pickup metadata queue dropped %d receipts", dropped)
        try:
            callback(result)
        except Exception:
            logger.warning("Could not record turn pickup", exc_info=True)
        finally:
            _METADATA.task_done()
            del callback, result


def _ensure_metadata_writer() -> None:
    global _metadata_started
    with _METADATA_LOCK:
        if not _metadata_started:
            threading.Thread(
                target=_write_metadata, name="turn-pickup-metadata", daemon=True
            ).start()
            _metadata_started = True


def _submit_metadata(callback: _ResultCallback, result: PickupResult) -> None:
    global _dropped_metadata
    try:
        _METADATA.put_nowait((callback, result))
    except Full:
        with _METADATA_LOCK:
            _dropped_metadata += 1


class _Endpoint:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.active = False
        self.retry_at = 0.0


class TurnPickup:
    def __init__(
        self,
        pickup_id: str,
        timeout: float,
        endpoint: _Endpoint,
        on_result: _ResultCallback,
    ) -> None:
        self.id = pickup_id
        self.deadline = time.monotonic() + timeout
        self._endpoint = endpoint
        self._on_result = on_result
        self._lock = threading.Lock()
        self._finished = False
        self._socket: socket.socket | None = None

    def _time_left(self) -> float:
        remaining = self.deadline - time.monotonic()
        if remaining <= 0 or self._finished:
            raise TimeoutError("hook deadline exceeded")
        return remaining

    def abandon(self, reason: str) -> None:
        with self._lock:
            if self._finished:
                return
            self._finished = True
            connection = self._socket
        if connection is not None:
            with contextlib.suppress(OSError):
                connection.shutdown(socket.SHUT_RDWR)
        self._record("skipped", reason)

    def _record(
        self,
        status: TurnPickupStatus,
        reason: str | None = None,
        *,
        receipt: TurnPickupReceipt | None = None,
    ) -> None:
        result: PickupResult = {
            "pickup_id": self.id,
            "status": status,
        }
        if reason is not None:
            result["reason"] = reason
        if receipt is not None:
            result["receipt"] = receipt
        _submit_metadata(self._on_result, result)

    def _settle(
        self,
        status: TurnPickupStatus,
        reason: str | None = None,
        *,
        receipt: TurnPickupReceipt | None = None,
    ) -> None:
        with self._lock:
            if self._finished:
                return
            with self._endpoint.lock:
                if status == "acknowledged":
                    self._endpoint.retry_at = 0
                elif status == "error":
                    self._endpoint.retry_at = time.monotonic() + RETRY_SECONDS
            self._finished = True
        self._record(status, reason, receipt=receipt)

    def _exchange(
        self, socket_path: str, request: _PickupRequest
    ) -> tuple[TurnPickupStatus, TurnPickupReceipt]:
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
                        raise ValueError("incomplete hook response")
                    buf.extend(chunk)
                self._time_left()
            finally:
                with self._lock:
                    self._socket = None
        reply = json.loads(buf.partition(b"\n")[0])
        if not isinstance(reply, dict) or reply.get("pickup_id") != self.id:
            raise ValueError("unexpected hook response")
        status = reply.get("status")
        if status not in ("acknowledged", "skipped", "error"):
            raise ValueError("invalid hook status")
        return status, _RECEIPT_ADAPTER.validate_python(reply.get("receipt", {}))


class TurnPickupHook:
    def __init__(
        self,
        socket_path: str,
        timeout: float = MAX_HOOK_SECONDS,
    ) -> None:
        if not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("timeout must be positive and finite")
        self.socket_path = socket_path
        self.timeout = min(timeout, MAX_HOOK_SECONDS)
        with _ENDPOINTS_LOCK:
            self._endpoint = _ENDPOINTS.setdefault(socket_path, _Endpoint())
        _ensure_metadata_writer()

    @classmethod
    def from_env(cls) -> "TurnPickupHook | None":
        path = os.environ.get(SOCKET_ENV)
        if not path:
            return None
        if not hasattr(socket, "AF_UNIX"):
            logger.warning("Turn pickup hook requires Unix socket support")
            return None
        try:
            timeout = float(os.environ.get(TIMEOUT_ENV, str(MAX_HOOK_SECONDS)))
            return cls(path, timeout)
        except (ValueError, OSError, RuntimeError):
            logger.warning("Could not configure turn pickup hook")
            return None

    def start(
        self,
        conversation_id: str,
        message_ids: list[str],
        pickup_realtime_ns: int,
        on_result: _ResultCallback,
    ) -> TurnPickup | None:
        pickup_id = uuid.uuid4().hex
        endpoint = self._endpoint
        with endpoint.lock:
            if endpoint.active:
                reason = "hook already in flight"
            elif time.monotonic() < endpoint.retry_at:
                reason = "hook endpoint cooling down"
            elif not _WORKERS.acquire(blocking=False):
                reason = "hook worker capacity reached"
            else:
                reason = ""
                endpoint.active = True
        if reason:
            _submit_metadata(
                on_result,
                {
                    "pickup_id": pickup_id,
                    "status": "skipped",
                    "reason": reason,
                },
            )
            return None

        try:
            pickup = TurnPickup(
                pickup_id,
                self.timeout,
                endpoint,
                on_result,
            )
            request: _PickupRequest = {
                "op": "turn_pickup",
                "conversation_id": conversation_id,
                "pickup_id": pickup_id,
                "message_ids": message_ids,
                "pickup_realtime_ns": pickup_realtime_ns,
            }
            threading.Thread(
                target=self._run,
                args=(pickup, request),
                name="turn-pickup",
                daemon=True,
            ).start()
            return pickup
        except Exception:
            with endpoint.lock:
                endpoint.active = False
                endpoint.retry_at = time.monotonic() + RETRY_SECONDS
            _WORKERS.release()
            _submit_metadata(
                on_result,
                {
                    "pickup_id": pickup_id,
                    "status": "error",
                    "reason": "hook worker unavailable",
                },
            )
            return None

    def turn_finished(self, conversation_id: str) -> None:
        """Tell the provider the agent stopped and is waiting for input."""
        if not _WORKERS.acquire(blocking=False):
            return
        try:
            threading.Thread(
                target=self._send_turn_finished,
                args=(conversation_id,),
                name="turn-finished",
                daemon=True,
            ).start()
        except Exception:
            _WORKERS.release()

    def _send_turn_finished(self, conversation_id: str) -> None:
        request = {"op": "turn_finished", "conversation_id": conversation_id}
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(self.timeout)
                connection.connect(self.socket_path)
                connection.sendall(json.dumps(request).encode() + b"\n")
                connection.recv(MAX_REPLY_SIZE)
        except Exception:
            logger.debug("Turn finished notification failed", exc_info=True)
        finally:
            _WORKERS.release()

    def _run(self, pickup: TurnPickup, request: _PickupRequest) -> None:
        try:
            try:
                status, receipt = pickup._exchange(self.socket_path, request)
            except TimeoutError:
                pickup._settle("error", "hook deadline exceeded")
            except Exception:
                pickup._settle("error", "hook request failed")
            else:
                pickup._settle(status, receipt=receipt)
        finally:
            pickup._settle("error", "hook worker interrupted")
            with self._endpoint.lock:
                self._endpoint.active = False
            _WORKERS.release()
