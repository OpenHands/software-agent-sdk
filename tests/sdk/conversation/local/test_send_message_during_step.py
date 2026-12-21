"""send_message() returns while a step holds the state lock and is saved after it."""

import asyncio
import threading
import time
from collections.abc import Sequence
from typing import Any, ClassVar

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
from openhands.sdk.hooks import HookConfig, HookDefinition, HookMatcher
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
from tests.command_utils import python_command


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


def _queued_texts(conversation: LocalConversation) -> list[str]:
    texts = []
    for queued in conversation.state.queued_messages:
        content = queued.message.content[0]
        assert isinstance(content, TextContent)
        texts.append(content.text)
    return texts


def _queue_during_tool(conversation: LocalConversation, *texts: str) -> float:
    assert GATE.started.wait(TOOL_TIMEOUT_SECS)
    start = time.monotonic()
    for text in texts:
        conversation.send_message(text, delivery="queue")
    return time.monotonic() - start


@pytest.mark.parametrize("iteration_limit", [2, 500])
def test_run_queued_messages_wait_for_the_turn_and_start_one_turn_each(
    tmp_path, iteration_limit
):
    llm = TestLLM.from_messages(
        [_tool_call_message(), _text("answered"), _text("one"), _text("two")]
    )
    conversation = _conversation(tmp_path, llm)
    conversation.max_iteration_per_run = iteration_limit
    conversation.send_message("start")
    runner, errors = _run_in_thread(conversation)

    elapsed = _queue_during_tool(conversation, "q1", "q2")

    GATE.release.set()
    runner.join(TOOL_TIMEOUT_SECS)
    assert not errors
    assert elapsed < SEND_BUDGET_SECS
    assert _trace(conversation) == [
        "user:start",
        "ActionEvent",
        "ObservationEvent",
        "agent:answered",
        "user:q1",
        "agent:one",
        "user:q2",
        "agent:two",
    ]
    assert conversation.state.queued_messages == []
    assert conversation.state.execution_status == ConversationExecutionStatus.FINISHED


@pytest.mark.asyncio
@pytest.mark.parametrize("iteration_limit", [2, 500])
async def test_arun_queued_message_starts_the_next_turn(tmp_path, iteration_limit):
    llm = TestLLM.from_messages([_tool_call_message(), _text("answered"), _text("one")])
    conversation = _conversation(tmp_path, llm)
    conversation.max_iteration_per_run = iteration_limit
    conversation.send_message("start")

    async def queue() -> None:
        await asyncio.to_thread(_queue_during_tool, conversation, "q1")
        GATE.release.set()

    await asyncio.gather(conversation.arun(), queue())

    assert _trace(conversation) == [
        "user:start",
        "ActionEvent",
        "ObservationEvent",
        "agent:answered",
        "user:q1",
        "agent:one",
    ]
    assert conversation.state.queued_messages == []


def test_queue_with_no_turn_in_progress_sends_now(tmp_path):
    conversation = _conversation(tmp_path, TestLLM.from_messages([_text("unused")]))

    assert conversation.queue_message("hello") is None

    assert _trace(conversation) == ["user:hello"]
    assert conversation.state.queued_messages == []


def test_run_queued_message_is_held_when_the_turn_fails(tmp_path):
    llm = _GatedLLM.from_messages([_text("unused")])
    conversation = _conversation(tmp_path, llm)
    conversation.send_message("start")
    runner, errors = _run_in_thread(conversation)

    _queue_during_tool(conversation, "later")

    GATE.release.set()
    runner.join(TOOL_TIMEOUT_SECS)
    assert len(errors) == 1 and isinstance(errors[0], ConversationRunError)
    assert "user:later" not in _trace(conversation)
    assert _queued_texts(conversation) == ["later"]
    assert conversation.state.execution_status == ConversationExecutionStatus.ERROR


def test_queue_joins_the_held_messages_instead_of_sending_now(tmp_path):
    llm = _GatedLLM.from_messages([_text("unused")])
    conversation = _conversation(tmp_path, llm)
    conversation.send_message("start")
    runner, errors = _run_in_thread(conversation)
    _queue_during_tool(conversation, "later")
    GATE.release.set()
    runner.join(TOOL_TIMEOUT_SECS)
    assert conversation.state.execution_status == ConversationExecutionStatus.ERROR

    assert conversation.queue_message("after that") is not None

    assert _queued_texts(conversation) == ["later", "after that"]
    assert "user:after that" not in _trace(conversation)


