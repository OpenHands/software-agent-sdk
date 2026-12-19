import asyncio
import json
import shutil
import socket
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import ClassVar, cast
from unittest.mock import MagicMock

import pytest
from pydantic import PrivateAttr

from openhands.sdk.agent import ACPAgent, Agent
from openhands.sdk.agent.acp_agent import _OpenHandsACPBridge
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.turn_pickup import SEND_TIMEOUT_SECONDS, SOCKET_ENV
from openhands.sdk.event import MessageEvent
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
from openhands.sdk.utils.async_executor import AsyncExecutor


class SignalAction(Action):
    note: str = ""


class SignalObservation(Observation):
    pass


class SignalExecutor(ToolExecutor[SignalAction, SignalObservation]):
    def __call__(self, action, conversation=None) -> SignalObservation:
        return SignalObservation.from_text("ran")


class SignalTool(ToolDefinition[SignalAction, SignalObservation]):
    name: ClassVar[str] = "signal_tool"

    @classmethod
    def create(cls, conv_state=None, **params) -> Sequence["SignalTool"]:
        return [
            cls(
                description="Do nothing",
                action_type=SignalAction,
                observation_type=SignalObservation,
                executor=SignalExecutor(),
            )
        ]


register_tool(SignalTool.name, SignalTool)


class Listener:
    def __init__(self, read: bool = True):
        self.dir = tempfile.mkdtemp(prefix="turn-signal-")
        self.path = f"{self.dir}/d.sock"
        self.signals: list[dict] = []
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.path)
        self.server.listen()
        if read:
            threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                connection, _ = self.server.accept()
            except OSError:
                return
            with connection, connection.makefile("rb") as stream:
                line = stream.readline()
                if line:
                    self.signals.append(json.loads(line))

    def ops(self) -> list[str]:
        return [signal["op"] for signal in self.signals]

    def close(self):
        self.server.close()
        shutil.rmtree(self.dir, ignore_errors=True)


@pytest.fixture
def listener(monkeypatch):
    current = Listener()
    monkeypatch.setenv(SOCKET_ENV, current.path)
    yield current
    current.close()


def _reply(text: str) -> Message:
    return Message(role="assistant", content=[TextContent(text=text)])


def _tool_call() -> Message:
    return Message(
        role="assistant",
        content=[TextContent(text="working")],
        tool_calls=[
            MessageToolCall(
                id="call_1", name=SignalTool.name, arguments="{}", origin="completion"
            )
        ],
    )


def _conversation(tmp_path: Path, *replies: Message, **kwargs) -> LocalConversation:
    return LocalConversation(
        agent=Agent(
            llm=TestLLM.from_messages(list(replies)),
            tools=[Tool(name=SignalTool.name)],
            include_default_tools=[],
        ),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "conversation",
        visualizer=None,
        delete_on_close=True,
        **kwargs,
    )


def _run(conversation: LocalConversation, mode: str) -> None:
    if mode == "sync":
        conversation.run()
    else:
        asyncio.run(conversation.arun())


def _wait_until(predicate, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.005)


def _user_ids(conversation: LocalConversation) -> list[str]:
    return [
        e.id
        for e in conversation.state.events
        if isinstance(e, MessageEvent) and e.source == "user"
    ]


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_a_run_signals_its_queued_messages_once_then_finishes(tmp_path, listener, mode):
    conversation = _conversation(tmp_path, _tool_call(), _reply("done"))
    try:
        conversation.send_message("first")
        conversation.send_message("second")
        before = time.time_ns()
        _run(conversation, mode)
        _wait_until(lambda: listener.ops() == ["turn_pickup", "turn_finished"])
        pickup, finished = listener.signals
        assert pickup["conversation_id"] == str(conversation.id)
        assert pickup["message_ids"] == _user_ids(conversation)
        assert len(pickup["pickup_id"]) == 32
        assert before <= pickup["pickup_realtime_ns"] <= time.time_ns()
        assert finished == {
            "op": "turn_finished",
            "conversation_id": str(conversation.id),
        }
    finally:
        conversation.close()


def test_only_messages_after_the_agents_last_event_are_signalled_once(
    tmp_path, listener
):
    conversation = _conversation(tmp_path, _reply("done"))
    try:
        conversation.send_message("first")
        conversation.run()
        conversation.send_message("queued while busy")
        conversation.send_message("and another")
        with conversation.state:
            conversation._signal_queued_messages()
            conversation._signal_queued_messages()
        _wait_until(lambda: len(listener.signals) == 3)
        first, *queued = _user_ids(conversation)
        assert listener.ops() == ["turn_pickup", "turn_finished", "turn_pickup"]
        assert listener.signals[0]["message_ids"] == [first]
        assert listener.signals[2]["message_ids"] == queued
    finally:
        conversation.close()


