"""Select and manage the configured conversation runtime."""

from __future__ import annotations

from typing import TYPE_CHECKING
from uuid import UUID

from fastapi import APIRouter

from openhands.agent_server.config import Config
from openhands.agent_server.exceptions import ServiceInactive
from openhands.agent_server.models import (
    ConversationRuntimeInfo,
    ConversationRuntimeStatus,
)
from openhands.agent_server.persistence import ServerStores


if TYPE_CHECKING:
    from openhands.agent_server.conversation_service import ConversationService


class ConversationRegistry:
    """Route and lifecycle adapter for host-local conversations."""

    def __init__(self, config: Config, stores: ServerStores) -> None:
        self.config = config
        self.stores = stores
        self._service: ConversationService | None = None

    def configure_service(self, service: ConversationService) -> None:
        """Connect runtime-specific persistence to the shared catalog."""
        self._service = service

    def is_archived(self, conversation_id: UUID) -> bool:
        """Whether this server archived the conversation (read-only history)."""
        return self._service is not None and self._service.is_archived(conversation_id)

    def runtime_info(self, conversation_id: UUID) -> ConversationRuntimeInfo:
        """Describe whether a catalog conversation has an executable runtime."""
        if self.is_archived(conversation_id):
            return ConversationRuntimeInfo(
                runtime_status=ConversationRuntimeStatus.MISSING,
                can_resume=False,
            )
        return ConversationRuntimeInfo(
            runtime_status=ConversationRuntimeStatus.AVAILABLE,
            can_resume=True,
        )

    def serves_persisted_event_reads(self, conversation_id: UUID) -> bool:
        """Whether read-only event routes should use shared persisted storage."""
        return self.is_archived(conversation_id)

    async def archive_conversation(self, conversation_id: UUID) -> bool:
        """Archive a conversation: no runtime, history read-only.

        Returns:
            Whether the conversation exists.
        """
        if self._service is None:
            raise ServiceInactive()
        return await self._service.archive_conversation(conversation_id)

    async def start(self) -> None:
        """Start resources owned by this registry."""

    async def shutdown(self) -> None:
        """Stop resources owned by this registry."""

    def add_execution_routes(self, router: APIRouter) -> None:
        from openhands.agent_server.event_router import event_router
        from openhands.agent_server.runtime_router import create_runtime_router

        router.include_router(create_runtime_router())
        router.include_router(event_router)

    @property
    def workspace_router(self) -> APIRouter:
        from openhands.agent_server.workspace_router import workspace_router

        return workspace_router

    @property
    def conversation_sockets_router(self) -> APIRouter:
        from openhands.agent_server.sockets import conversation_sockets_router

        return conversation_sockets_router

    @property
    def session_sockets_router(self) -> APIRouter:
        from openhands.agent_server.session_socket import session_router

        return session_router

    @property
    def sockets_router(self) -> APIRouter:
        from openhands.agent_server.sockets import bash_sockets_router

        router = APIRouter()
        router.include_router(self.conversation_sockets_router)
        router.include_router(self.session_sockets_router)
        router.include_router(bash_sockets_router)
        return router


def create_conversation_registry(
    config: Config, stores: ServerStores
) -> ConversationRegistry:
    if config.conversation_runtime_selectable:
        from openhands.agent_server.docker_runtime.hybrid import (
            HybridConversationRegistry,
        )

        return HybridConversationRegistry(config, stores)
    if config.conversation_runtime == "docker":
        from openhands.agent_server.docker_runtime.registry import (
            DockerConversationRegistry,
        )

        return DockerConversationRegistry(config, stores)
    return ConversationRegistry(config, stores)
