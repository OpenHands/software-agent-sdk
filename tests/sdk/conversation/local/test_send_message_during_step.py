"""send_message() returns while a step holds the state lock and is saved after it."""

import asyncio
import threading
import time
from collections.abc import Sequence
from typing import Any, ClassVar
from uuid import uuid4

import pytest

from openhands.sdk.agent import Agent
from openhands.sdk.conversation import Conversation
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import (
    ActionEvent,
    AgentErrorEvent,
    InterruptEvent,
    MessageEvent,
    ObservationEvent,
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


# Longer than the assertions below, so a blocked send_message fails them
# instead of hanging the suite.
TOOL_TIMEOUT_SECS = 5.0
SEND_BUDGET_SECS = 2.0


class _Gate:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def block(self) -> None:
        self.started.set()
        self.release.wait(TOOL_TIMEOUT_SECS)


GATE = _Gate()


class _StepHoldAction(Action):
    pass


class _StepHoldObservation(Observation):
    @property
    def to_llm_content(self) -> Sequence[TextContent]:
        return [TextContent(text="unblocked")]


class _StepHoldExecutor(ToolExecutor[_StepHoldAction, _StepHoldObservation]):
    def __call__(
        self, action: _StepHoldAction, conversation=None
    ) -> _StepHoldObservation:
        GATE.block()
        return _StepHoldObservation()


class _StepHoldTool(ToolDefinition[_StepHoldAction, _StepHoldObservation]):
    name: ClassVar[str] = "block_until_released"

    @classmethod
    def create(cls, conv_state=None, **params) -> Sequence["_StepHoldTool"]:
        return [
            cls(
                description="Blocks until the test releases it",
                action_type=_StepHoldAction,
                observation_type=_StepHoldObservation,
                executor=_StepHoldExecutor(),
            )
        ]


register_tool(_StepHoldTool.name, _StepHoldTool)


class _GatedLLM(TestLLM):
    """Blocks inside the LLM call, then fails it."""

    def completion(self, messages, tools=None, **kwargs: Any):  # type: ignore[override]
        GATE.block()
        raise RuntimeError("boom")


def _tool_call_message() -> Message:
    return Message(
        role="assistant",
        content=[TextContent(text="")],
        tool_calls=[
            MessageToolCall(
                id="call_1",
                name=_StepHoldTool.name,
                arguments="{}",
                origin="completion",
            )
        ],
    )


def _text(text: str) -> Message:
    return Message(role="assistant", content=[TextContent(text=text)])


@pytest.fixture(autouse=True)
def _fresh_gate():
    GATE.started.clear()
    GATE.release.clear()
    yield
    GATE.release.set()


def _conversation(tmp_path, llm: TestLLM) -> LocalConversation:
    agent = Agent(llm=llm, tools=[Tool(name=_StepHoldTool.name)])
    conversation = Conversation(agent=agent, workspace=str(tmp_path), visualizer=None)
    assert isinstance(conversation, LocalConversation)
    return conversation


def _timed_send(conversation: LocalConversation, text: str) -> float:
    start = time.monotonic()
    conversation.send_message(text)
    return time.monotonic() - start


def _trace(conversation: LocalConversation) -> list[str]:
    trace = []
    for event in conversation.state.events:
        if isinstance(event, MessageEvent):
            content = event.llm_message.content[0]
            assert isinstance(content, TextContent)
            trace.append(f"{event.source}:{content.text}")
        elif isinstance(event, (ActionEvent, ObservationEvent, AgentErrorEvent)):
            trace.append(type(event).__name__)
        elif isinstance(event, InterruptEvent):
            trace.append("InterruptEvent")
    return trace


def _run_in_thread(conversation: LocalConversation) -> tuple[threading.Thread, list]:
    errors: list[BaseException] = []

    def target() -> None:
        try:
            conversation.run()
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    thread = threading.Thread(target=target)
    thread.start()
    return thread, errors


def test_message_sent_twice_during_a_step_is_saved_once(tmp_path):
    llm = TestLLM.from_messages([_tool_call_message(), _text("answered")])
    conversation = _conversation(tmp_path, llm)
    conversation.send_message("start")
    runner, errors = _run_in_thread(conversation)
    assert GATE.started.wait(TOOL_TIMEOUT_SECS)

    message_id = uuid4()
    conversation.send_message("follow-up", message_id=message_id)
    conversation.send_message("follow-up", message_id=message_id)

    GATE.release.set()
    runner.join(TOOL_TIMEOUT_SECS)
    assert not errors
    assert _trace(conversation).count("user:follow-up") == 1
    assert str(message_id) in conversation.state.events


def test_run_send_message_does_not_wait_for_tool(tmp_path):
    llm = TestLLM.from_messages([_tool_call_message(), _text("answered")])
    conversation = _conversation(tmp_path, llm)
    conversation.send_message("start")
    runner, errors = _run_in_thread(conversation)
    assert GATE.started.wait(TOOL_TIMEOUT_SECS)

    elapsed = _timed_send(conversation, "follow-up")

    GATE.release.set()
    runner.join(TOOL_TIMEOUT_SECS)
    assert not runner.is_alive()
    assert not errors
    assert elapsed < SEND_BUDGET_SECS
    assert _trace(conversation) == [
        "user:start",
        "ActionEvent",
        "ObservationEvent",
        "user:follow-up",
        "agent:answered",
    ]
    assert llm.call_count == 2
    assert conversation.state.execution_status == ConversationExecutionStatus.FINISHED


@pytest.mark.asyncio
async def test_arun_send_message_does_not_wait_for_tool(tmp_path):
    llm = TestLLM.from_messages([_tool_call_message(), _text("answered")])
    conversation = _conversation(tmp_path, llm)
    conversation.send_message("start")

    async def follow_up() -> float:
        assert await asyncio.to_thread(GATE.started.wait, TOOL_TIMEOUT_SECS)
        elapsed = await asyncio.to_thread(_timed_send, conversation, "follow-up")
        GATE.release.set()
        return elapsed

    _, elapsed = await asyncio.gather(conversation.arun(), follow_up())

    assert elapsed < SEND_BUDGET_SECS
    assert _trace(conversation) == [
        "user:start",
        "ActionEvent",
        "ObservationEvent",
        "user:follow-up",
        "agent:answered",
    ]
    assert llm.call_count == 2
    assert conversation.state.execution_status == ConversationExecutionStatus.FINISHED


def test_run_queued_messages_keep_their_order(tmp_path):
    llm = TestLLM.from_messages([_tool_call_message(), _text("answered")])
    conversation = _conversation(tmp_path, llm)
    conversation.send_message("start")
    runner, _ = _run_in_thread(conversation)
    assert GATE.started.wait(TOOL_TIMEOUT_SECS)

    elapsed = sum(_timed_send(conversation, f"m{i}") for i in range(3))

    GATE.release.set()
    runner.join(TOOL_TIMEOUT_SECS)
    assert elapsed < SEND_BUDGET_SECS
    assert _trace(conversation)[:6] == [
        "user:start",
        "ActionEvent",
        "ObservationEvent",
        "user:m0",
        "user:m1",
        "user:m2",
    ]


def test_run_message_queued_during_failing_step_is_saved(tmp_path):
    llm = _GatedLLM.from_messages([_text("unused")])
    conversation = _conversation(tmp_path, llm)
    conversation.send_message("start")
    runner, errors = _run_in_thread(conversation)
    assert GATE.started.wait(TOOL_TIMEOUT_SECS)

    elapsed = _timed_send(conversation, "follow-up")

    GATE.release.set()
    runner.join(TOOL_TIMEOUT_SECS)
    assert elapsed < SEND_BUDGET_SECS
    assert len(errors) == 1 and isinstance(errors[0], ConversationRunError)
    assert "user:follow-up" in _trace(conversation)
    assert conversation.state.execution_status == ConversationExecutionStatus.ERROR


@pytest.mark.asyncio
async def test_arun_message_queued_before_interrupt_follows_the_cancelled_call(
    tmp_path,
):
    llm = TestLLM.from_messages([_tool_call_message(), _text("unused")])
    conversation = _conversation(tmp_path, llm)
    conversation.send_message("start")

    async def interrupt_after_send() -> None:
        assert await asyncio.to_thread(GATE.started.wait, TOOL_TIMEOUT_SECS)
        await asyncio.to_thread(_timed_send, conversation, "follow-up")
        conversation.interrupt()

    await asyncio.gather(conversation.arun(), interrupt_after_send())
    GATE.release.set()

    trace = _trace(conversation)
    assert trace[-1] == "user:follow-up"
    assert trace.index("AgentErrorEvent") < trace.index("user:follow-up")
    assert conversation.state.execution_status == ConversationExecutionStatus.PAUSED
