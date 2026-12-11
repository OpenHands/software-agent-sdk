"""Archiving a host-local conversation: read-only history, no runtime."""

from pathlib import Path
from uuid import uuid4

import pytest

from openhands.agent_server.config import Config
from openhands.agent_server.conversation_registry import ConversationRegistry
from openhands.agent_server.conversation_router import (
    get_conversation_agent_final_response,
)
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.dependencies import get_event_reader
from openhands.agent_server.exceptions import ConversationArchived
from openhands.agent_server.models import (
    ConversationRuntimeStatus,
    StartConversationRequest,
)
from openhands.agent_server.persistence import ServerStores
from openhands.sdk import LLM, Agent, Message
from openhands.sdk.credential import HttpVersionedCredentialBinding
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
    config = Config(conversations_path=service.conversations_dir)
    return ConversationRegistry(config, ServerStores.from_config(config))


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
        with pytest.raises(ConversationArchived):
            await service.get_event_service(conv_id)
        with pytest.raises(ConversationArchived):
            await service.start_conversation(
                _request(tmp_path / "ws").model_copy(
                    update={"conversation_id": conv_id}
                )
            )

        with pytest.raises(ConversationArchived):
            await service.activate_credential_binding(
                conv_id,
                "CODEX_AUTH_JSON",
                HttpVersionedCredentialBinding("https://example.test/credential", {}),
            )

        # The history stays readable.
        persisted = await get_event_reader(conv_id, service, registry)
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
