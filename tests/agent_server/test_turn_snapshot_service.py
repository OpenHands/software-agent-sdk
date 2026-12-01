import asyncio
import os
import shutil
import signal
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from openhands.agent_server import turn_snapshot_service as service_module
from openhands.agent_server.api import api_lifespan
from openhands.agent_server.config import Config
from openhands.agent_server.server_context import build_server_context
from openhands.agent_server.turn_snapshot_service import TurnSnapshotService
from openhands.sdk.conversation.turn_snapshot import SOCKET_ENV, TurnSnapshotter


FAKE_DAEMON = f"""#!{sys.executable}
import json, os, signal, socket, sys

def note(line):
    with open(os.environ["FAKE_DAEMON_LOG"], "a") as f:
        f.write(line + "\\n")

def on_term(*_):
    note("terminated")
    sys.exit(0)

signal.signal(signal.SIGTERM, on_term)
path = sys.argv[sys.argv.index("--socket") + 1]
note(
    f"start argv={{sys.argv[1:]}} exclude={{os.environ.get('TURN_CAPTURE_EXCLUDE')}}"
    f" key={{os.environ.get('TURN_CAPTURE_API_KEY')}}"
)
if os.path.exists(path):
    os.unlink(path)
server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind(path)
server.listen()
while True:
    conn, _ = server.accept()
    with conn:
        request = json.loads(conn.makefile().readline())
        if request["op"] == "ping":
            reply = {{"status": "ok", "pid": os.getpid(), "version": "fake"}}
        elif request["op"] == "flush":
            note("flush")
            reply = {{"status": "ok", "pending_blobs": 0, "pending_manifests": 0}}
        else:
            reply = {{"status": "ready", "capture_id": "c1"}}
        conn.sendall(json.dumps(reply).encode() + b"\\n")
"""

SILENT_DAEMON = f"""#!{sys.executable}
import time
time.sleep(60)
"""

FAKE_SUDO = """#!/bin/sh
echo "$@" >> "$FAKE_SUDO_LOG"
shift 2
exec "$@"
"""


def _script(path: Path, body: str) -> Path:
    path.write_text(body)
    path.chmod(0o755)
    return path


@pytest.fixture
def sandbox(monkeypatch):
    # AF_UNIX paths are capped near 104 bytes; pytest tmp paths can exceed that.
    root = Path(tempfile.mkdtemp(prefix="tss"))
    monkeypatch.setenv("FAKE_DAEMON_LOG", str(root / "daemon.log"))
    monkeypatch.delenv(SOCKET_ENV, raising=False)
    monkeypatch.delenv(service_module.API_KEY_ENV, raising=False)
    monkeypatch.delenv(service_module.EXCLUDE_ENV, raising=False)
    monkeypatch.delenv("OH_PERSISTENCE_DIR", raising=False)
    monkeypatch.setattr(service_module.os, "geteuid", lambda: 0)
    yield SimpleNamespace(
        root=root,
        socket=str(root / "d.sock"),
        daemon=_script(root / "turn-snapshot", FAKE_DAEMON),
        log=root / "daemon.log",
    )
    shutil.rmtree(root, ignore_errors=True)


def _log(sandbox) -> list[str]:
    return sandbox.log.read_text().splitlines() if sandbox.log.exists() else []


def _ping(sandbox) -> dict:
    return TurnSnapshotter(sandbox.socket, 1).ping()


