import asyncio
import json
import shutil
import socket
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import ClassVar

import pytest

from openhands.sdk.agent import Agent
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.conversation.turn_snapshot import SOCKET_ENV, TurnSnapshotter
from openhands.sdk.event import (
    ActionEvent,
    Event,
    InterruptEvent,
    MessageEvent,
    ObservationEvent,
    TurnSnapshotEvent,
)
from openhands.sdk.llm import Message, MessageToolCall, TextContent
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import (
    Action,
    Observation,
    Tool,
    ToolDefinition,
    ToolExecutor,
    register_tool,
)


TIMELINE: list[str] = []


class RecordAction(Action):
    note: str = ""


class RecordObservation(Observation):
    pass


class RecordExecutor(ToolExecutor[RecordAction, RecordObservation]):
    def __call__(self, action, conversation=None) -> RecordObservation:
        TIMELINE.append("tool")
        return RecordObservation.from_text("recorded")


class RecordTool(ToolDefinition[RecordAction, RecordObservation]):
    name: ClassVar[str] = "record_tool"

    @classmethod
    def create(cls, conv_state=None, **params) -> Sequence["RecordTool"]:
        return [
            cls(
                description="Record that a tool ran",
                action_type=RecordAction,
                observation_type=RecordObservation,
                executor=RecordExecutor(),
            )
        ]


register_tool(RecordTool.name, RecordTool)


class FakeDaemon:
    def __init__(self):
        # AF_UNIX paths are capped near 104 bytes; pytest tmp paths can exceed that.
        self.dir = tempfile.mkdtemp(prefix="ts")
        self.path = f"{self.dir}/d.sock"
        self.requests: list[dict] = []
        self.delays: dict[str, float] = {}
        self.unchanged = False
        self.busy = False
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
                request = json.loads(buf)
                self.requests.append(request)
                trigger = request["trigger"]
                self.busy = True
                time.sleep(self.delays.get(trigger, 0))
                self.busy = False
                n = len(self.requests)
                reply = {
                    "capture_id": "c1" if self.unchanged else f"c{n}",
                    "status": "ready",
                    "trigger": trigger,
                    "unchanged": self.unchanged,
                    "request_seq": n,
                }
                TIMELINE.append(f"daemon:{trigger}")
                conn.sendall(json.dumps(reply).encode() + b"\n")

    def triggers(self) -> list[str]:
        return [r["trigger"] for r in self.requests]

    def close(self):
        self.server.close()
        shutil.rmtree(self.dir, ignore_errors=True)


@pytest.fixture
def daemon(monkeypatch):
    TIMELINE.clear()
    d = FakeDaemon()
    monkeypatch.setenv(SOCKET_ENV, d.path)
    yield d
    d.close()


def _reply(text: str) -> Message:
    return Message(role="assistant", content=[TextContent(text=text)])


def _tool_call(call_id: str = "call_1") -> Message:
    return Message(
        role="assistant",
        content=[TextContent(text="recording")],
        tool_calls=[
            MessageToolCall(
                id=call_id, name=RecordTool.name, arguments="{}", origin="completion"
            )
        ],
    )


def _conversation(
    tmp_path: Path,
    *replies: Message | Exception,
    conversation_id=None,
    delete_on_close: bool = True,
) -> LocalConversation:
    return LocalConversation(
        agent=Agent(
            llm=TestLLM.from_messages(list(replies)),
            tools=[Tool(name=RecordTool.name)],
            include_default_tools=[],
        ),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "conversation",
        conversation_id=conversation_id,
        callbacks=[lambda e: TIMELINE.append(f"event:{type(e).__name__}")],
        visualizer=None,
        delete_on_close=delete_on_close,
    )


def _events(conversation: LocalConversation) -> list[Event]:
    with conversation.state:
        return list(conversation.state.events)


def _snapshots(
    conversation: LocalConversation, trigger: str
) -> list[TurnSnapshotEvent]:
    return [
        e
        for e in _events(conversation)
        if isinstance(e, TurnSnapshotEvent) and e.trigger == trigger
    ]


