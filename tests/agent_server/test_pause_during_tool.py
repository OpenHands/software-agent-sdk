"""POST /pause (EventService.pause) does not wait for a running tool."""

import asyncio
import threading
import time
from collections.abc import Sequence
from typing import ClassVar

import pytest
import pytest_asyncio

from openhands.agent_server.conversation_service import ConversationService
from openhands.sdk import Tool
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import ActionEvent, ObservationEvent, PauseEvent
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
PAUSE_BUDGET_SECS = 2.0
STARTED = threading.Event()
RELEASE = threading.Event()


class _PauseServerHoldAction(Action):
    pass


class _PauseServerHoldObservation(Observation):
    @property
    def to_llm_content(self) -> Sequence[TextContent]:
        return [TextContent(text="unblocked")]


class _PauseServerHoldExecutor(
    ToolExecutor[_PauseServerHoldAction, _PauseServerHoldObservation]
):
    def __call__(
        self, action: _PauseServerHoldAction, conversation=None
    ) -> _PauseServerHoldObservation:
        STARTED.set()
        RELEASE.wait(TOOL_TIMEOUT_SECS)
        return _PauseServerHoldObservation()


class _PauseServerHoldTool(
    ToolDefinition[_PauseServerHoldAction, _PauseServerHoldObservation]
):
    name: ClassVar[str] = "agent_server_pause_block_until_released"

    @classmethod
    def create(cls, conv_state=None, **params) -> Sequence["_PauseServerHoldTool"]:
        return [
            cls(
                description="Blocks until the test releases it",
                action_type=_PauseServerHoldAction,
                observation_type=_PauseServerHoldObservation,
                executor=_PauseServerHoldExecutor(),
            )
        ]


register_tool(_PauseServerHoldTool.name, _PauseServerHoldTool)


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


@pytest.mark.parametrize(
    ("goal", "pause_count"),
    [(False, 6), (True, 1), (True, 6)],
    ids=["ordinary", "goal", "concurrent-goal-pauses"],
)
async def test_pause_returns_while_tool_runs(
    conversation_service, tmp_path, goal, pause_count
):
    (tmp_path / "ws").mkdir()
    llm = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[TextContent(text="")],
                tool_calls=[
                    MessageToolCall(
                        id="call_1",
                        name=_PauseServerHoldTool.name,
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
        usage_id="pause-during-tool",
        tools=[Tool(name=_PauseServerHoldTool.name)],
        initial_text=None if goal else "start",
    )
    event_service = await conversation_service.get_event_service(info.id)
    assert event_service is not None
    judge = TestLLM.from_messages(
        [text_message('{"score": 1, "complete": true, "missing": ""}')],
        usage_id="pause-judge",
    )
    if goal:
        await event_service.start_goal_loop("start", judge_llm=judge)
    else:
        await event_service.run()
    goal_task = event_service._goal_loop_task
    assert await asyncio.to_thread(STARTED.wait, TOOL_TIMEOUT_SECS)
    run_task = event_service._run_task
    assert run_task is not None

    start = time.monotonic()
    try:
        await asyncio.gather(
            *(
                conversation_service.pause_conversation(info.id)
                for _ in range(pause_count)
            )
        )
        elapsed = time.monotonic() - start
        status_while_running = (
            await conversation_service.get_conversation(info.id)
        ).execution_status
    finally:
        RELEASE.set()

    conversation = event_service.get_conversation()
    await asyncio.wait_for(run_task, timeout=10)
    if goal_task is not None:
        await asyncio.wait_for(asyncio.wait({goal_task}), timeout=10)

    assert elapsed < PAUSE_BUDGET_SECS
    assert status_while_running == ConversationExecutionStatus.RUNNING
    assert conversation.state.execution_status == ConversationExecutionStatus.PAUSED
    events = list(conversation.state.events)
    assert sum(isinstance(e, PauseEvent) for e in events) == 1
    assert sum(isinstance(e, ActionEvent) for e in events) == 1
    assert sum(isinstance(e, ObservationEvent) for e in events) == 1
    assert llm.call_count == 1

    if goal:
        assert goal_task is not None and goal_task.cancelled()
        assert conversation.state.goal is not None
        assert conversation.state.goal["status"] == "interrupted"
        assert judge.call_count == 0
        assert event_service._goal_loop_task is None
        assert event_service._run_session_pins == 0
        assert event_service._run_session_slot is None

        await event_service.resume_goal_loop(judge_llm=judge)
        resumed_goal = event_service._goal_loop_task
        assert resumed_goal is not None
        await asyncio.wait_for(resumed_goal, timeout=10)
        assert conversation.state.goal["status"] == "complete"
        assert judge.call_count == 1
    else:
        await event_service.run()
        resumed_run = event_service._run_task
        assert resumed_run is not None
        await asyncio.wait_for(resumed_run, timeout=10)
    assert conversation.state.execution_status == ConversationExecutionStatus.FINISHED
    assert llm.call_count == 2
    assert sum(isinstance(e, ActionEvent) for e in conversation.state.events) == 1
    assert event_service._run_session_pins == 0
    assert event_service._run_session_slot is None


async def test_cancel_goal_before_first_tick_without_wait(
    conversation_service, tmp_path
):
    (tmp_path / "ws").mkdir()
    llm = TestLLM.from_messages([text_message("answered")])
    judge = TestLLM.from_messages([text_message('{"score": 1, "complete": true}')])
    info = await start_conversation_with_test_llm(
        conversation_service,
        parent_llm=llm,
        workspace_dir=str(tmp_path / "ws"),
        usage_id="cancel-goal",
        initial_text=None,
    )
    event_service = await conversation_service.get_event_service(info.id)
    assert event_service is not None
    semaphore = asyncio.Semaphore(1)
    event_service._run_semaphore = semaphore

    await event_service.start_goal_loop("start", judge_llm=judge)
    task = event_service._goal_loop_task
    assert task is not None
    assert await event_service.stop_goal_loop(wait=False)
    await asyncio.wait_for(asyncio.wait({task}), timeout=10)

    assert task.cancelled()
    assert event_service.get_conversation().state.goal is None
    assert event_service._goal_loop_task is None
    assert event_service._run_session_pins == 0
    assert not semaphore.locked()
    assert llm.call_count == 0
    assert judge.call_count == 0
