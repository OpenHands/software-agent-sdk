"""pause() returns while a step holds the state lock and takes effect after it."""

import asyncio
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from typing import Any, ClassVar

import pytest

from openhands.sdk.agent import Agent
from openhands.sdk.conversation import Conversation
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import (
    ActionEvent,
    MessageEvent,
    ObservationEvent,
    PauseEvent,
)
from openhands.sdk.llm import Message, MessageToolCall, TextContent
from openhands.sdk.llm.utils.metrics import Metrics
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import (
    Action,
    Observation,
    Tool,
    ToolDefinition,
    ToolExecutor,
    register_tool,
)


# Longer than the assertions below, so a blocked pause() fails them instead of
# hanging the suite.
TOOL_TIMEOUT_SECS = 5.0
PAUSE_BUDGET_SECS = 2.0


class _Gate:
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def block(self) -> None:
        self.started.set()
        self.release.wait(TOOL_TIMEOUT_SECS)


GATE = _Gate()


class _PauseStepHoldAction(Action):
    pass


class _PauseStepHoldObservation(Observation):
    @property
    def to_llm_content(self) -> Sequence[TextContent]:
        return [TextContent(text="unblocked")]


class _PauseStepHoldExecutor(
    ToolExecutor[_PauseStepHoldAction, _PauseStepHoldObservation]
):
    def __call__(
        self, action: _PauseStepHoldAction, conversation=None
    ) -> _PauseStepHoldObservation:
        GATE.block()
        return _PauseStepHoldObservation()


class _PauseStepHoldTool(
    ToolDefinition[_PauseStepHoldAction, _PauseStepHoldObservation]
):
    name: ClassVar[str] = "pause_block_until_released"

    @classmethod
    def create(cls, conv_state=None, **params) -> Sequence["_PauseStepHoldTool"]:
        return [
            cls(
                description="Blocks until the test releases it",
                action_type=_PauseStepHoldAction,
                observation_type=_PauseStepHoldObservation,
                executor=_PauseStepHoldExecutor(),
            )
        ]


register_tool(_PauseStepHoldTool.name, _PauseStepHoldTool)


class _GatedFirstCallLLM(TestLLM):
    """Blocks inside the first LLM call, then answers as scripted."""

    def completion(self, messages, tools=None, **kwargs: Any):  # type: ignore[override]
        if self.call_count == 0:
            GATE.block()
        return super().completion(messages, tools, **kwargs)


