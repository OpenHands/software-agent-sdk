"""Request a filesystem snapshot from the sandbox capture daemon."""

import json
import os
import socket
from typing import Any


SOCKET_ENV = "OH_TURN_SNAPSHOT_SOCKET"
TIMEOUT_ENV = "OH_TURN_SNAPSHOT_TIMEOUT"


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
        self, conversation_id: str, message_ids: list[str], message: str
    ) -> dict[str, Any]:
        request = {
            "conversation_id": conversation_id,
            "message_ids": message_ids,
            "message": message,
            "trigger": "turn_start",
        }
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
                s.settimeout(self.timeout)
                s.connect(self.socket_path)
                s.sendall(json.dumps(request).encode() + b"\n")
                buf = b""
                while not buf.endswith(b"\n"):
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
            return json.loads(buf or b"{}")
        except (OSError, ValueError) as e:
            return {"status": "error", "error": f"{type(e).__name__}: {e}"}
