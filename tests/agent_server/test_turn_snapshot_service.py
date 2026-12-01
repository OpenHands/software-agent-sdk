import asyncio
import os
import shutil
import signal
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from openhands.agent_server import turn_snapshot_service as service_module
from openhands.agent_server.api import api_lifespan
from openhands.agent_server.config import Config
from openhands.agent_server.dependencies import get_event_service
from openhands.agent_server.event_router import event_read_router
from openhands.agent_server.event_service import EventService
from openhands.agent_server.models import StoredConversation
from openhands.agent_server.server_context import build_server_context
from openhands.agent_server.turn_snapshot_service import TurnSnapshotService
from openhands.sdk.conversation.event_store import EventLog
from openhands.sdk.conversation.turn_snapshot import SOCKET_ENV
from openhands.sdk.event import MessageEvent, TurnSnapshotEvent
from openhands.sdk.io import LocalFileStore
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.workspace import LocalWorkspace


FAKE_DAEMON = f"""#!{sys.executable}
import json, os, signal, sys, time

def note(data):
    with open(os.environ["FAKE_DAEMON_LOG"], "a") as f:
        f.write(json.dumps(data) + "\\n")

def on_term(*_):
    note({{"terminated": os.getpid()}})
    sys.exit(0)

signal.signal(signal.SIGTERM, on_term)
note({{
    "pid": os.getpid(), "args": sys.argv[1:],
    "exclude": os.environ.get("TURN_CAPTURE_EXCLUDE"),
    "key": os.environ.get("TURN_CAPTURE_API_KEY"),
}})
time.sleep(60)
"""

FAKE_SUDO = """#!/bin/sh
shift 2
exec "$@"
"""


def _script(path: Path, body: str) -> Path:
    path.write_text(body)
    path.chmod(0o755)
    return path


@pytest.fixture
def sandbox(monkeypatch):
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


def _log(sandbox) -> list[dict]:
    import json

    return (
        [json.loads(line) for line in sandbox.log.read_text().splitlines()]
        if sandbox.log.exists()
        else []
    )


