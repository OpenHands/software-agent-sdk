"""Load path over HTTP: does a held skills lock stall the agent server?

Review comment on manager.py:362: loading installed skills took the metadata
lock, so ``POST /api/conversations`` with ``load_user_skills`` waited on it.
The body is validated on the event loop, so ``/health`` stalled too.

This starts a real uvicorn server (lock timeout cut to 3 s) with an installed
skill, has another process hold the skills metadata lock, then sends the
conversation request while timing ``/health`` every 100 ms. Everything runs in
a fresh temporary HOME and persistence dir. (The response doesn't list skills
loaded through ``load_user_skills``; that the installed skill still loads is
covered by ``test_load_installed_skills_does_not_wait_for_the_skills_lock``.)

Run from the repository root (Linux or macOS):

    uv run python .pr/5690/repro_load_path_http.py
"""

import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx


LOCK_TIMEOUT_SECONDS = 3.0
HOLD_SECONDS = 8.0
SKILL = "timing-skill"

SERVER = """
import sys
from pathlib import Path

import uvicorn

import openhands.sdk.extensions.installation.metadata as metadata
from openhands.agent_server.api import create_app
from openhands.agent_server.config import Config

metadata._LOCK_TIMEOUT_SECONDS = float(sys.argv[2])
config = Config(session_api_keys=[], conversations_path=Path(sys.argv[3]))
uvicorn.run(
    create_app(config), host="127.0.0.1", port=int(sys.argv[1]), log_level="error"
)
"""

HOLDER = """
import sys
import time

from filelock import FileLock

with FileLock(sys.argv[1]):
    print("held", flush=True)
    time.sleep(float(sys.argv[2]))
"""


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for_server(client: httpx.Client, deadline: float) -> None:
    while time.monotonic() < deadline:
        try:
            if client.get("/health").status_code == 200:
                return
        except httpx.TransportError:
            pass
        time.sleep(0.1)
    raise SystemExit("server did not start")


def main() -> None:
    root = Path(tempfile.mkdtemp(prefix="oh-load-path-"))
    persistence = root / "persistence"
    env = {
        **os.environ,
        "HOME": str(root / "home"),
        "OH_PERSISTENCE_DIR": str(persistence),
        "LOG_LEVEL": "ERROR",
    }
    (root / "home").mkdir()
    skill_source = root / "src" / SKILL
    skill_source.mkdir(parents=True)
    (skill_source / "SKILL.md").write_text(
        f"---\nname: {SKILL}\ndescription: Timing probe\n---\nBody\n"
    )
    workspace = root / "workspace"
    workspace.mkdir()

    port = free_port()
    server = subprocess.Popen(
        [
            sys.executable,
            "-c",
            SERVER,
            str(port),
            str(LOCK_TIMEOUT_SECONDS),
            str(root / "conversations"),
        ],
        cwd=root,
        env=env,
        stdout=subprocess.DEVNULL,
    )
    holder = None
    try:
        with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=60) as client:
            wait_for_server(client, time.monotonic() + 60)
            installed = client.post(
                "/api/skills/install", json={"source": str(skill_source)}
            )
            assert installed.status_code == 200, installed.text

            lock_path = persistence / "skills" / "installed" / ".metadata.lock"
            holder = subprocess.Popen(
                [sys.executable, "-c", HOLDER, str(lock_path), str(HOLD_SECONDS)],
                stdout=subprocess.PIPE,
                text=True,
            )
            assert (
                holder.stdout is not None and holder.stdout.readline().strip() == "held"
            )

            health: list[float] = []
            done = threading.Event()

            def poll_health() -> None:
                with httpx.Client(base_url=client.base_url, timeout=60) as poller:
                    while not done.is_set():
                        start = time.monotonic()
                        poller.get("/health")
                        health.append(time.monotonic() - start)
                        time.sleep(0.1)

            poller = threading.Thread(target=poll_health)
            poller.start()
            body = {
                "agent": {
                    "kind": "Agent",
                    "llm": {"model": "test-model", "api_key": "unused"},
                    "tools": [],
                    "agent_context": {"load_user_skills": True},
                },
                "workspace": {"kind": "LocalWorkspace", "working_dir": str(workspace)},
            }
            start = time.monotonic()
            response = client.post("/api/conversations", json=body)
            elapsed = time.monotonic() - start
            done.set()
            poller.join()

        print(f"lock timeout {LOCK_TIMEOUT_SECONDS:.0f} s, held by another process")
        print(
            f"POST /api/conversations: HTTP {response.status_code} in {elapsed:.2f} s"
        )
        print(f"/health meanwhile: {len(health)} calls, slowest {max(health):.2f} s")
    finally:
        if holder is not None:
            holder.kill()
        server.terminate()
        server.wait(10)


if __name__ == "__main__":
    main()