def test_queue_does_not_answer_an_open_question(tmp_path, monkeypatch):
    from openhands.sdk.conversation.impl import local_conversation

    conversation = _conversation(tmp_path, TestLLM.from_messages([_text("unused")]))
    monkeypatch.setattr(
        local_conversation, "find_pending_ask_back", lambda events: object()
    )

    assert conversation.queue_message("after you hear back") is not None

    assert _queued_texts(conversation) == ["after you hear back"]
    assert _trace(conversation) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("use_arun", [False, True])
async def test_stop_hooks_decide_before_a_queued_turn_at_the_limit(tmp_path, use_arun):
    calls = tmp_path / "stop-hook-calls"
    deny_first = python_command(
        "from pathlib import Path; import sys; "
        f"calls = Path({str(calls)!r}); first = not calls.exists(); "
        "calls.write_text(calls.read_text() + 'x' if not first else 'x'); "
        "print('fix the tests', file=sys.stderr); sys.exit(2 if first else 0)"
    )
    llm = TestLLM.from_messages([_tool_call_message(), _text("answered")])
    conversation = Conversation(
        agent=Agent(llm=llm, tools=[Tool(name=_StepHoldTool.name)]),
        workspace=str(tmp_path),
        visualizer=None,
        hook_config=HookConfig(
            stop=[HookMatcher(hooks=[HookDefinition(command=deny_first)])]
        ),
    )
    assert isinstance(conversation, LocalConversation)
    conversation.max_iteration_per_run = 2
    conversation.send_message("start")

    async def queue() -> None:
        await asyncio.to_thread(_queue_during_tool, conversation, "q1")
        GATE.release.set()

    if use_arun:
        await asyncio.gather(conversation.arun(), queue())
    else:
        runner, _ = _run_in_thread(conversation)
        await queue()
        await asyncio.to_thread(runner.join, TOOL_TIMEOUT_SECS)

    assert calls.read_text() == "x"
    trace = _trace(conversation)
    assert "user:q1" not in trace
    assert "fix the tests" in trace[-1]
    assert _queued_texts(conversation) == ["q1"]
    assert conversation.state.execution_status == ConversationExecutionStatus.ERROR


def test_run_queued_message_removed_or_sent_now_during_a_step(tmp_path):
    llm = TestLLM.from_messages([_tool_call_message(), _text("answered")])
    conversation = _conversation(tmp_path, llm)
    conversation.send_message("start")
    runner, errors = _run_in_thread(conversation)
    assert GATE.started.wait(TOOL_TIMEOUT_SECS)
    dropped = conversation.queue_message("drop me")
    sent = conversation.queue_message("now please")
    assert dropped is not None and sent is not None

    assert conversation.state.queued_messages == []
    assert [q.id for q in conversation.queued_messages] == [dropped.id, sent.id]

    start = time.monotonic()
    assert conversation.remove_queued_message(dropped.id)
    assert [q.id for q in conversation.queued_messages] == [sent.id]
    assert conversation.send_queued_message_now(sent.id)
    assert conversation.queued_messages == []
    assert not conversation.remove_queued_message(dropped.id)
    assert not conversation.remove_queued_message("no-such-id")
    elapsed = time.monotonic() - start

    GATE.release.set()
    runner.join(TOOL_TIMEOUT_SECS)
    assert not errors
    assert elapsed < SEND_BUDGET_SECS
    assert _trace(conversation) == [
        "user:start",
        "ActionEvent",
        "ObservationEvent",
        "user:now please",
        "agent:answered",
    ]
    assert conversation.state.queued_messages == []


def test_queued_messages_survive_reload(tmp_path):
    llm = TestLLM.from_messages([_text("unused")])
    agent = Agent(llm=llm, tools=[Tool(name=_StepHoldTool.name)])
    conversation = Conversation(
        agent=agent,
        workspace=str(tmp_path),
        persistence_dir=str(tmp_path / "conversations"),
        visualizer=None,
    )
    assert isinstance(conversation, LocalConversation)
    with conversation.state:
        conversation.state.transition(ConversationExecutionStatus.RUNNING, "test")
    queued = conversation.queue_message("after restart")
    assert queued is not None
    conversation_id = conversation.id
    conversation.close()

    reloaded = Conversation(
        agent=agent,
        workspace=str(tmp_path),
        persistence_dir=str(tmp_path / "conversations"),
        conversation_id=conversation_id,
        visualizer=None,
    )

    assert isinstance(reloaded, LocalConversation)
    assert [q.id for q in reloaded.state.queued_messages] == [queued.id]
    assert _queued_texts(reloaded) == ["after restart"]