async def _eventually(predicate, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "timed out"
        await asyncio.sleep(0.05)


async def test_daemon_starts_and_conversations_are_pointed_at_it(sandbox):
    service = TurnSnapshotService(
        binary=str(sandbox.daemon), socket_path=sandbox.socket, api_key="sk-test"
    )
    assert await service.start()
    try:
        assert os.environ[SOCKET_ENV] == sandbox.socket
        assert _ping(sandbox)["status"] == "ok"
        assert _log(sandbox) == [
            f"start argv={['daemon', '--socket', sandbox.socket]} exclude=None "
            "key=sk-test"
        ]
    finally:
        await service.stop()
    assert _log(sandbox)[1:] == ["flush", "terminated"]
    assert SOCKET_ENV not in os.environ


async def test_daemon_is_restarted_after_it_dies(sandbox):
    service = TurnSnapshotService(
        binary=str(sandbox.daemon), socket_path=sandbox.socket, restart_delay=0.05
    )
    assert await service.start()
    try:
        first_pid = _ping(sandbox)["pid"]
        os.kill(first_pid, signal.SIGKILL)
        await _eventually(lambda: _ping(sandbox).get("pid") not in (None, first_pid))
        assert len([line for line in _log(sandbox) if line.startswith("start")]) == 2
    finally:
        await service.stop()


async def test_unresponsive_daemon_disables_snapshots_within_the_bound(
    sandbox, monkeypatch
):
    monkeypatch.setenv(SOCKET_ENV, sandbox.socket)
    silent = _script(sandbox.root / "silent", SILENT_DAEMON)
    service = TurnSnapshotService(
        binary=str(silent), socket_path=sandbox.socket, start_timeout=0.5
    )
    loop = asyncio.get_running_loop()
    began = loop.time()
    assert not await service.start()
    assert loop.time() - began < 3
    assert SOCKET_ENV not in os.environ
    await service.stop()
    assert os.environ[SOCKET_ENV] == sandbox.socket


async def test_non_root_server_launches_through_sudo_keeping_a_preset_key(
    sandbox, monkeypatch
):
    bin_dir = sandbox.root / "bin"
    bin_dir.mkdir()
    _script(bin_dir / "sudo", FAKE_SUDO)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_SUDO_LOG", str(sandbox.root / "sudo.log"))
    monkeypatch.setenv(service_module.API_KEY_ENV, "preset")
    monkeypatch.setattr(service_module.os, "geteuid", lambda: 10001)
    service = TurnSnapshotService(
        binary=str(sandbox.daemon), socket_path=sandbox.socket, api_key="sk-test"
    )
    assert await service.start()
    await service.stop()
    assert (sandbox.root / "sudo.log").read_text().split() == [
        "-n",
        "-E",
        str(sandbox.daemon),
        "daemon",
        "--socket",
        sandbox.socket,
    ]
    assert _log(sandbox)[0].endswith("key=preset")


def test_missing_or_unset_binary_disables_snapshots(tmp_path):
    assert TurnSnapshotService.from_config(Config()) is None
    missing = Config(turn_snapshot_binary=tmp_path / "turn-snapshot")
    assert TurnSnapshotService.from_config(missing) is None


def test_service_takes_socket_and_session_key_from_config(sandbox):
    config = Config(
        turn_snapshot_binary=sandbox.daemon,
        session_api_keys=["sk-session"],
    )
    service = TurnSnapshotService.from_config(config)
    assert service is not None
    assert service.socket_path == service_module.DEFAULT_SOCKET
    assert service.api_key == "sk-session"


async def test_lifespan_runs_the_daemon_for_the_server_lifetime(sandbox):
    config = Config(
        enable_vscode=False,
        preload_tools=False,
        turn_snapshot_binary=sandbox.daemon,
        turn_snapshot_socket=sandbox.socket,
    )
    app = AsyncMock()
    app.state = SimpleNamespace(server_context=build_server_context(config))
    with patch(
        "openhands.agent_server.api.ConversationService.get_instance",
        return_value=AsyncMock(),
    ):
        async with api_lifespan(app):
            assert os.environ[SOCKET_ENV] == sandbox.socket
            assert _ping(sandbox)["status"] == "ok"
    assert _log(sandbox)[-2:] == ["flush", "terminated"]
    assert SOCKET_ENV not in os.environ


def _saas_config(**overrides) -> Config:
    return Config(
        conversations_path=Path("/workspace/conversations"),
        bash_events_dir=Path("/workspace/bash_events"),
        workspace_path=Path("/workspace/project"),
        **overrides,
    )


def test_server_state_is_excluded_from_captures(sandbox, monkeypatch):
    monkeypatch.setenv("OH_PERSISTENCE_DIR", "/workspace/.openhands")
    service = TurnSnapshotService.from_config(
        _saas_config(turn_snapshot_binary=sandbox.daemon)
    )
    assert service is not None
    assert service.exclude_paths == [
        "/workspace/conversations",
        "/workspace/bash_events",
        "/workspace/.openhands",
    ]
    assert not any("project" in p for p in service.exclude_paths)


def test_relative_config_paths_are_excluded_as_absolute_paths(
    sandbox, monkeypatch, tmp_path
):
    monkeypatch.chdir(tmp_path)
    base = Path(os.path.realpath(tmp_path))
    paths = service_module.server_state_paths(Config())
    assert paths[:2] == [
        str(base / "workspace/conversations"),
        str(base / "workspace/bash_events"),
    ]
    assert str(base / "workspace/.openhands") in paths
    assert all(os.path.isabs(p) for p in paths)


def test_default_persistence_dir_is_excluded(sandbox, monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    assert str(home / ".openhands") in service_module.server_state_paths(_saas_config())


def test_a_state_dir_that_contains_the_workspace_is_not_excluded(sandbox):
    config = Config(
        conversations_path=Path("/workspace"),
        bash_events_dir=Path("/workspace/bash_events"),
        workspace_path=Path("/workspace/project"),
    )
    paths = service_module.server_state_paths(config)
    assert "/workspace" not in paths
    assert "/workspace/bash_events" in paths


def test_exclude_env_keeps_an_existing_value(sandbox, monkeypatch):
    monkeypatch.setenv(service_module.EXCLUDE_ENV, "/data/cache*")
    service = TurnSnapshotService(
        binary=str(sandbox.daemon), exclude_paths=["/a", "/b"]
    )
    assert service._env()[service_module.EXCLUDE_ENV] == "/data/cache*:/a:/b"


def test_exclude_env_is_left_alone_without_server_state(sandbox, monkeypatch):
    service = TurnSnapshotService(binary=str(sandbox.daemon))
    assert service_module.EXCLUDE_ENV not in service._env()
    monkeypatch.setenv(service_module.EXCLUDE_ENV, "/x")
    assert service._env()[service_module.EXCLUDE_ENV] == "/x"


async def test_daemon_receives_the_exclude_list(sandbox, monkeypatch):
    monkeypatch.setenv(service_module.EXCLUDE_ENV, "/keep")
    service = TurnSnapshotService(
        binary=str(sandbox.daemon),
        socket_path=sandbox.socket,
        exclude_paths=["/workspace/conversations", "/workspace/bash_events"],
    )
    assert await service.start()
    await service.stop()
    assert (
        "exclude=/keep:/workspace/conversations:/workspace/bash_events key="
        in (_log(sandbox)[0])
    )
