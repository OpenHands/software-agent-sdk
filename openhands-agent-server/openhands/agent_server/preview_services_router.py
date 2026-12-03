"""Routes for the preview services a conversation declares in services.json."""

from pathlib import Path
from uuid import UUID

from fastapi import APIRouter, Depends

from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.dependencies import get_conversation_service
from openhands.agent_server.errors import error_responses
from openhands.agent_server.preview_services import PreviewServices
from openhands.sdk.errors import NotFound


preview_services_router = APIRouter(
    prefix="/conversations/{conversation_id}/services", tags=["Conversations"]
)


async def _working_dir(
    conversation_id: UUID, conversation_service: ConversationService
) -> Path:
    conversation = await conversation_service.get_conversation(conversation_id)
    if conversation is None:
        raise NotFound(f"Conversation not found: {conversation_id}")
    return Path(conversation.workspace.working_dir)


@preview_services_router.get(
    "", responses=error_responses({NotFound: "Conversation not found"})
)
async def get_preview_services(
    conversation_id: UUID,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> PreviewServices:
    """List the conversation's preview services, without starting any.

    Before anything started them, the services declared in
    ``.openhands/services.json`` are listed as ``stopped``.
    """
    working_dir = await _working_dir(conversation_id, conversation_service)
    return await conversation_service.preview_services.status(
        conversation_id, working_dir
    )


@preview_services_router.post(
    "/start", responses=error_responses({NotFound: "Conversation not found"})
)
async def start_preview_services(
    conversation_id: UUID,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> PreviewServices:
    """Start the services in ``.openhands/services.json`` that are not running.

    Also restarts failed services and services whose command changed, and
    stops services no longer declared.
    """
    working_dir = await _working_dir(conversation_id, conversation_service)
    return await conversation_service.preview_services.reconcile(
        conversation_id, working_dir
    )
