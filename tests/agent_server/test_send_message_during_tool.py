"""POST /events (EventService.send_message) does not wait for a running tool."""

import asyncio
import threading
import time
from collections.abc import Sequence
from typing import ClassVar

import pytest
import pytest_asyncio

from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.pub_sub import Subscriber
from openhands.sdk import Tool
from openhands.sdk.conversation.queued_message import QueuedMessage
from openhands.sdk.event import (
    ActionEvent,
    ConversationStateUpdateEvent,
    Event,
    MessageEvent,
    ObservationEvent,
)
from openhands.sdk.llm import Message, MessageToolCall, TextContent
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import (
    Action,
    Observation,
    ToolDefinition,
    ToolExecutor,
    register_tool,
)
from tests.agent_server.stress.scripts import (
    start_conversation_with_test_llm,
    text_message,
)


# Longer than the assertions below, so a blocked send fails them instead of
# hanging the suite.
TOOL_TIMEOUT_SECS = 5.0
SEND_BUDGET_SECS = 2.0
STARTED = threading.Event()
RELEASE = threading.Event()


class _ServerHoldAction(Action):
    pass


class _ServerHoldObservation(Observation):
    @property
    def to_llm_content(self) -> Sequence[TextContent]:
        return [TextContent(text="unblocked")]


class _ServerHoldExecutor(ToolExecutor[_ServerHoldAction, _ServerHoldObservation]):
    def __call__(
        self, action: _ServerHoldAction, conversation=None
    ) -> _ServerHoldObservation:
        STARTED.set()
        RELEASE.wait(TOOL_TIMEOUT_SECS)
        return _ServerHoldObservation()


class _ServerHoldTool(ToolDefinition[_ServerHoldAction, _ServerHoldObservation]):
    name: ClassVar[str] = "agent_server_block_until_released"

    @classmethod
    def create(cls, conv_state=None, **params) -> Sequence["_ServerHoldTool"]:
        return [
            cls(
                description="Blocks until the test releases it",
                action_type=_ServerHoldAction,
                observation_type=_ServerHoldObservation,
                executor=_ServerHoldExecutor(),
            )
        ]


register_tool(_ServerHoldTool.name, _ServerHoldTool)


@pytest_asyncio.fixture
async def conversation_service(tmp_path):
    persist = tmp_path / "persist"
    persist.mkdir()
    service = ConversationService(conversations_dir=persist)
    async with service:
        yield service


@pytest.fixture(autouse=True)
def _fresh_gate():
    STARTED.clear()
    RELEASE.clear()
    yield
    RELEASE.set()


def _user(text: str) -> Message:
    return Message(role="user", content=[TextContent(text=text)])


async def test_send_message_returns_while_tool_runs(conversation_service, tmp_path):
    (tmp_path / "ws").mkdir()
    llm = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[TextContent(text="")],
                tool_calls=[
                    MessageToolCall(
                        id="call_1",
                        name=_ServerHoldTool.name,
                        arguments="{}",
                        origin="completion",
                    )
                ],
            ),
            text_message("answered"),
        ]
    )
    info = await start_conversation_with_test_llm(
        conversation_service,
        parent_llm=llm,
        workspace_dir=str(tmp_path / "ws"),
        usage_id="send-during-tool",
        tools=[Tool(name=_ServerHoldTool.name)],
        initial_text="start",
    )
    event_service = await conversation_service.get_event_service(info.id)
    assert event_service is not None
    await event_service.run()
    assert await asyncio.to_thread(STARTED.wait, TOOL_TIMEOUT_SECS)

    # More concurrent sends than the state executor has workers.
    start = time.monotonic()
    await asyncio.gather(
        *(event_service.send_message(_user(f"m{i}"), run=True) for i in range(6))
    )
    elapsed = time.monotonic() - start
    RELEASE.set()

    conversation = event_service.get_conversation()

    def trace() -> list[str]:
        kinds = []
        for event in conversation.state.events:
            if isinstance(event, (ActionEvent, ObservationEvent)):
                kinds.append(type(event).__name__)
            elif isinstance(event, MessageEvent):
                content = event.llm_message.content[0]
                assert isinstance(content, TextContent)
                kinds.append(f"{event.source}:{content.text}")
        return kinds

    deadline = time.monotonic() + 10
    while "agent:answered" not in trace() and time.monotonic() < deadline:
        await asyncio.sleep(0.05)

    assert elapsed < SEND_BUDGET_SECS
    kinds = trace()
    assert kinds[:3] == ["user:start", "ActionEvent", "ObservationEvent"]
    user_after_tool = [k for k in kinds[3:] if k.startswith("user:")]
    assert sorted(user_after_tool) == sorted(f"user:m{i}" for i in range(6))
    assert kinds[-1] == "agent:answered"


def _tool_then(*texts: str) -> TestLLM:
    return TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[TextContent(text="")],
                tool_calls=[
                    MessageToolCall(
                        id="call_1",
                        name=_ServerHoldTool.name,
                        arguments="{}",
                        origin="completion",
                    )
                ],
            ),
            *(text_message(text) for text in texts),
        ]
    )


