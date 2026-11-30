import asyncio
import json
import shutil
import socket
import tempfile
import threading
from pathlib import Path

import pytest

from openhands.sdk.agent import Agent
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.turn_snapshot import SOCKET_ENV
from openhands.sdk.event import MessageEvent, TurnSnapshotEvent
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.testing import TestLLM


class FakeDaemon:
    def __init__(self):
        # AF_UNIX paths are capped near 104 bytes; pytest tmp paths can exceed that.
        self.dir = tempfile.mkdtemp(prefix="ts")
        self.path = f"{self.dir}/d.sock"
        self.requests: list[dict] = []
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.path)
        self.server.listen()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                conn, _ = self.server.accept()
            except OSError:
                return
            with conn:
                buf = b""
                while not buf.endswith(b"\n"):
                    buf += conn.recv(65536)
                self.requests.append(json.loads(buf))
                n = len(self.requests)
                conn.sendall(
                    json.dumps({"capture_id": f"c{n}", "status": "ready"}).encode()
                    + b"\n"
                )

    def close(self):
        self.server.close()
        shutil.rmtree(self.dir, ignore_errors=True)


@pytest.fixture
def daemon(monkeypatch):
    d = FakeDaemon()
    monkeypatch.setenv(SOCKET_ENV, d.path)
    yield d
    d.close()


def _conversation(tmp_path: Path, replies: int) -> LocalConversation:
    llm = TestLLM.from_messages(
        [Message(role="assistant", content=[TextContent(text="ok")])] * replies,
        model="test-model",
    )
    return LocalConversation(
        agent=Agent(llm=llm, tools=[], include_default_tools=[]),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "conversation",
        delete_on_close=True,
    )


def _kinds(conversation: LocalConversation) -> list[str]:
    out = []
    for e in conversation.state.events:
        if isinstance(e, TurnSnapshotEvent):
            out.append("snapshot")
        elif isinstance(e, MessageEvent):
            out.append(e.source)
    return out


def test_snapshot_precedes_the_step_that_reads_each_user_message(tmp_path, daemon):
    conversation = _conversation(tmp_path, replies=2)
    try:
        conversation.send_message("first")
        conversation.run()
        conversation.send_message("second")
        conversation.run()
        snapshots = [
            e for e in conversation.state.events if isinstance(e, TurnSnapshotEvent)
        ]
        users = [
            e
            for e in conversation.state.events
            if isinstance(e, MessageEvent) and e.source == "user"
        ]
        assert _kinds(conversation) == [
            "user",
            "snapshot",
            "agent",
            "user",
            "snapshot",
            "agent",
        ]
        assert [s.message_ids for s in snapshots] == [[users[0].id], [users[1].id]]
        assert [s.capture["capture_id"] for s in snapshots] == ["c1", "c2"]
        assert [r["message"] for r in daemon.requests] == ["first", "second"]
        assert daemon.requests[0]["conversation_id"] == str(conversation.state.id)
    finally:
        conversation.close()


def test_async_run_takes_snapshots_too(tmp_path, daemon):
    conversation = _conversation(tmp_path, replies=1)
    try:
        conversation.send_message("first")
        asyncio.run(conversation.arun())
        assert _kinds(conversation) == ["user", "snapshot", "agent"]
    finally:
        conversation.close()


def test_unreachable_daemon_records_error_and_agent_continues(tmp_path, monkeypatch):
    monkeypatch.setenv(SOCKET_ENV, str(tmp_path / "missing.sock"))
    conversation = _conversation(tmp_path, replies=1)
    try:
        conversation.send_message("first")
        conversation.run()
        snapshot = next(
            e for e in conversation.state.events if isinstance(e, TurnSnapshotEvent)
        )
        assert snapshot.capture["status"] == "error"
        assert _kinds(conversation) == ["user", "snapshot", "agent"]
    finally:
        conversation.close()


def test_no_snapshot_without_daemon_socket(tmp_path, monkeypatch):
    monkeypatch.delenv(SOCKET_ENV, raising=False)
    conversation = _conversation(tmp_path, replies=1)
    try:
        conversation.send_message("first")
        conversation.run()
        assert _kinds(conversation) == ["user", "agent"]
    finally:
        conversation.close()