def _tool_call_message() -> Message:
    return Message(
        role="assistant",
        content=[TextContent(text="")],
        tool_calls=[
            MessageToolCall(
                id="call_1",
                name=_PauseStepHoldTool.name,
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
    agent = Agent(llm=llm, tools=[Tool(name=_PauseStepHoldTool.name)])
    conversation = Conversation(agent=agent, workspace=str(tmp_path), visualizer=None)
    assert isinstance(conversation, LocalConversation)
    return conversation


def _timed_pause(conversation: LocalConversation, times: int = 1) -> float:
    start = time.monotonic()
    for _ in range(times):
        conversation.pause()
    return time.monotonic() - start


def _trace(conversation: LocalConversation) -> list[str]:
    trace = []
    for event in conversation.state.events:
        if isinstance(event, MessageEvent):
            content = event.llm_message.content[0]
            assert isinstance(content, TextContent)
            trace.append(f"{event.source}:{content.text}")
        elif isinstance(event, (ActionEvent, ObservationEvent, PauseEvent)):
            trace.append(type(event).__name__)
    return trace


def _status(conversation: LocalConversation) -> ConversationExecutionStatus:
    return conversation.state.execution_status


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


def test_run_pause_does_not_wait_for_tool(tmp_path):
    llm = TestLLM.from_messages([_tool_call_message(), _text("answered")])
    conversation = _conversation(tmp_path, llm)
    conversation.send_message("start")
    runner, errors = _run_in_thread(conversation)
    assert GATE.started.wait(TOOL_TIMEOUT_SECS)

    elapsed = _timed_pause(conversation)

    assert elapsed < PAUSE_BUDGET_SECS
    assert conversation.pause_pending
    assert _status(conversation) == ConversationExecutionStatus.RUNNING
    GATE.release.set()
    runner.join(TOOL_TIMEOUT_SECS)
    assert not runner.is_alive()
    assert not errors
    assert _status(conversation) == ConversationExecutionStatus.PAUSED
    assert not conversation.pause_pending
    assert _trace(conversation) == [
        "user:start",
        "ActionEvent",
        "ObservationEvent",
        "PauseEvent",
    ]
    assert llm.call_count == 1

    conversation.run()
    assert _status(conversation) == ConversationExecutionStatus.FINISHED
    assert llm.call_count == 2
    assert _trace(conversation)[-1] == "agent:answered"


@pytest.mark.asyncio
async def test_arun_pause_does_not_wait_for_tool(tmp_path):
    llm = TestLLM.from_messages([_tool_call_message(), _text("answered")])
    conversation = _conversation(tmp_path, llm)
    conversation.send_message("start")
    observed: dict[str, Any] = {}

    async def pause_during_tool() -> None:
        assert await asyncio.to_thread(GATE.started.wait, TOOL_TIMEOUT_SECS)
        observed["elapsed"] = await asyncio.to_thread(_timed_pause, conversation)
        observed["status"] = _status(conversation)
        GATE.release.set()

    await asyncio.gather(conversation.arun(), pause_during_tool())

    assert observed["elapsed"] < PAUSE_BUDGET_SECS
    assert observed["status"] == ConversationExecutionStatus.RUNNING
    assert _status(conversation) == ConversationExecutionStatus.PAUSED
    assert _trace(conversation) == [
        "user:start",
        "ActionEvent",
        "ObservationEvent",
        "PauseEvent",
    ]
    assert llm.call_count == 1

    await conversation.arun()
    assert _status(conversation) == ConversationExecutionStatus.FINISHED
    assert llm.call_count == 2


def test_run_repeated_pause_during_tool_records_one_event(tmp_path):
    llm = TestLLM.from_messages([_tool_call_message(), _text("answered")])
    conversation = _conversation(tmp_path, llm)
    conversation.send_message("start")
    runner, _ = _run_in_thread(conversation)
    assert GATE.started.wait(TOOL_TIMEOUT_SECS)

    elapsed = _timed_pause(conversation, times=3)

    GATE.release.set()
    runner.join(TOOL_TIMEOUT_SECS)
    conversation.pause()
    assert elapsed < PAUSE_BUDGET_SECS
    assert _trace(conversation).count("PauseEvent") == 1
    assert _status(conversation) == ConversationExecutionStatus.PAUSED


def test_run_pause_pending_when_the_step_finishes_the_run(tmp_path):
    llm = TestLLM.from_messages([_tool_call_message(), _text("answered")])
    conversation = _conversation(tmp_path, llm)
    conversation.send_message("start")
    runner, _ = _run_in_thread(conversation)
    assert GATE.started.wait(TOOL_TIMEOUT_SECS)
    conversation.pause()
    GATE.release.set()
    runner.join(TOOL_TIMEOUT_SECS)
    conversation.run()
    assert _status(conversation) == ConversationExecutionStatus.FINISHED

    conversation.pause()
    assert not conversation.pause_pending
    assert _status(conversation) == ConversationExecutionStatus.FINISHED


def test_pause_when_idle_pauses_at_once(tmp_path):
    conversation = _conversation(tmp_path, TestLLM.from_messages([_text("unused")]))

    elapsed = _timed_pause(conversation)

    assert elapsed < PAUSE_BUDGET_SECS
    assert not conversation.pause_pending
    assert _status(conversation) == ConversationExecutionStatus.PAUSED
    assert _trace(conversation) == ["PauseEvent"]


def test_run_pause_during_llm_call_stops_before_the_next_step(tmp_path):
    llm = _GatedFirstCallLLM.from_messages([_tool_call_message(), _text("answered")])
    conversation = _conversation(tmp_path, llm)
    conversation.send_message("start")
    runner, errors = _run_in_thread(conversation)
    assert GATE.started.wait(TOOL_TIMEOUT_SECS)

    elapsed = _timed_pause(conversation)

    GATE.release.set()
    runner.join(TOOL_TIMEOUT_SECS)
    assert not runner.is_alive()
    assert not errors
    assert elapsed < PAUSE_BUDGET_SECS
    assert _status(conversation) == ConversationExecutionStatus.PAUSED
    assert _trace(conversation).count("PauseEvent") == 1
    assert llm.call_count == 1


@pytest.mark.asyncio
async def test_arun_pause_during_llm_call_pauses_at_once(tmp_path):
    llm = _GatedFirstCallLLM.from_messages([_tool_call_message(), _text("answered")])
    conversation = _conversation(tmp_path, llm)
    conversation.send_message("start")
    observed: dict[str, Any] = {}

    async def pause_during_llm() -> None:
        assert await asyncio.to_thread(GATE.started.wait, TOOL_TIMEOUT_SECS)
        observed["elapsed"] = await asyncio.to_thread(_timed_pause, conversation)
        observed["status"] = _status(conversation)
        GATE.release.set()

    await asyncio.gather(conversation.arun(), pause_during_llm())

    assert observed["elapsed"] < PAUSE_BUDGET_SECS
    assert observed["status"] == ConversationExecutionStatus.PAUSED
    assert _status(conversation) == ConversationExecutionStatus.PAUSED
    assert _trace(conversation).count("PauseEvent") == 1
    assert llm.call_count == 1


@pytest.mark.parametrize("use_async", [False, True])
@pytest.mark.parametrize("hold", ["pause", "budget"])
@pytest.mark.parametrize("iteration_limit", [1, 2])
def test_finished_turn_keeps_queue_until_resumed(
    tmp_path, use_async, hold, iteration_limit
):
    llm = _GatedFirstCallLLM.from_messages([_text("done"), _text("next answer")])
    conversation = _conversation(tmp_path, llm)
    conversation.max_iteration_per_run = iteration_limit
    conversation.max_budget_per_run = 1.0

    def run():
        if use_async:
            asyncio.run(conversation.arun())
        else:
            conversation.run()

    try:
        conversation.send_message("first")
        if hold == "budget":
            conversation.conversation_stats.usage_to_metrics["spend"] = Metrics(
                accumulated_cost=1.0
            )
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(run)
            assert GATE.started.wait(TOOL_TIMEOUT_SECS)
            queued = conversation.queue_message("next")
            assert queued is not None
            if hold == "pause":
                conversation.pause()
            GATE.release.set()
            running.result(timeout=TOOL_TIMEOUT_SECS)

        assert _status(conversation) == ConversationExecutionStatus.FINISHED
        assert llm.call_count == 1
        assert conversation.queued_messages == [queued]
        assert "user:next" not in _trace(conversation)

        if hold == "budget":
            conversation.max_budget_per_run = 2.0
        run()
        assert conversation.queued_messages == []
        assert _trace(conversation)[-2:] == ["user:next", "agent:next answer"]
    finally:
        conversation.close()