class InterruptedLLM(TestLLM):
    _during_first_call: Callable[[], None] | None = PrivateAttr(default=None)

    def on_first_call(self, callback: Callable[[], None]) -> None:
        self._during_first_call = callback

    def completion(self, *args, **kwargs):
        if self.call_count == 0 and self._during_first_call:
            self._during_first_call()
        return super().completion(*args, **kwargs)


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_a_message_sent_during_an_llm_call_is_signalled_at_the_next_step(
    tmp_path, listener, mode
):
    llm = cast(
        InterruptedLLM, InterruptedLLM.from_messages([_tool_call(), _reply("done")])
    )
    conversation = LocalConversation(
        agent=Agent(
            llm=llm, tools=[Tool(name=SignalTool.name)], include_default_tools=[]
        ),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "conversation",
        visualizer=None,
        delete_on_close=True,
    )
    llm.on_first_call(lambda: conversation.send_message("sent mid-call"))
    try:
        conversation.send_message("first")
        _run(conversation, mode)
        _wait_until(lambda: listener.ops()[-1:] == ["turn_finished"])
        first, mid_call = _user_ids(conversation)
        pickups = [
            s["message_ids"] for s in listener.signals if s["op"] == "turn_pickup"
        ]
        assert pickups == [[first], [mid_call]]
    finally:
        conversation.close()


def test_messages_already_read_are_not_signalled_again(tmp_path, listener):
    conversation = _conversation(tmp_path, _reply("one"), _reply("two"))
    try:
        conversation.send_message("first turn")
        conversation.run()
        conversation.send_message("second turn")
        conversation.run()
        _wait_until(lambda: len(listener.signals) == 4)
        first, second = _user_ids(conversation)
        pickups = [
            s["message_ids"] for s in listener.signals if s["op"] == "turn_pickup"
        ]
        assert pickups == [[first], [second]]
    finally:
        conversation.close()


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_acp_signals_the_prompt_it_sends(tmp_path, listener, mode):
    agent = ACPAgent(acp_command=["echo", "test"])
    conversation = LocalConversation(
        agent=agent, workspace=tmp_path, visualizer=None, delete_on_close=False
    )
    bridge = _OpenHandsACPBridge()
    bridge.get_turn_usage_update = MagicMock(return_value=object())
    agent._client = bridge
    agent._session_id = "session"

    async def prompt(session_id, prompt):
        bridge.accumulated_text.append("done")

    agent._conn = MagicMock(prompt=prompt)
    agent._executor = AsyncExecutor()
    try:
        conversation.send_message("first")
        conversation.send_message("second")
        first, second = [
            e
            for e in conversation.state.events
            if isinstance(e, MessageEvent) and e.source == "user"
        ]
        if mode == "sync":
            agent.step(conversation, conversation._on_event_with_state_lock)
            expected = second
        else:
            await agent.astep(
                conversation,
                conversation._on_event_with_state_lock,
                prompt_message=first,
            )
            expected = first
        _wait_until(lambda: bool(listener.signals))
        assert [s["message_ids"] for s in listener.signals] == [[expected.id]]
    finally:
        conversation.close()


def test_nested_conversations_send_nothing(tmp_path, listener):
    conversation = _conversation(tmp_path, _reply("done"), _enable_turn_pickup=False)
    try:
        conversation.send_message("delegated instruction")
        conversation.run()
        time.sleep(0.1)
        assert listener.signals == []
    finally:
        conversation.close()


def test_signals_need_the_socket_setting(tmp_path, monkeypatch):
    monkeypatch.delenv(SOCKET_ENV, raising=False)
    conversation = _conversation(tmp_path, _reply("done"))
    try:
        assert conversation._turn_signals is False
    finally:
        conversation.close()


@pytest.mark.parametrize("listening", [False, True])
def test_a_missing_or_silent_listener_never_delays_the_run(
    tmp_path, monkeypatch, listening
):
    silent = Listener(read=False) if listening else None
    monkeypatch.setenv(SOCKET_ENV, silent.path if silent else str(tmp_path / "none"))
    conversation = _conversation(tmp_path, _tool_call(), _reply("done"))
    try:
        conversation.send_message("go")
        started = time.monotonic()
        conversation.run()
        assert time.monotonic() - started < SEND_TIMEOUT_SECONDS
    finally:
        conversation.close()
        if silent:
            silent.close()