def _trace(event_service) -> list[str]:
    kinds = []
    for event in event_service.get_conversation().state.events:
        if isinstance(event, (ActionEvent, ObservationEvent)):
            kinds.append(type(event).__name__)
        elif isinstance(event, MessageEvent):
            content = event.llm_message.content[0]
            assert isinstance(content, TextContent)
            kinds.append(f"{event.source}:{content.text}")
    return kinds


async def _running_service(
    conversation_service, tmp_path, llm, usage_id, subscriber=None
):
    (tmp_path / "ws").mkdir()
    info = await start_conversation_with_test_llm(
        conversation_service,
        parent_llm=llm,
        workspace_dir=str(tmp_path / "ws"),
        usage_id=usage_id,
        tools=[Tool(name=_ServerHoldTool.name)],
        initial_text="start",
    )
    event_service = await conversation_service.get_event_service(info.id)
    assert event_service is not None
    if subscriber is not None:
        # Subscribing reads the state under its lock, which the tool holds.
        await event_service.subscribe_to_events(subscriber)
    await event_service.run()
    assert await asyncio.to_thread(STARTED.wait, TOOL_TIMEOUT_SECS)
    return event_service


class _QueueUpdates(Subscriber[Event]):
    """The ``queued_messages`` updates sent to clients, as message texts."""

    def __init__(self) -> None:
        self.values: list[list[str]] = []

    async def __call__(self, event: Event) -> None:
        if (
            isinstance(event, ConversationStateUpdateEvent)
            and event.key == "queued_messages"
        ):
            self.values.append(_texts(event.value))


def _texts(queued: list) -> list[str]:
    texts = []
    for item in queued:
        content = QueuedMessage.model_validate(item).message.content[0]
        assert isinstance(content, TextContent)
        texts.append(content.text)
    return texts


async def _wait_for(event_service, last: str) -> list[str]:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        kinds = _trace(event_service)
        if kinds and kinds[-1] == last:
            return kinds
        await asyncio.sleep(0.05)
    return _trace(event_service)


async def test_queued_message_starts_the_next_turn(conversation_service, tmp_path):
    queue_updates = _QueueUpdates()
    event_service = await _running_service(
        conversation_service,
        tmp_path,
        _tool_then("answered", "next"),
        "queue",
        subscriber=queue_updates,
    )

    start = time.monotonic()
    await event_service.send_message(_user("later"), run=True, delivery="queue")
    elapsed = time.monotonic() - start
    deadline = time.monotonic() + SEND_BUDGET_SECS
    while not queue_updates.values and time.monotonic() < deadline:
        await asyncio.sleep(0.02)
    assert queue_updates.values[:1] == [["later"]]
    conversation = event_service.get_conversation()
    assert [q.message.content for q in conversation.queued_messages] == [
        [TextContent(text="later")]
    ]
    RELEASE.set()

    assert await _wait_for(event_service, "agent:next") == [
        "user:start",
        "ActionEvent",
        "ObservationEvent",
        "agent:answered",
        "user:later",
        "agent:next",
    ]
    assert elapsed < SEND_BUDGET_SECS
    assert conversation.state.queued_messages == []


async def test_queued_message_sent_now_steers_the_running_turn(
    conversation_service, tmp_path
):
    event_service = await _running_service(
        conversation_service, tmp_path, _tool_then("answered"), "send-now"
    )
    await event_service.send_message(_user("now"), run=True, delivery="queue")
    (queued,) = event_service.get_conversation().queued_messages

    assert await event_service.send_queued_message_now(queued.id)
    assert not await event_service.send_queued_message_now(queued.id)
    RELEASE.set()

    assert await _wait_for(event_service, "agent:answered") == [
        "user:start",
        "ActionEvent",
        "ObservationEvent",
        "user:now",
        "agent:answered",
    ]


async def test_queued_message_to_an_idle_conversation_runs_now(
    conversation_service, tmp_path
):
    (tmp_path / "ws").mkdir()
    info = await start_conversation_with_test_llm(
        conversation_service,
        parent_llm=TestLLM.from_messages([text_message("hi")]),
        workspace_dir=str(tmp_path / "ws"),
        usage_id="queue-idle",
        tools=[],
        initial_text=None,
    )
    event_service = await conversation_service.get_event_service(info.id)
    assert event_service is not None

    await event_service.send_message(_user("hello"), run=True, delivery="queue")

    assert await _wait_for(event_service, "agent:hi") == ["user:hello", "agent:hi"]


async def test_interrupt_delivery_cancels_the_running_step(
    conversation_service, tmp_path
):
    event_service = await _running_service(
        conversation_service, tmp_path, _tool_then("after interrupt"), "interrupt"
    )

    await event_service.send_message(_user("stop"), run=True, delivery="interrupt")
    RELEASE.set()

    kinds = await _wait_for(event_service, "agent:after interrupt")
    assert kinds[0:2] == ["user:start", "ActionEvent"]
    assert kinds[-2:] == ["user:stop", "agent:after interrupt"]
