"""Tell a sandbox host when the agent picks up user messages and when a run ends."""

import json
import os
import queue
import socket
import threading
import time
import uuid

from openhands.sdk.logger import get_logger


logger = get_logger(__name__)

SOCKET_ENV = "OH_TURN_PICKUP_SOCKET"
SEND_TIMEOUT_SECONDS = 1.0

_PENDING: queue.Queue[tuple[str, bytes]] = queue.Queue(maxsize=64)
_SENDER_LOCK = threading.Lock()
_sender_started = False


def _deliver() -> None:
    while True:
        path, line = _PENDING.get()
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
                connection.settimeout(SEND_TIMEOUT_SECONDS)
                connection.connect(path)
                connection.sendall(line)
        except OSError as error:
            logger.debug("Turn signal not delivered: %s", error)
        finally:
            _PENDING.task_done()


def _send(message: dict[str, object]) -> None:
    global _sender_started
    path = os.environ.get(SOCKET_ENV)
    if not path or not hasattr(socket, "AF_UNIX"):
        return
    with _SENDER_LOCK:
        if not _sender_started:
            threading.Thread(target=_deliver, name="turn-signals", daemon=True).start()
            _sender_started = True
    try:
        _PENDING.put_nowait((path, json.dumps(message).encode() + b"\n"))
    except queue.Full:
        logger.warning("Dropping turn signal %s: queue full", message["op"])


def send_turn_pickup(conversation_id: str, message_ids: list[str]) -> None:
    _send(
        {
            "op": "turn_pickup",
            "conversation_id": conversation_id,
            "pickup_id": uuid.uuid4().hex,
            "message_ids": message_ids,
            "pickup_realtime_ns": time.time_ns(),
        }
    )


def send_turn_finished(conversation_id: str) -> None:
    _send({"op": "turn_finished", "conversation_id": conversation_id})