def _wait_until(predicate: Callable[[], bool], timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


def _wait_for_idle(conversation: LocalConversation, count: int) -> None:
    _wait_until(lambda: len(_snapshots(conversation, "idle")) >= count)


def _run(conversation: LocalConversation, mode: str) -> None:
    if mode == "sync":
        conversation.run()
    else:
        asyncio.run(conversation.arun())


def _index(events: list[Event], predicate: Callable[[Event], bool]) -> int:
    return next(i for i, e in enumerate(events) if predicate(e))


def _is_user(text: str) -> Callable[[Event], bool]:
    return lambda e: (
        isinstance(e, MessageEvent)
        and e.source == "user"
        and e.llm_message.content[0] == TextContent(text=text)
    )


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_snapshots_bracket_each_turn(tmp_path, daemon, mode):
    conversation = _conversation(
        tmp_path, _tool_call(), _reply("done"), _reply("second reply")
    )
    try:
        conversation.send_message("first")
        _run(conversation, mode)
        _wait_for_idle(conversation, 1)
        conversation.send_message("second")
        _run(conversation, mode)
        # A step without tool calls still records its snapshot before returning.
        assert len(_snapshots(conversation, "message")) == 2
        _wait_for_idle(conversation, 2)

        events = _events(conversation)
        u1, u2 = _index(events, _is_user("first")), _index(events, _is_user("second"))
        picked, idle = (
            _snapshots(conversation, "message"),
            _snapshots(conversation, "idle"),
        )
        snap1, snap2 = (events.index(s) for s in picked)
        idle1, idle2 = (events.index(s) for s in idle)
        observation = _index(events, lambda e: isinstance(e, ObservationEvent))
        done = _index(
            events, lambda e: isinstance(e, MessageEvent) and e.source == "agent"
        )

        assert u1 < snap1 < observation < done < idle1 < u2 < snap2 < idle2
        assert idle2 == len(events) - 1
        assert [s.message_ids for s in picked] == [[events[u1].id], [events[u2].id]]
        assert [s.message_ids for s in idle] == [[], []]
        assert daemon.triggers() == ["message", "idle", "message", "idle"]
        assert [r["message"] for r in daemon.requests] == ["first", "", "second", ""]
        assert {r["conversation_id"] for r in daemon.requests} == {
            str(conversation.state.id)
        }
    finally:
        conversation.close()


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_tools_wait_for_the_pickup_capture_but_the_llm_call_does_not(
    tmp_path, daemon, mode
):
    daemon.delays["message"] = 0.3
    conversation = _conversation(tmp_path, _tool_call(), _reply("done"))
    try:
        conversation.send_message("first")
        _run(conversation, mode)

        action = TIMELINE.index("event:ActionEvent")
        reply = TIMELINE.index("daemon:message")
        snapshot = TIMELINE.index("event:TurnSnapshotEvent")
        tool = TIMELINE.index("tool")
        observation = TIMELINE.index("event:ObservationEvent")
        assert action < reply < snapshot < tool < observation
    finally:
        conversation.close()


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_next_run_does_not_wait_for_an_inflight_idle_capture(tmp_path, daemon, mode):
    daemon.delays["idle"] = 0.5
    conversation = _conversation(
        tmp_path, _reply("first reply"), _tool_call(), _reply("done")
    )
    try:
        conversation.send_message("first")
        _run(conversation, mode)
        conversation.send_message("second")
        _run(conversation, mode)

        assert TIMELINE.index("event:ActionEvent") < TIMELINE.index("daemon:idle")
        assert TIMELINE.index("daemon:message", TIMELINE.index("daemon:idle")) < (
            TIMELINE.index("tool")
        )
        _wait_for_idle(conversation, 2)
        events = _events(conversation)
        kinds = [
            e.trigger if isinstance(e, TurnSnapshotEvent) else type(e).__name__
            for e in events
            if isinstance(e, (TurnSnapshotEvent, ObservationEvent))
        ]
        assert kinds == ["message", "idle", "message", "ObservationEvent", "idle"]
    finally:
        conversation.close()


def test_unchanged_reply_is_recorded_verbatim(tmp_path, daemon):
    daemon.unchanged = True
    conversation = _conversation(tmp_path, _reply("ok"))
    try:
        conversation.send_message("first")
        conversation.run()
        (snapshot,) = _snapshots(conversation, "message")
        assert snapshot.capture == {
            "capture_id": "c1",
            "status": "ready",
            "trigger": "message",
            "unchanged": True,
            "request_seq": 1,
        }
    finally:
        conversation.close()


def test_unreachable_daemon_records_error_and_agent_continues(tmp_path, monkeypatch):
    monkeypatch.setenv(SOCKET_ENV, str(tmp_path / "missing.sock"))
    conversation = _conversation(tmp_path, _tool_call(), _reply("done"))
    try:
        conversation.send_message("first")
        conversation.run()
        _wait_for_idle(conversation, 1)
        snapshots = _snapshots(conversation, "message") + _snapshots(
            conversation, "idle"
        )
        assert [s.capture["status"] for s in snapshots] == ["error", "error"]
        assert any(isinstance(e, ObservationEvent) for e in _events(conversation))
        assert (
            conversation.state.execution_status == ConversationExecutionStatus.FINISHED
        )
    finally:
        conversation.close()


def test_no_snapshot_without_daemon_socket(tmp_path, monkeypatch):
    monkeypatch.delenv(SOCKET_ENV, raising=False)
    conversation = _conversation(tmp_path, _tool_call(), _reply("done"))
    try:
        conversation.send_message("first")
        conversation.run()
        assert not any(isinstance(e, TurnSnapshotEvent) for e in _events(conversation))
    finally:
        conversation.close()


def test_failed_run_takes_no_idle_snapshot(tmp_path, daemon):
    conversation = _conversation(tmp_path, RuntimeError("boom"))
    try:
        conversation.send_message("first")
        with pytest.raises(ConversationRunError):
            conversation.run()
        _wait_until(lambda: len(_snapshots(conversation, "message")) == 1)
        time.sleep(0.1)
        assert daemon.triggers() == ["message"]
    finally:
        conversation.close()


def test_interrupt_during_the_gate_runs_no_tool_and_takes_no_idle_snapshot(
    tmp_path, daemon
):
    daemon.delays["message"] = 0.5
    conversation = _conversation(tmp_path, _tool_call(), _reply("done"))

    async def main():
        task = asyncio.create_task(conversation.arun())
        await asyncio.to_thread(
            _wait_until,
            lambda: any(isinstance(e, ActionEvent) for e in _events(conversation)),
        )
        conversation.interrupt()
        await task

    try:
        conversation.send_message("first")
        asyncio.run(main())
        assert "tool" not in TIMELINE
        assert any(isinstance(e, InterruptEvent) for e in _events(conversation))
        _wait_until(lambda: len(_snapshots(conversation, "message")) == 1)
        time.sleep(0.1)
        assert daemon.triggers() == ["message"]
    finally:
        conversation.close()


def test_arun_keeps_the_event_loop_free_while_waiting(tmp_path, daemon):
    daemon.delays["message"] = 0.5
    conversation = _conversation(tmp_path, _tool_call(), _reply("done"))

    async def main() -> int:
        busy_ticks = 0
        run = asyncio.create_task(conversation.arun())
        while not run.done():
            await asyncio.sleep(0.01)
            busy_ticks += daemon.busy
        await run
        return busy_ticks

    try:
        conversation.send_message("first")
        assert asyncio.run(main()) >= 10
        assert TIMELINE.index("daemon:message") < TIMELINE.index("tool")
    finally:
        conversation.close()


def test_resumed_conversation_snapshots_only_messages_not_yet_picked_up(
    tmp_path, daemon
):
    daemon.delays["idle"] = 0.3
    first = _conversation(tmp_path, _reply("ok"), delete_on_close=False)
    first.send_message("first")
    first.run()
    first.send_message("second")
    _wait_for_idle(first, 1)
    conversation_id = first.state.id
    first.close()

    resumed = _conversation(tmp_path, _reply("ok"), conversation_id=conversation_id)
    try:
        resumed.run()
        events = _events(resumed)
        last = _snapshots(resumed, "message")[-1]
        assert last.message_ids == [events[_index(events, _is_user("second"))].id]
        assert [r["message"] for r in daemon.requests if r["trigger"] == "message"] == [
            "first",
            "second",
        ]
    finally:
        resumed.close()


def test_snapshotter_helpers_speak_the_daemon_protocol():
    seen: list[dict] = []
    tmp = tempfile.mkdtemp(prefix="ts")
    path = f"{tmp}/p.sock"
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(path)
    server.listen()

    def serve():
        for reply in ({"status": "ok", "pid": 1}, {"status": "ok"}, {"status": "ok"}):
            conn, _ = server.accept()
            with conn:
                seen.append(json.loads(conn.recv(65536)))
                conn.sendall(json.dumps(reply).encode() + b"\n")

    threading.Thread(target=serve, daemon=True).start()
    snapshotter = TurnSnapshotter(path, timeout=5)
    try:
        assert snapshotter.ping() == {"status": "ok", "pid": 1}
        assert snapshotter.flush(2.5) == {"status": "ok"}
        assert snapshotter.start("conv", [], "", "idle").result(5) == {"status": "ok"}
        assert seen == [
            {"op": "ping"},
            {"op": "flush", "timeout": 2.5},
            {
                "op": "capture",
                "conversation_id": "conv",
                "trigger": "idle",
                "message_ids": [],
                "message": "",
            },
        ]
    finally:
        server.close()
    assert TurnSnapshotter(path, timeout=1).ping()["status"] == "error"
    shutil.rmtree(tmp, ignore_errors=True)
