"""What a route can ask the server for.

A route names what it needs in its signature, ``Depends(get_settings_store)``
for example, and FastAPI hands it over. Every provider here resolves from
``get_server_context``, which FastAPI calls once per request or WebSocket, so
all the dependencies of one request come from the same
:class:`~openhands.agent_server.server_context.ServerContext`, including the
router-level ones such as ``check_session_api_key``. A test replaces any of
them through ``app.dependency_overrides``.
"""

from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request, WebSocketException, status
from fastapi.exceptions import RequestValidationError
from fastapi.security import (
    APIKeyCookie,
    APIKeyHeader,
    HTTPAuthorizationCredentials,
    HTTPBearer,
)
from pydantic import TypeAdapter, ValidationError
from starlette.requests import HTTPConnection

from openhands.agent_server.access import authorize
from openhands.agent_server.auth import Principal, Role, authenticate
from openhands.agent_server.bash_service import BashEventService
from openhands.agent_server.config import Config
from openhands.agent_server.conversation_registry import ConversationRegistry
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.event_service import EventService
from openhands.agent_server.persistence import (
    FileProjectsStore,
    FileSecretsStore,
    FileSettingsStore,
    FileWorkspacesStore,
    ProviderConnectionStore,
    ServerStores,
)
from openhands.agent_server.server_context import ServerContext, get_server_context
from openhands.agent_server.vscode_service import VSCodeService
from openhands.agent_server.workspace_session import WorkspaceSessionStore
from openhands.sdk.errors import NotFound, OperationFailed, Unauthenticated, Unavailable
from openhands.sdk.llm.llm_profile_store import LLMProfileStore
from openhands.sdk.profiles.agent_profile_store import AgentProfileStore
from openhands.sdk.utils.cipher import Cipher


# Cookie name used to authenticate the workspace static-file routes.
# Intentionally distinct from the header name: the cookie is ONLY honored
# by the workspace router (so iframes / <img> can load workspace files),
# and is rejected by every other API endpoint.
WORKSPACE_SESSION_COOKIE_NAME = "oh_workspace_session_key"

_SESSION_API_KEY_HEADER = APIKeyHeader(name="X-Session-API-Key", auto_error=False)
_BEARER_TOKEN = HTTPBearer(auto_error=False, description="Signed JWT (public-key auth)")
_WORKSPACE_SESSION_COOKIE = APIKeyCookie(
    name=WORKSPACE_SESSION_COOKIE_NAME, auto_error=False
)


# Declared with ``Annotated`` so that they are required arguments: calling a
# provider by hand with only a request does not type-check, instead of leaving
# a ``Depends`` object where the context should be.
_Context = Annotated[ServerContext, Depends(get_server_context)]


def get_config(context: _Context) -> Config:
    """The config this server currently runs with.

    Read from the server context at request time, so the config delivered via
    ``POST /api/init`` takes effect immediately without restarting the server
    or re-registering routes.
    """
    return context.config


def get_cipher(config: Annotated[Config, Depends(get_config)]) -> Cipher | None:
    """The configured cipher (``None`` when ``OH_SECRET_KEY`` is unset)."""
    return config.cipher


def get_stores(context: _Context) -> ServerStores:
    """The persistent stores built for this server's current config.

    For code that works across several stores; a route that uses one store
    asks for that store.
    """
    return context.stores


_Stores = Annotated[ServerStores, Depends(get_stores)]


def get_settings_store(stores: _Stores) -> FileSettingsStore:
    return stores.settings


def get_secrets_store(stores: _Stores) -> FileSecretsStore:
    return stores.secrets


def get_provider_connections_store(stores: _Stores) -> ProviderConnectionStore:
    return stores.provider_connections


def get_workspaces_store(stores: _Stores) -> FileWorkspacesStore:
    return stores.workspaces


def get_projects_store(stores: _Stores) -> FileProjectsStore:
    return stores.projects


def get_llm_profile_store(stores: _Stores) -> LLMProfileStore:
    return stores.llm_profiles


def get_agent_profile_store(stores: _Stores) -> AgentProfileStore:
    return stores.agent_profiles


def get_conversation_registry(context: _Context) -> ConversationRegistry:
    return context.conversation_registry


def get_vscode_service(context: _Context) -> VSCodeService | None:
    """This server's VSCode service (``None`` when VSCode is disabled)."""
    return context.vscode_service


def _unavailable(connection: HTTPConnection, detail: str) -> Exception:
    """A started-service lookup that found none: 503, or 1013 on a WebSocket."""
    if connection.scope["type"] == "websocket":
        return WebSocketException(code=status.WS_1013_TRY_AGAIN_LATER, reason=detail)
    return Unavailable(detail)


def check_session_api_key(
    config: Annotated[Config, Depends(get_config)],
    session_api_key: Annotated[str | None, Depends(_SESSION_API_KEY_HEADER)],
) -> None:
    """Reject the request if the supplied key is not in the current session keys."""
    if authenticate(config, session_api_key) is None:
        raise Unauthenticated()


def check_api_credential(
    request: Request,
    config: Annotated[Config, Depends(get_config)],
    session_api_key: Annotated[str | None, Depends(_SESSION_API_KEY_HEADER)],
    bearer: Annotated[HTTPAuthorizationCredentials | None, Depends(_BEARER_TOKEN)],
) -> Principal:
    """Auth gate for the regular ``/api/*`` routes: a session API key in
    ``X-Session-API-Key``, or a signed JWT with the ``api`` or ``api:read``
    scope in ``Authorization: Bearer``. A reader reaches only the routes that
    read, and every write is logged (``access.py``). Returns who the caller
    was authenticated as."""
    token = bearer.credentials if bearer else None
    principal = authenticate(
        config, session_api_key, bearer_token=token, allow_read=True
    )
    if principal is None:
        raise Unauthenticated()
    authorize(config, principal, request)
    return principal


