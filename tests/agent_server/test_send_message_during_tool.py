"""POST /events (EventService.send_message) does not wait for a running tool."""

import asyncio
import threading
import time
from collections.abc import Sequence
from typing import ClassVar

import pytest
import pytest_asyncio

from openhands.agent_server.conversation_service import ConversationService
from openhands.sdk import Tool
from openhands.sdk.event import ActionEvent, MessageEvent, ObservationEvent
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
