"""A message sent again under its sender-chosen ``message_id`` is saved once."""

import asyncio
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio

from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.event_service import EventService, RunSlot
from openhands.agent_server.exceptions import ConversationRunLimitExceeded
from openhands.agent_server.models import SendMessageRequest, StartConversationRequest
from openhands.sdk import Agent
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import MessageEvent
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import Tool
from openhands.sdk.workspace import LocalWorkspace
from tests.agent_server.stress.scripts import (
    placeholder_llm,
    start_conversation_with_test_llm,
    text_message,
)
from tests.sdk.conversation.local.test_send_message_during_step import (
    GATE,
    SEND_BUDGET_SECS,
    TOOL_TIMEOUT_SECS,
    _StepHoldTool,
    _tool_call_message,
)


@pytest_asyncio.fixture
async def conversation_service(tmp_path):
    (tmp_path / "ws").mkdir()
    async with ConversationService(conversations_dir=tmp_path / "persist") as service:
        yield service


def _user(text: str) -> Message:
    return Message(role="user", content=[TextContent(text=text)])


def _messages(event_service: EventService) -> list[tuple[str, str]]:
    return [
        (event.source, event.id)
        for event in event_service.get_conversation().state.events
        if isinstance(event, MessageEvent)
    ]


async def _start(
    service, tmp_path, llm: TestLLM, tools: list[Tool] | None = None
) -> EventService:
    info = await start_conversation_with_test_llm(
        service,
        parent_llm=llm,
        workspace_dir=str(tmp_path / "ws"),
        usage_id="message-id",
        tools=tools,
        initial_text=None,
    )
    event_service = await service.get_event_service(info.id)
    assert event_service is not None
    return event_service


async def test_resend_after_the_run_saves_and_runs_nothing(
    conversation_service, tmp_path
):
    llm = TestLLM.from_messages([text_message("answered")])
    event_service = await _start(conversation_service, tmp_path, llm)
    message_id = uuid4()

    await event_service.send_message(_user("hi"), run=True, message_id=message_id)
    await event_service.wait_for_run_completion(timeout=10)
    before = _messages(event_service)
    await event_service.send_message(_user("hi"), run=True, message_id=message_id)

    assert before[0] == ("user", str(message_id))
    assert [source for source, _ in before] == ["user", "agent"]
    assert _messages(event_service) == before
    assert event_service._run_task is None
    assert llm.call_count == 1


async def test_resend_starts_the_run_the_first_try_could_not(
    conversation_service, tmp_path
):
    llm = TestLLM.from_messages([text_message("answered")])
    event_service = await _start(conversation_service, tmp_path, llm)
    event_service._run_semaphore = asyncio.Semaphore(1)
    message_id = uuid4()

    with await RunSlot.acquire(event_service._run_semaphore):
        for _ in range(2):
            with pytest.raises(ConversationRunLimitExceeded):
                await event_service.send_message(
                    _user("hi"), run=True, message_id=message_id
                )
    assert _messages(event_service) == [("user", str(message_id))]

    await event_service.send_message(_user("hi"), run=True, message_id=message_id)
    status = await event_service.wait_for_run_completion(timeout=10)

    assert status == ConversationExecutionStatus.FINISHED
    assert [source for source, _ in _messages(event_service)] == ["user", "agent"]


async def test_initial_message_keeps_its_id(
    conversation_service, tmp_path, monkeypatch
):
    monkeypatch.setattr(EventService, "run", AsyncMock())
    message_id = uuid4()
    info, _ = await conversation_service.start_conversation(
        StartConversationRequest(
            agent=Agent(llm=placeholder_llm("message-id"), tools=[]),
            workspace=LocalWorkspace(working_dir=str(tmp_path / "ws")),
            initial_message=SendMessageRequest(
                content=[TextContent(text="hi")], message_id=message_id
            ),
            autotitle=False,
        )
    )
    event_service = await conversation_service.get_event_service(info.id)
    assert event_service is not None

    await event_service.send_message(_user("hi"), message_id=message_id)

    assert _messages(event_service) == [("user", str(message_id))]


async def test_resend_of_a_handled_message_leaves_a_later_one_alone(
    conversation_service, tmp_path
):
    """Resending A after its run must not start a run for B, saved without one."""
    llm = TestLLM.from_messages([text_message("answered A"), text_message("B")])
    event_service = await _start(conversation_service, tmp_path, llm)
    a_id, b_id = uuid4(), uuid4()

    await event_service.send_message(_user("A"), run=True, message_id=a_id)
    await event_service.wait_for_run_completion(timeout=10)
    await event_service.send_message(_user("B"), run=False, message_id=b_id)
    await event_service.send_message(_user("A"), run=True, message_id=a_id)

    assert event_service._run_task is None
    assert llm.call_count == 1
    assert _messages(event_service)[-1] == ("user", str(b_id))


@pytest.mark.parametrize("pause_first", [True, False])
async def test_resend_leaves_a_paused_conversation_paused(
    conversation_service, tmp_path, pause_first
):
    """A resend never overrides a stop, whichever came first; ``/run`` does."""
    llm = TestLLM.from_messages([text_message("answered")])
    event_service = await _start(conversation_service, tmp_path, llm)
    event_service._run_semaphore = asyncio.Semaphore(1)
    message_id = uuid4()

    if pause_first:
        await event_service.pause()
    with await RunSlot.acquire(event_service._run_semaphore):
        with pytest.raises(ConversationRunLimitExceeded):
            await event_service.send_message(
                _user("hi"), run=True, message_id=message_id
            )
    if not pause_first:
        await event_service.pause()
    await event_service.send_message(_user("hi"), run=True, message_id=message_id)
    assert event_service._run_task is None
    assert llm.call_count == 0

    await event_service.run()
    status = await event_service.wait_for_run_completion(timeout=10)
    assert status == ConversationExecutionStatus.FINISHED
    assert [source for source, _ in _messages(event_service)] == ["user", "agent"]


async def test_resend_during_a_running_step_returns_at_once(
    conversation_service, tmp_path
):
    """The step holds the state lock, which the resend must not wait for."""
    llm = TestLLM.from_messages([_tool_call_message(), text_message("answered")])
    tools = [Tool(name=_StepHoldTool.name)]
    event_service = await _start(conversation_service, tmp_path, llm, tools)
    message_id = uuid4()
    GATE.started.clear()
    GATE.release.clear()
    try:
        await event_service.send_message(_user("hi"), run=True, message_id=message_id)
        assert await asyncio.to_thread(GATE.started.wait, TOOL_TIMEOUT_SECS)
        async with asyncio.timeout(SEND_BUDGET_SECS):
            await event_service.send_message(
                _user("hi"), run=True, message_id=message_id
            )
    finally:
        GATE.release.set()
    await event_service.wait_for_run_completion(timeout=10)

    assert llm.call_count == 2
    assert _messages(event_service)[0] == ("user", str(message_id))
