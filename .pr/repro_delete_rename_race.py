"""Repro for #7588: DELETE racing a rename moves the active pointer.

Starts the agent-server on a local port and fires real concurrent
``DELETE /api/agent-profiles/x`` and ``POST /api/agent-profiles/x/rename``
requests (no patching), with a 0-4 ms delay swept on the rename. A trial hits
the bug when the renamed profile ``y`` still exists with ``x``'s id but the
active pointer moved off it. Exits 1 on any hit.

    uv run python .pr/repro_delete_rename_race.py [trials]
"""

import json
import logging
import os
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path


settings_dir = Path(tempfile.mkdtemp()) / "settings"
settings_dir.mkdir()
os.environ["OH_PERSISTENCE_DIR"] = str(settings_dir)
os.environ["OPENHANDS_SUPPRESS_BANNER"] = "1"
logging.disable(logging.WARNING)

import uvicorn  # noqa: E402

from openhands.agent_server.api import create_app  # noqa: E402
from openhands.agent_server.config import Config  # noqa: E402


with socket.socket() as sock:
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
base = f"http://127.0.0.1:{port}"
server = uvicorn.Server(
    uvicorn.Config(
        create_app(Config(static_files_path=None, session_api_keys=[], secret_key=None)),
        host="127.0.0.1",
        port=port,
        log_level="error",
    )
)
threading.Thread(target=server.run, daemon=True).start()
while not server.started:
    time.sleep(0.05)


def call(method: str, path: str, body: dict | None = None) -> tuple[int, dict | None]:
    request = urllib.request.Request(
        base + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        return error.code, None


def listing() -> dict:
    status, body = call("GET", "/api/agent-profiles")
    assert status == 200 and body is not None
    return body


trials = int(sys.argv[1]) if len(sys.argv) > 1 else 400
default_id = {p["name"]: p["id"] for p in listing()["profiles"]}["default"]
hits = 0
outcomes: dict[str, int] = {}
for i in range(trials):
    call("POST", "/api/agent-profiles/x", {"agent_kind": "openhands", "llm_profile_ref": "B"})
    x_id = {p["name"]: p["id"] for p in listing()["profiles"]}["x"]
    call("POST", f"/api/agent-profiles/{x_id}/activate")

    barrier = threading.Barrier(2)
    status: dict[str, int] = {}

    def delete() -> None:
        barrier.wait()
        status["delete"] = call("DELETE", "/api/agent-profiles/x")[0]

    def rename(delay: float = i % 40 * 0.0001) -> None:
        barrier.wait()
        time.sleep(delay)
        status["rename"] = call(
            "POST", "/api/agent-profiles/x/rename", {"new_name": "y"}
        )[0]

    threads = [threading.Thread(target=delete), threading.Thread(target=rename)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    after = listing()
    y_alive = {p["name"]: p["id"] for p in after["profiles"]}.get("y") == x_id
    moved = after["active_agent_profile_id"] != x_id
    key = (
        f"delete={status['delete']} rename={status['rename']} "
        f"y_alive_with_x_id={y_alive} pointer_moved={moved}"
    )
    outcomes[key] = outcomes.get(key, 0) + 1
    hits += y_alive and moved
    for name in ("x", "y"):
        call("DELETE", f"/api/agent-profiles/{name}")
    call("POST", f"/api/agent-profiles/{default_id}/activate")

print(f"trials={trials} bug_hits={hits}")
for key, count in sorted(outcomes.items(), key=lambda item: -item[1]):
    print(f"  {count:4d}  {key}")
server.should_exit = True
sys.exit(1 if hits else 0)