async def _eventually(predicate, timeout: float = 3.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not predicate():
        assert asyncio.get_running_loop().time() < deadline, "timed out"
        await asyncio.sleep(0.01)


async def test_start_and_stop_do_not_wait_for_daemon_io(sandbox):
    service = TurnSnapshotService(
        binary=str(sandbox.daemon), socket_path=sandbox.socket, api_key="sk-test"
    )
    began = asyncio.get_running_loop().time()
    await service.start()
    assert asyncio.get_running_loop().time() - began < 0.3
    try:
        assert os.environ[SOCKET_ENV] == sandbox.socket
        await _eventually(lambda: len(_log(sandbox)) == 1)
        assert _log(sandbox)[0]["key"] == "sk-test"
        assert _log(sandbox)[0]["args"] == [
            "daemon",
            "--socket",
            sandbox.socket,
            "--client-uid",
            "0",
            "--parent-pid",
            str(os.getpid()),
        ]
        began = asyncio.get_running_loop().time()
    finally:
        await service.stop()
    assert asyncio.get_running_loop().time() - began < 0.3
    await _eventually(lambda: service._process is None)
    assert _log(sandbox)[-1] == {"terminated": _log(sandbox)[0]["pid"]}
    assert SOCKET_ENV not in os.environ


async def test_daemon_restarts_after_initial_exec_failure_and_exit(sandbox):
    missing = sandbox.root / "not-here-yet"
    service = TurnSnapshotService(
        binary=str(missing),
        socket_path=sandbox.socket,
        restart_delay=0.01,
        max_restart_delay=0.05,
    )
    await service.start()
    try:
        await asyncio.sleep(0.05)
        assert service._process is None
        sandbox.daemon.rename(missing)
        await _eventually(lambda: bool(_log(sandbox)))
        first_pid = _log(sandbox)[0]["pid"]
        os.kill(first_pid, signal.SIGKILL)
        await _eventually(lambda: len(_log(sandbox)) == 2)
        assert _log(sandbox)[1]["pid"] != first_pid
        await service.start()
        assert len(_log(sandbox)) == 2
    finally:
        await service.stop()
        await _eventually(lambda: service._process is None)


async def test_non_root_launches_through_sudo_preserving_existing_key(
    sandbox, monkeypatch
):
    _script(sandbox.root / "sudo", FAKE_SUDO)
    monkeypatch.setenv("PATH", f"{sandbox.root}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv(service_module.API_KEY_ENV, "preset")
    monkeypatch.setattr(service_module.os, "geteuid", lambda: 10001)
    service = TurnSnapshotService(
        binary=str(sandbox.daemon), socket_path=sandbox.socket, api_key="sk-test"
    )
    await service.start()
    try:
        await _eventually(lambda: bool(_log(sandbox)))
        assert service._command()[:3] == ["sudo", "-n", "-E"]
        assert _log(sandbox)[0]["key"] == "preset"
        assert _log(sandbox)[0]["args"][4] == "10001"
    finally:
        await service.stop()
        await _eventually(lambda: service._process is None)


def test_configuration_leaves_external_socket_and_retries_missing_binary(tmp_path):
    assert TurnSnapshotService.from_config(Config()) is None
    missing = Config(turn_snapshot_binary=tmp_path / "turn-snapshot")
    one = TurnSnapshotService.from_config(missing)
    two = TurnSnapshotService.from_config(missing)
    assert one is not None and two is not None
    assert one.socket_path != two.socket_path
    assert Path(one.socket_path).parent == service_module.SOCKET_DIR


async def test_lifespan_runs_with_daemon_that_never_opens_socket(sandbox):
    config = Config(
        enable_vscode=False,
        preload_tools=False,
        turn_snapshot_binary=sandbox.daemon,
        turn_snapshot_socket=sandbox.socket,
        session_api_keys=["key-for-daemon"],
    )
    app = AsyncMock()
    app.state = SimpleNamespace(server_context=build_server_context(config))
    with patch(
        "openhands.agent_server.api.ConversationService.get_instance",
        return_value=AsyncMock(),
    ):
        async with api_lifespan(app):
            assert os.environ[SOCKET_ENV] == sandbox.socket
            await _eventually(lambda: bool(_log(sandbox)))
            assert _log(sandbox)[0]["key"] == "key-for-daemon"
    await _eventually(lambda: len(_log(sandbox)) == 2)
    assert SOCKET_ENV not in os.environ


def test_excludes_server_state_without_excluding_user_configuration(
    sandbox, monkeypatch
):
    monkeypatch.setenv("OH_PERSISTENCE_DIR", "/workspace/.openhands")
    monkeypatch.setenv(service_module.EXCLUDE_ENV, "/keep*")
    config = Config(
        conversations_path=Path("/workspace/conversations"),
        bash_events_dir=Path("/workspace/bash_events"),
        workspace_path=Path("/workspace/project"),
        turn_snapshot_binary=sandbox.daemon,
    )
    service = TurnSnapshotService.from_config(config)
    assert service is not None
    paths = service_module.server_state_paths(config)
    assert paths[:2] == ["/workspace/conversations", "/workspace/bash_events"]
    assert "/workspace/.openhands/settings.json" in paths
    assert "/workspace/.openhands/secrets.tmp.*" in paths
    assert "/workspace/.openhands" not in paths
    assert "/workspace/.openhands/skills" not in paths
    assert "/workspace/.openhands/agents" not in paths
    assert service._env()[service_module.EXCLUDE_ENV].split(":") == ["/keep*", *paths]


def test_does_not_exclude_workspace_via_a_symlink(sandbox):
    project = sandbox.root / "project"
    project.mkdir()
    alias = sandbox.root / "alias"
    alias.symlink_to(sandbox.root, target_is_directory=True)
    paths = service_module.server_state_paths(
        Config(
            conversations_path=alias,
            workspace_path=project,
        )
    )
    assert str(sandbox.root.resolve()) not in paths


async def test_http_history_search_paginates_snapshot_metadata_after_reopen(tmp_path):
    stored = StoredConversation(
        id=uuid4(),
        workspace=LocalWorkspace(working_dir=str(tmp_path)),
    )
    events = EventLog(LocalFileStore(str(tmp_path / stored.id.hex)))
    user = MessageEvent(
        source="user",
        llm_message=Message(
            role="user",
            content=[TextContent(text="started")],
        ),
    )
    events.append(user)
    snapshot = TurnSnapshotEvent(
        capture_id=uuid4().hex,
        parent_id=user.id,
        message_ids=[user.id],
        capture={"status": "pending"},
    )
    reply = MessageEvent(
        source="agent",
        llm_message=Message(
            role="assistant",
            content=[TextContent(text="done")],
        ),
        parent_id=user.id,
    )
    events.append(reply)
    events.record_turn_snapshot(0, snapshot)
    app = FastAPI()
    app.include_router(event_read_router, prefix="/api")
    service = EventService.for_persisted_events(stored, tmp_path)
    app.dependency_overrides[get_event_service] = lambda: service
    path = f"/api/conversations/{stored.id}/events"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local"
    ) as client:
        response = await client.get(f"{path}/search", params={"limit": 1})
        assert response.status_code == 200
        assert [e["id"] for e in response.json()["items"]] == [user.id]
        response = await client.get(
            f"{path}/search",
            params={
                "page_id": response.json()["next_page_id"],
            },
        )
        assert [e["id"] for e in response.json()["items"]] == [snapshot.id, reply.id]
        response = await client.get(
            f"{path}/search", params={"kind": "TurnSnapshotEvent"}
        )
        assert [e["message_ids"] for e in response.json()["items"]] == [[user.id]]
        assert await service.get_event(snapshot.id) == snapshot
        assert await service.count_events() == 3
    assert len(service._events_for_read()) == 2
