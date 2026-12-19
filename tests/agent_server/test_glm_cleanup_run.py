"""GLM cleanup on a real server run: the agent's answer is repaired before it
is stored, and only in conversations started with the Intelligent interface
on."""

import asyncio
import time

import pytest
import pytest_asyncio

from openhands.agent_server import outward_cleanup
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.persistence import PersistedSettings, ServerStores
from openhands.sdk.event import MessageEvent
from openhands.sdk.llm import TextContent
from openhands.sdk.testing import TestLLM
from tests.agent_server.stress.scripts import (
    start_conversation_with_test_llm,
    text_message,
)


@pytest_asyncio.fixture
async def conversation_service(tmp_path, server_stores: ServerStores):
    persist = tmp_path / "persist"
    persist.mkdir()
    service = ConversationService(conversations_dir=persist, stores=server_stores)
    async with service:
        yield service


@pytest.fixture
def helper(monkeypatch) -> list[str]:
    """The Helper's cleanup calls; each repairs the mojibake."""
    asked: list[str] = []

    async def fake(_stores, purpose, _system, user, **_kwargs):
        asked.append(purpose)
        return "ok 👍"

    monkeypatch.setattr(outward_cleanup, "ask_helper", fake)
    monkeypatch.setattr(outward_cleanup, "is_glm", lambda _model: True)
    return asked


async def _answer(service: ConversationService, tmp_path) -> str:
    (tmp_path / "ws").mkdir()
    info = await start_conversation_with_test_llm(
        service,
        parent_llm=TestLLM.from_messages([text_message("ok ðŸ‘")]),
        workspace_dir=str(tmp_path / "ws"),
        usage_id="glm-cleanup",
        initial_text="hi",
    )
    event_service = await service.get_event_service(info.id)
    assert event_service is not None
    await event_service.run()
    conversation = event_service.get_conversation()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        for event in conversation.state.events:
            if isinstance(event, MessageEvent) and event.source == "agent":
                content = event.llm_message.content[0]
                assert isinstance(content, TextContent)
                return content.text
        await asyncio.sleep(0.05)
    raise AssertionError("no answer")


@pytest.mark.asyncio
async def test_glm_answer_is_repaired_on_a_server_run(
    conversation_service, server_stores, helper, tmp_path
):
    server_stores.settings.save(
        PersistedSettings(experimental_features={"intelligent_ui": True})
    )
    assert await _answer(conversation_service, tmp_path) == "ok 👍"
    assert helper == ["cleanup"]


@pytest.mark.asyncio
async def test_no_cleanup_in_a_conversation_started_with_the_switch_off(
    conversation_service, helper, tmp_path
):
    assert await _answer(conversation_service, tmp_path) == "ok ðŸ‘"
    assert helper == []
