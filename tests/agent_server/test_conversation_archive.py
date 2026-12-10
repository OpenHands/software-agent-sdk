"""Archiving a host-local conversation: read-only history, no runtime."""

from pathlib import Path
from unittest.mock import MagicMock
from uuid import uuid4

import pytest

from openhands.agent_server.config import Config
from openhands.agent_server.conversation_registry import ConversationRegistry
from openhands.agent_server.conversation_router import (
    get_conversation_agent_final_response,
)
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.event_router import refuse_archived
from openhands.agent_server.exceptions import ConversationArchived
from openhands.agent_server.models import (
    ConversationRuntimeStatus,
    StartConversationRequest,
)
from openhands.agent_server.runtime_router import bind_local_conversation_runtime
from openhands.sdk import LLM, Agent, Message
from openhands.sdk.event.llm_convertible import MessageEvent
from openhands.sdk.llm import TextContent
from openhands.sdk.security.confirmation_policy import NeverConfirm
from openhands.sdk.workspace import LocalWorkspace


def _request(workspace: Path) -> StartConversationRequest:
    workspace.mkdir(exist_ok=True)
    return StartConversationRequest(
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(workspace)),
        confirmation_policy=NeverConfirm(),
    )


def _registry(service: ConversationService) -> ConversationRegistry:
    registry = ConversationRegistry(Config(), stores=None)  # type: ignore[arg-type]
    registry.configure_service(service)
    return registry


@pytest.mark.asyncio
async def test_archived_conversation_is_read_only_and_survives_restart(tmp_path):
    conversations_dir = tmp_path / "conversations"
    async with ConversationService(conversations_dir=conversations_dir) as service:
        info, _ = await service.start_conversation(_request(tmp_path / "ws"))
        conv_id = info.id
        event_service = await service.get_event_service(conv_id)
        assert event_service is not None
        await event_service.send_message(
            Message(role="user", content=[TextContent(text="hello")]), run=False
        )

        assert await service.archive_conversation(conv_id) is True
        # Archiving again is a no-op.
        assert await service.archive_conversation(conv_id) is True

        registry = _registry(service)
        assert registry.runtime_info(conv_id).runtime_status == (
            ConversationRuntimeStatus.MISSING
        )
        assert registry.runtime_info(conv_id).can_resume is False
        assert registry.serves_persisted_event_reads(conv_id) is True
        with pytest.raises(ConversationArchived):
            await service.get_event_service(conv_id)
        with pytest.raises(ConversationArchived):
            await service.start_conversation(
                _request(tmp_path / "ws").model_copy(
                    update={"conversation_id": conv_id}
                )
            )

        # The history stays readable.
        persisted = await service.get_persisted_event_service(conv_id)
        assert persisted is not None
        page = await persisted.search_events()
        texts = [
            c.text
            for e in page.items
            if isinstance(e, MessageEvent)
            for c in e.llm_message.content
            if isinstance(c, TextContent)
        ]
        assert "hello" in texts
        # The catalog still lists it.
        assert await service.get_conversation(conv_id) is not None

    async with ConversationService(conversations_dir=conversations_dir) as service:
        assert service.is_archived(conv_id)
        with pytest.raises(ConversationArchived):
            await service.get_event_service(conv_id)


@pytest.mark.asyncio
async def test_archived_conversation_can_be_deleted(tmp_path):
    conversations_dir = tmp_path / "conversations"
    async with ConversationService(conversations_dir=conversations_dir) as service:
        info, _ = await service.start_conversation(_request(tmp_path / "ws"))
        assert await service.archive_conversation(info.id)

        assert await service.delete_conversation(info.id) is True
        assert not (conversations_dir / info.id.hex).exists()
        assert await service.get_conversation(info.id) is None


@pytest.mark.asyncio
async def test_archive_unknown_conversation(tmp_path):
    async with ConversationService(conversations_dir=tmp_path / "c") as service:
        assert await service.archive_conversation(uuid4()) is False


@pytest.mark.asyncio
async def test_archived_conversation_refuses_runtime_routes(tmp_path):
    async with ConversationService(conversations_dir=tmp_path / "c") as service:
        info, _ = await service.start_conversation(_request(tmp_path / "ws"))
        assert await service.archive_conversation(info.id)

        # Bash, files, git and VS Code: their workspace is gone.
        with pytest.raises(ConversationArchived):
            await bind_local_conversation_runtime(
                info.id, MagicMock(), service, _registry(service)
            )


@pytest.mark.asyncio
async def test_archived_conversation_refuses_writes(tmp_path):
    async with ConversationService(conversations_dir=tmp_path / "c") as service:
        info, _ = await service.start_conversation(_request(tmp_path / "ws"))
        registry = _registry(service)
        await refuse_archived(info.id, registry)
        assert await service.archive_conversation(info.id)

        # Send, confirm, react and answer: a 410, not a 500 from the
        # read-only event service.
        with pytest.raises(ConversationArchived):
            await refuse_archived(info.id, registry)


@pytest.mark.asyncio
async def test_archive_preserves_final_response_on_selected_branch(tmp_path):
    async with ConversationService(conversations_dir=tmp_path / "c") as service:
        info, _ = await service.start_conversation(_request(tmp_path / "ws"))
        runtime = await service.get_event_service(info.id)
        assert runtime is not None
        conversation = runtime.get_conversation()
        answers = [
            MessageEvent(
                source="agent",
                llm_message=Message(role="assistant", content=[TextContent(text=text)]),
            )
            for text in ("selected answer", "later answer")
        ]
        for answer in answers:
            await runtime.run_state_op(conversation._on_event, answer)
        await runtime.navigate_to(answers[0].id)
        assert await service.archive_conversation(info.id)

    async with ConversationService(conversations_dir=tmp_path / "c") as service:
        result = await get_conversation_agent_final_response(info.id, service)
        assert result.response == "selected answer"