def get_workspace_session_store(context: _Context) -> WorkspaceSessionStore:
    return context.workspace_sessions


def check_workspace_session(
    request: Request,
    config: Annotated[Config, Depends(get_config)],
    header_key: Annotated[str | None, Depends(_SESSION_API_KEY_HEADER)],
    bearer: Annotated[HTTPAuthorizationCredentials | None, Depends(_BEARER_TOKEN)],
    cookie_token: Annotated[str | None, Depends(_WORKSPACE_SESSION_COOKIE)],
    sessions: Annotated[WorkspaceSessionStore, Depends(get_workspace_session_store)],
) -> None:
    """Auth dependency for the workspace static-file routes.

    Accepts the regular credentials (``X-Session-API-Key`` or an ``api`` or
    ``api:read`` bearer JWT) OR the ``oh_workspace_session_key`` cookie minted by
    ``POST /api/auth/workspace-session``.
    The cookie is required because browsers cannot attach custom headers to
    ``<iframe src>`` or ``<img src>`` requests, which is how the canvas
    frontend embeds workspace artifacts. Its value is a random token, not a
    credential: only this router looks it up.

    A cookie holding a session key is still accepted: servers before workspace
    sessions minted the cookie that way, and such cookies outlive an upgrade.
    """
    token = bearer.credentials if bearer else None
    principal = authenticate(
        config, header_key, cookie_token, bearer_token=token, allow_read=True
    ) or sessions.lookup(cookie_token)
    if principal is None:
        raise Unauthenticated()
    authorize(config, principal, request)


def get_conversation_service(
    connection: HTTPConnection, context: _Context
) -> ConversationService:
    service = context.conversation_service
    if service is None:
        raise _unavailable(connection, "Conversation service is not available")
    return service


def get_server_bash_event_service(
    connection: HTTPConnection, context: _Context
) -> BashEventService:
    """The server-wide bash service (not a conversation runtime's own)."""
    service = context.bash_event_service
    if service is None:
        raise _unavailable(connection, "Bash event service is not available")
    return service


async def get_bash_event_service(
    request: Request, context: _Context
) -> BashEventService:
    if "runtime_conversation_id" in request.path_params:
        event_service: EventService | None = getattr(
            request.state, "runtime_event_service", None
        )
        if event_service is None:
            # FastAPI still resolves this dependency when the router dependency
            # bind_local_conversation_runtime failed validation, so report that
            # validation error instead of reading state it never set.
            raw_id = request.path_params["runtime_conversation_id"]
            try:
                TypeAdapter(UUID).validate_python(raw_id)
            except ValidationError as exc:
                raise RequestValidationError(
                    [
                        {**error, "loc": ("path", "runtime_conversation_id")}
                        for error in exc.errors(include_url=False)
                    ]
                ) from exc
            raise OperationFailed("Conversation runtime is not bound")
        if event_service.bash_event_service is None:
            event_service.bash_event_service = BashEventService(
                bash_events_dir=event_service.conversation_dir / "bash_events",
                default_cwd=event_service.get_conversation().workspace.working_dir,
                cipher=event_service.cipher,
            )
        return event_service.bash_event_service
    # Looked up only here: a runtime's own bash service does not need the
    # server-wide one to be running.
    return get_server_bash_event_service(request, context)


async def get_event_service(
    conversation_id: UUID,
    conversation_service: Annotated[
        ConversationService, Depends(get_conversation_service)
    ],
    registry: Annotated[ConversationRegistry, Depends(get_conversation_registry)],
    principal: Annotated[Principal, Depends(check_api_credential)],
) -> EventService:
    # A reader reads the saved log and never wakes the conversation.
    if principal.role is Role.READ or registry.serves_persisted_event_reads(
        conversation_id
    ):
        event_service = await conversation_service.get_persisted_event_service(
            conversation_id
        )
    else:
        event_service = await conversation_service.get_event_service(conversation_id)
    if event_service is None:
        raise NotFound(f"Conversation not found: {conversation_id}")
    return event_service


async def get_read_event_service(
    conversation_id: UUID,
    _request: Request,
    conversation_service: ConversationService = Depends(get_conversation_service),
    conversation_registry: ConversationRegistry = Depends(get_conversation_registry),
    principal: Principal = Depends(check_api_credential),
) -> EventService:
    """Resolve a conversation's readable event history.

    Runtime and write routes use :func:`get_event_service`, which 404s for an
    archived conversation because archiving released its runtime. History reads
    must survive archiving, so this seam mirrors the Docker runtime's
    ``serves_persisted_event_reads`` behaviour: archived conversations are read
    from the shared persisted event log rather than 404ing.
    """
    # A reader reads the saved log and never wakes the conversation.
    if principal.role is Role.READ or (
        isinstance(conversation_registry, ConversationRegistry)
        and conversation_registry.serves_persisted_event_reads(conversation_id)
    ):
        event_service = await conversation_service.get_persisted_event_service(
            conversation_id
        )
    else:
        event_service = await conversation_service.get_event_service(conversation_id)
        if event_service is None and (
            await conversation_service.is_conversation_archived(conversation_id)
        ):
            event_service = await conversation_service.get_persisted_event_service(
                conversation_id
            )
    if event_service is None:
        raise NotFound(f"Conversation not found: {conversation_id}")
    return event_service
