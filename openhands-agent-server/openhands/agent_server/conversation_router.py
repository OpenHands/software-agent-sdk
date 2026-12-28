"""Conversation router for OpenHands SDK."""

import json
from typing import Annotated
from uuid import UUID

from fastapi import (
    APIRouter,
    Body,
    Depends,
    Header,
    Query,
    Response,
    status,
)
from pydantic import TypeAdapter, ValidationError

from openhands.agent_server._secrets_exposure import (
    decrypt_incoming_llm_secrets,
)
from openhands.agent_server.conversation_registry import ConversationRegistry
from openhands.agent_server.conversation_service import (
    ConversationArchivedError,
    ConversationService,
)
from openhands.agent_server.dependencies import (
    get_cipher,
    get_conversation_registry,
    get_conversation_service,
    get_llm_profile_store,
)
from openhands.agent_server.errors import error_responses
from openhands.agent_server.exceptions import (
    CondensationUnavailable,
    ConversationAlreadyRunning,
    GoalAlreadyRunning,
    InvalidParentConversation,
    UnavailableAgentTool,
)
from openhands.agent_server.launch import launch_error
from openhands.agent_server.message_sender import SenderError
from openhands.agent_server.models import (
    INCLUDE_SKILLS_PARAM_TITLE,
    AddMCPServersRequest,
    AddModelRouterRouteRequest,
    AgentResponseResult,
    AskAgentRequest,
    AskAgentResponse,
    ConversationInfo,
    ConversationPage,
    ConversationRuntimeInfo,
    ConversationSortOrder,
    ForkConversationRequest,
    NavigateConversationRequest,
    SetConfirmationPolicyRequest,
    SetSecurityAnalyzerRequest,
    StartChildConversationRequest,
    StartChildConversationResponse,
    StartConversationRequest,
    StartGoalRequest,
    Success,
    UnloadConversationsRequest,
    UnloadConversationsResponse,
    UpdateConversationRequest,
    UpdateSecretsRequest,
    trim_conversation_response_skills,
)
from openhands.agent_server.persistence import run_store
from openhands.sdk import LLM
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.conversation.types import (
    PROJECT_TAG_KEY,
    ConversationObservabilityMetadata,
    ConversationObservabilitySpanName,
    ConversationObservabilityTags,
)
from openhands.sdk.errors import (
    Conflict,
    Invalid,
    NotFound,
    RateLimited,
    Unprocessable,
    UpstreamTimeout,
)
from openhands.sdk.launch import AgentLaunchError, LaunchStoreError
from openhands.sdk.llm import (
    ModelRouterStatus,
    ModelRouterUpdateRequest,
    RouterLLM,
)
from openhands.sdk.llm.llm_profile_store import LLMProfileStore
from openhands.sdk.marketplace.registry import (
    MarketplaceNotFoundError,
    PluginNotFoundError,
    PluginResolutionError,
)
from openhands.sdk.mcp.exceptions import MCPServerStartError
from openhands.sdk.plugin import PluginFetchError
from openhands.sdk.profiles.resolver import ProfileNotFound
from openhands.sdk.tool.client_tool import ClientToolRegistrationError
from openhands.sdk.utils.cipher import Cipher


conversation_catalog_router = APIRouter(prefix="/conversations", tags=["Conversations"])
conversation_router = APIRouter(prefix="/conversations", tags=["Conversations"])
_OBSERVABILITY_SPAN_NAME_ADAPTER = TypeAdapter(ConversationObservabilitySpanName)
_OBSERVABILITY_TAGS_ADAPTER = TypeAdapter(ConversationObservabilityTags)
_OBSERVABILITY_METADATA_ADAPTER = TypeAdapter(ConversationObservabilityMetadata)


def _request_with_observability_headers(
    request: StartConversationRequest,
    *,
    span_name: str | None,
    tags: str | None,
    metadata: str | None,
    parent_span_context: str | None,
) -> StartConversationRequest:
    updates: dict[str, object] = {}
    try:
        if span_name and "observability_span_name" not in request.model_fields_set:
            updates["observability_span_name"] = (
                _OBSERVABILITY_SPAN_NAME_ADAPTER.validate_python(span_name)
            )
        if tags and "observability_tags" not in request.model_fields_set:
            tag_values = [tag.strip() for tag in tags.split(",") if tag.strip()]
            updates["observability_tags"] = _OBSERVABILITY_TAGS_ADAPTER.validate_python(
                tag_values
            )
        if metadata:
            metadata_payload = json.loads(metadata)
            header_metadata = _OBSERVABILITY_METADATA_ADAPTER.validate_python(
                metadata_payload
            )
            updates["observability_metadata"] = {
                **header_metadata,
                **request.observability_metadata,
            }
    except json.JSONDecodeError as exc:
        raise Unprocessable(
            "X-OpenHands-Observability-Metadata must be a JSON object"
        ) from exc
    except ValidationError as exc:
        raise Unprocessable(exc.errors(include_context=False)) from exc
    if parent_span_context and not request.observability_parent_span_context:
        updates["observability_parent_span_context"] = parent_span_context
    return request.model_copy(update=updates) if updates else request


# Examples

START_CONVERSATION_EXAMPLES = [
    {
        "agent_settings": {
            "llm": {
                "usage_id": "your-llm-service",
                "model": "your-model-provider/your-model-name",
                "api_key": "your-api-key-here",
            },
        },
        "workspace": {"working_dir": "workspace/project"},
        "initial_message": {
            "role": "user",
            "content": [{"type": "text", "text": "Flip a coin!"}],
        },
    }
]


# Read methods


def _with_runtime_info(
    registry: ConversationRegistry, conversation: ConversationInfo
) -> ConversationInfo:
    return conversation.model_copy(
        update={"runtime_info": registry.runtime_info(conversation.id)}
    )


async def _refuse_project_member(
    service: ConversationService, tags: dict[str, str] | None
) -> None:
    """A client cannot start a project's conversation: only the project's
    coordinator does. A ``project`` tag naming no project (or with Projects
    off) is an ordinary tag."""
    if tags and await service.projects.member_of(tags) is not None:
        raise Unprocessable(
            "A project's conversations are started by its coordinator; "
            f"leave out the '{PROJECT_TAG_KEY}' tag"
        )


@conversation_catalog_router.get("/search", include_in_schema=False)
@conversation_router.get("/search")
async def search_conversations(
    page_id: Annotated[
        str | None,
        Query(title="Optional next_page_id from the previously returned page"),
    ] = None,
    limit: Annotated[
        int,
        Query(title="The max number of results in the page", gt=0, le=100),
    ] = 100,
    status: Annotated[
        ConversationExecutionStatus | None,
        Query(title="Optional filter by conversation execution status"),
    ] = None,
    sort_order: Annotated[
        ConversationSortOrder,
        Query(title="Sort order for conversations"),
    ] = ConversationSortOrder.CREATED_AT_DESC,
    archived: Annotated[
        bool, Query(title="Return archived rather than active conversations")
    ] = False,
    include_skills: Annotated[bool, Query(title=INCLUDE_SKILLS_PARAM_TITLE)] = False,
    conversation_service: ConversationService = Depends(get_conversation_service),
    registry: ConversationRegistry = Depends(get_conversation_registry),
) -> ConversationPage:
    """Search / List conversations"""
    page = await conversation_service.search_conversations(
        page_id, limit, status, sort_order, archived
    )
    if not include_skills:
        # ``model_copy`` rather than in-place mutation so we never
        # write back into whatever the upstream service handed us
        # (matters for services that cache their return value,
        # including the ``AsyncMock`` used in route tests).
        page = page.model_copy(
            update={
                "items": [
                    trim_conversation_response_skills(item) for item in page.items
                ]
            }
        )
    page = page.model_copy(
        update={"items": [_with_runtime_info(registry, item) for item in page.items]}
    )
    return page


@conversation_catalog_router.get("/count", include_in_schema=False)
@conversation_router.get("/count")
async def count_conversations(
    status: Annotated[
        ConversationExecutionStatus | None,
        Query(title="Optional filter by conversation execution status"),
    ] = None,
    archived: Annotated[
        bool, Query(title="Count archived rather than active conversations")
    ] = False,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> int:
    """Count conversations matching the given filters"""
    count = await conversation_service.count_conversations(status, archived)
    return count


@conversation_router.get(
    "/{conversation_id}", responses=error_responses({NotFound: "Item not found"})
)
async def get_conversation(
    conversation_id: UUID,
    include_skills: Annotated[bool, Query(title=INCLUDE_SKILLS_PARAM_TITLE)] = False,
    conversation_service: ConversationService = Depends(get_conversation_service),
    registry: ConversationRegistry = Depends(get_conversation_registry),
) -> ConversationInfo:
    """Given an id, get a conversation"""
    conversation = await conversation_service.get_conversation(conversation_id)
    if conversation is None:
        raise NotFound()
    if not include_skills:
        conversation = trim_conversation_response_skills(conversation)
    return _with_runtime_info(registry, conversation)


@conversation_router.get("/{conversation_id}/runtime")
async def get_local_conversation_runtime(
    conversation_id: UUID,
    conversation_service: ConversationService = Depends(get_conversation_service),
    registry: ConversationRegistry = Depends(get_conversation_registry),
) -> ConversationRuntimeInfo:
    """Inspect the always-available in-process runtime."""
    if await conversation_service.get_conversation(conversation_id) is None:
        raise NotFound()
    return registry.runtime_info(conversation_id)


@conversation_router.post("/{conversation_id}/runtime/reprovision")
async def reprovision_local_conversation_runtime(
    conversation_id: UUID,
    conversation_service: ConversationService = Depends(get_conversation_service),
    registry: ConversationRegistry = Depends(get_conversation_registry),
) -> ConversationRuntimeInfo:
    """Return local runtime state; local mode has no infrastructure to provision."""
    return await get_local_conversation_runtime(
        conversation_id, conversation_service, registry
    )


@conversation_router.post("/{conversation_id}/archive")
async def archive_conversation(
    conversation_id: UUID,
    conversation_service: ConversationService = Depends(get_conversation_service),
    registry: ConversationRegistry = Depends(get_conversation_registry),
) -> ConversationInfo:
    """Archive retained history and stop only its currently owned runtime."""
    conversation = await conversation_service.set_conversation_archived(
        conversation_id, archived=True
    )
    if conversation is None:
        raise NotFound("Conversation not found")
    return _with_runtime_info(registry, conversation)


@conversation_router.post("/{conversation_id}/unarchive")
async def unarchive_conversation(
    conversation_id: UUID,
    conversation_service: ConversationService = Depends(get_conversation_service),
    registry: ConversationRegistry = Depends(get_conversation_registry),
) -> ConversationInfo:
    """Restore catalog visibility without provisioning or starting execution."""
    conversation = await conversation_service.set_conversation_archived(
        conversation_id, archived=False
    )
    if conversation is None:
        raise NotFound("Conversation not found")
    return _with_runtime_info(registry, conversation)


@conversation_router.get(
    "/{conversation_id}/agent_final_response",
    responses=error_responses({NotFound: "Conversation not found"}),
)
async def get_conversation_agent_final_response(
    conversation_id: UUID,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> AgentResponseResult:
    """Get the agent's final response for a conversation.

    Returns the text of the last agent finish message (FinishAction) or
    the last agent text response (MessageEvent). Returns an empty string
    if the agent has not produced a final response yet.
    """
    event_service = await conversation_service.get_event_service(conversation_id)
    if event_service is None:
        raise NotFound()
    response = await event_service.get_agent_final_response()
    return AgentResponseResult(response=response)


@conversation_router.get("")
async def batch_get_conversations(
    ids: Annotated[list[UUID], Query(max_length=99)],
    include_skills: Annotated[bool, Query(title=INCLUDE_SKILLS_PARAM_TITLE)] = False,
    conversation_service: ConversationService = Depends(get_conversation_service),
    registry: ConversationRegistry = Depends(get_conversation_registry),
) -> list[ConversationInfo | None]:
    """Get a batch of up to 99 conversations given their ids, returning null
    for any missing item"""
    conversations = await conversation_service.batch_get_conversations(ids)
    conversations = [
        _with_runtime_info(registry, conversation) if conversation is not None else None
        for conversation in conversations
    ]
    if not include_skills:
        return [
            trim_conversation_response_skills(c) if c is not None else None
            for c in conversations
        ]
    return conversations


# Write Methods


@conversation_router.post(
    "",
    responses=error_responses(
        {RateLimited: "Server conversation run capacity is full"}
    ),
)
async def start_conversation(
    request: Annotated[
        StartConversationRequest, Body(examples=START_CONVERSATION_EXAMPLES)
    ],
    response: Response,
    include_skills: Annotated[bool, Query(title=INCLUDE_SKILLS_PARAM_TITLE)] = False,
    x_openhands_observability_span_name: Annotated[
        str | None, Header(alias="X-OpenHands-Observability-Span-Name")
    ] = None,
    x_openhands_observability_tags: Annotated[
        str | None, Header(alias="X-OpenHands-Observability-Tags")
    ] = None,
    x_openhands_observability_metadata: Annotated[
        str | None, Header(alias="X-OpenHands-Observability-Metadata")
    ] = None,
    x_openhands_observability_parent_span_context: Annotated[
        str | None, Header(alias="X-OpenHands-Observability-Parent-Span-Context")
    ] = None,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> ConversationInfo:
    """Start a conversation in the local environment."""
    if request.conversation_runtime not in (None, "local"):
        raise Unprocessable("This server only runs local conversations")
    await _refuse_project_member(conversation_service, request.tags)
    request = _request_with_observability_headers(
        request,
        span_name=x_openhands_observability_span_name,
        tags=x_openhands_observability_tags,
        metadata=x_openhands_observability_metadata,
        parent_span_context=x_openhands_observability_parent_span_context,
    )
    try:
        info, is_new = await conversation_service.start_conversation(request)
    except ConversationArchivedError as e:
        # Matches the Docker runtime, which rejects start/resume of an archived
        # conversation with 409 rather than silently returning a stale record.
        raise Conflict(str(e)) from e
    except (ProfileNotFound, AgentLaunchError, LaunchStoreError) as e:
        raise launch_error(e) from e
    except ClientToolRegistrationError as e:
        raise Unprocessable(str(e)) from e
    except (InvalidParentConversation, UnavailableAgentTool, SenderError) as e:
        raise Unprocessable(str(e)) from e
    response.status_code = status.HTTP_201_CREATED if is_new else status.HTTP_200_OK
    if not include_skills:
        info = trim_conversation_response_skills(info)
    return info


@conversation_router.post("/unload")
async def unload_conversations(
    request: UnloadConversationsRequest,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> UnloadConversationsResponse:
    """Close every loaded conversation and upload its trajectory journals.

    Call this before stopping or pausing the server, while its session key is
    still accepted: queued webhook events and journal rows are sent now.
    Conversations load again on their next request.
    """
    unloaded, pending = await conversation_service.unload_conversations(
        request.timeout_seconds
    )
    return UnloadConversationsResponse(unloaded=unloaded, trajectories_pending=pending)


@conversation_router.post(
    "/{conversation_id}/pause", responses=error_responses({NotFound: "Item not found"})
)
async def pause_conversation(
    conversation_id: UUID,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> Success:
    """Pause a conversation, allowing it to be resumed later."""
    paused = await conversation_service.pause_conversation(conversation_id)
    if not paused:
        raise NotFound()
    return Success()


@conversation_router.post(
    "/{conversation_id}/interrupt",
    responses=error_responses({NotFound: "Item not found"}),
)
async def interrupt_conversation(
    conversation_id: UUID,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> Success:
    """Immediately interrupt a running conversation.

    Unlike ``/pause``, which lets the current step finish, ``/interrupt``
    cancels the in-flight request so the effect is instant.
    The conversation transitions to *paused* and can be resumed later.
    """
    interrupted = await conversation_service.interrupt_conversation(conversation_id)
    if not interrupted:
        raise NotFound()
    return Success()


@conversation_router.delete(
    "/{conversation_id}", responses=error_responses({NotFound: "Item not found"})
)
async def delete_conversation(
    conversation_id: UUID,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> Success:
    """Permanently delete a conversation."""
    deleted = await conversation_service.delete_conversation(conversation_id)
    if not deleted:
        raise NotFound()
    return Success()


@conversation_router.post(
    "/{conversation_id}/run",
    responses=error_responses(
        {
            NotFound: "Item not found",
            Conflict: "Conversation is already running",
            RateLimited: "Server conversation run capacity is full",
        }
    ),
)
async def run_conversation(
    conversation_id: UUID,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> Success:
    """Start running the conversation in the background."""
    event_service = await conversation_service.get_event_service(conversation_id)
    if event_service is None:
        raise NotFound()

    try:
        await event_service.run()
    except ConversationAlreadyRunning:
        raise Conflict(
            "Conversation already running. Wait for completion or pause first."
        )
    except ValueError as e:
        raise Invalid(str(e))

    return Success()


@conversation_router.post(
    "/{conversation_id}/goal",
    responses=error_responses(
        {
            NotFound: "Item not found",
            Conflict: "Conversation run or goal loop is already running",
            RateLimited: "Server conversation run capacity is full",
        }
    ),
)
async def start_goal_in_conversation(
    conversation_id: UUID,
    request: StartGoalRequest,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> Success:
    """Start a ``/goal`` loop inside an existing conversation.

    The loop appends messages and starts agent runs in the same conversation
    history and event stream as the main chat. It does not create a separate
    conversation for the goal or fork the existing one.
    """
    event_service = await conversation_service.get_event_service(conversation_id)
    if event_service is None:
        raise NotFound()

    try:
        await event_service.start_goal_loop(
            request.objective, max_iterations=request.max_iterations
        )
    except (ConversationAlreadyRunning, GoalAlreadyRunning):
        raise Conflict("Conversation run or goal loop already running.")
    except ValueError as e:
        raise Invalid(str(e))

    return Success()


@conversation_router.post(
    "/{conversation_id}/goal/stop",
    responses=error_responses({NotFound: "Item not found"}),
)
async def stop_goal_in_conversation(
    conversation_id: UUID,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> Success:
    """Stop the active ``/goal`` loop inside this conversation.

    This cancels only the background goal loop, not the conversation itself, and
    records an ``interrupted`` goal status so ``/goal/resume`` can continue it.
    """
    event_service = await conversation_service.get_event_service(conversation_id)
    if event_service is None:
        raise NotFound()
    await event_service.stop_goal_loop()
    return Success()


@conversation_router.post(
    "/{conversation_id}/goal/resume",
    responses=error_responses(
        {
            NotFound: "Item not found",
            Conflict: "Conversation run or goal loop is already running",
            RateLimited: "Server conversation run capacity is full",
        }
    ),
)
async def resume_goal_in_conversation(
    conversation_id: UUID,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> Success:
    """Resume the last interrupted ``/goal`` loop inside this conversation."""
    event_service = await conversation_service.get_event_service(conversation_id)
    if event_service is None:
        raise NotFound()

    try:
        await event_service.resume_goal_loop()
    except (ConversationAlreadyRunning, GoalAlreadyRunning):
        raise Conflict("Conversation run or goal loop already running.")
    except ValueError as e:
        raise Invalid(str(e))

    return Success()


@conversation_router.post(
    "/{conversation_id}/mcp",
    responses=error_responses(
        {NotFound: "Item not found", Invalid: "Invalid MCP server update"}
    ),
)
async def add_conversation_mcp_servers(
    conversation_id: UUID,
    request: AddMCPServersRequest,
    conversation_service: ConversationService = Depends(get_conversation_service),
    cipher: Cipher | None = Depends(get_cipher),
) -> Success:
    """Add modern MCP servers to one conversation."""
    event_service = await conversation_service.get_event_service(conversation_id)
    if event_service is None:
        raise NotFound()
    mcp_servers = {
        name: server.with_decrypted_secrets(cipher=cipher)
        for name, server in request.mcp_servers.items()
    }
    try:
        await event_service.add_mcp_servers(mcp_servers)
    except (ValueError, MCPServerStartError) as exc:
        raise Invalid(str(exc)) from exc
    return Success()


@conversation_router.post(
    "/{conversation_id}/secrets",
    responses=error_responses({NotFound: "Item not found"}),
)
async def update_conversation_secrets(
    conversation_id: UUID,
    request: UpdateSecretsRequest,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> Success:
    """Update secrets for a conversation."""
    event_service = await conversation_service.get_event_service(conversation_id)
    if event_service is None:
        raise NotFound()
    # Strings are valid SecretValue (SecretValue = str | SecretProvider)
    from typing import cast

    from openhands.sdk.conversation.secret_registry import SecretValue

    secrets = cast(dict[str, SecretValue], request.secrets)
    await event_service.update_secrets(secrets)
    return Success()


@conversation_router.post(
    "/{conversation_id}/confirmation_policy",
    responses=error_responses({NotFound: "Item not found"}),
)
async def set_conversation_confirmation_policy(
    conversation_id: UUID,
    request: SetConfirmationPolicyRequest,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> Success:
    """Set the confirmation policy for a conversation."""
    event_service = await conversation_service.get_event_service(conversation_id)
    if event_service is None:
        raise NotFound()
    await event_service.set_confirmation_policy(request.policy)
    return Success()


@conversation_router.post(
    "/{conversation_id}/security_analyzer",
    responses=error_responses({NotFound: "Item not found"}),
)
async def set_conversation_security_analyzer(
    conversation_id: UUID,
    request: SetSecurityAnalyzerRequest,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> Success:
    """Set the security analyzer for a conversation."""
    event_service = await conversation_service.get_event_service(conversation_id)
    if event_service is None:
        raise NotFound()
    await event_service.set_security_analyzer(request.security_analyzer)
    return Success()


@conversation_router.post(
    "/{conversation_id}/switch_profile",
    responses=error_responses(
        {
            Invalid: "Invalid or corrupted profile, or an ACP agent",
            NotFound: "Conversation or profile not found",
        }
    ),
)
async def switch_conversation_profile(
    conversation_id: UUID,
    profile_name: str = Body(..., embed=True),
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> Success:
    """Switch the conversation's LLM profile to a named profile."""
    event_service = await conversation_service.get_event_service(conversation_id)
    if event_service is None:
        raise NotFound()
    conversation = event_service.get_conversation()
    try:
        conversation.switch_profile(profile_name)
    except FileNotFoundError:
        raise NotFound(f"Profile '{profile_name}' not found")
    except ValueError as e:
        raise Invalid(str(e))
    return Success()


@conversation_router.post(
    "/{conversation_id}/switch_llm",
    responses=error_responses(
        {
            Invalid: "Agent is ACP (use switch_acp_model)",
            NotFound: "Conversation not found",
        }
    ),
)
async def switch_conversation_llm(
    conversation_id: UUID,
    llm: LLM = Body(..., embed=True),  # noqa: B008
    conversation_service: ConversationService = Depends(get_conversation_service),
    cipher: Cipher | None = Depends(get_cipher),
    llm_profile_store: LLMProfileStore = Depends(get_llm_profile_store),
) -> Success:
    """Swap the conversation's LLM to a caller-supplied object.

    Used by app-servers that own the LLM directly and don't push profiles
    to the agent-server's filesystem (see #3017), and by the frontend's
    per-conversation model switch, which forwards a profile config that may
    reference a saved provider connection by id instead of carrying an inline
    API key.
    """
    event_service = await conversation_service.get_event_service(conversation_id)
    if event_service is None:
        raise NotFound()
    conversation = event_service.get_conversation()
    if cipher is not None:
        llm = decrypt_incoming_llm_secrets(llm, cipher)
    # Resolve a referenced provider connection before installing the LLM, so a
    # profile linked to a shared connection runs with its api_key / base_url
    # instead of a keyless config (mirrors LLMProfileStore.load). A dangling
    # reference or missing credential surfaces as 422 before the working LLM
    # is replaced. Inline-key configs without a provider_connection_id are
    # byte-identical to the old path.
    llm = await run_store(llm_profile_store.resolve_provider_connection, llm)
    try:
        conversation.switch_llm(llm)
    except ValueError as e:
        raise Invalid(str(e))
    return Success()


def _model_router_status(llm: LLM) -> ModelRouterStatus:
    if not isinstance(llm, RouterLLM):
        return ModelRouterStatus(enabled=False)
    return llm.status()


@conversation_router.get(
    "/{conversation_id}/model_router",
    response_model=ModelRouterStatus,
    responses=error_responses({NotFound: "Conversation not found"}),
)
async def get_conversation_model_router(
    conversation_id: UUID,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> ModelRouterStatus:
    """Return model-router state for the conversation's active LLM."""
    event_service = await conversation_service.get_event_service(conversation_id)
    if event_service is None:
        raise NotFound()
    return _model_router_status(event_service.get_conversation().agent.llm)


@conversation_router.post(
    "/{conversation_id}/model_router/routes",
    response_model=ModelRouterStatus,
    responses=error_responses(
        {
            Invalid: "Conversation cannot add this model router route",
            NotFound: "Conversation or profile not found",
        }
    ),
)
async def add_conversation_model_router_route(
    conversation_id: UUID,
    route_request: AddModelRouterRouteRequest,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> ModelRouterStatus:
    """Add a saved LLM profile as a conversation model-router route."""
    event_service = await conversation_service.get_event_service(conversation_id)
    if event_service is None:
        raise NotFound()
    route_name = route_request.route_name or route_request.profile_name
    try:
        await event_service.add_model_router_route(
            route_request.profile_name,
            route_name=route_name,
            base_route_name=route_request.base_route_name,
        )
    except FileNotFoundError:
        raise NotFound(f"Profile '{route_request.profile_name}' not found")
    except ValueError as e:
        raise Invalid(str(e))
    return _model_router_status(event_service.get_conversation().agent.llm)


@conversation_router.patch(
    "/{conversation_id}/model_router",
    response_model=ModelRouterStatus,
    responses=error_responses(
        {
            Invalid: (
                "Conversation is not backed by a model router or route name is invalid"
            ),
            NotFound: "Conversation not found",
        }
    ),
)
async def update_conversation_model_router(
    conversation_id: UUID,
    request: ModelRouterUpdateRequest,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> ModelRouterStatus:
    """Update model-router selection for the conversation's active LLM."""
    event_service = await conversation_service.get_event_service(conversation_id)
    if event_service is None:
        raise NotFound()
    conversation = event_service.get_conversation()
    try:
        conversation.update_model_router_selection(request.selection)
    except ValueError as e:
        raise Invalid(str(e))
    return _model_router_status(conversation.agent.llm)


@conversation_router.post(
    "/{conversation_id}/load_plugin",
    responses=error_responses(
        {
            Invalid: "Invalid plugin reference or inactive conversation",
            NotFound: "Conversation or plugin not found",
        }
    ),
)
async def load_conversation_plugin(
    conversation_id: UUID,
    plugin_ref: str = Body(..., embed=True),
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> Success:
    """Load a plugin from the conversation's registered marketplaces."""
    event_service = await conversation_service.get_event_service(conversation_id)
    if event_service is None:
        raise NotFound()
    try:
        await event_service.load_plugin(plugin_ref)
    except (PluginNotFoundError, MarketplaceNotFoundError) as e:
        raise NotFound(str(e))
    except (
        PluginResolutionError,
        PluginFetchError,
        FileNotFoundError,
        ValueError,
    ) as e:
        raise Invalid(str(e))
    return Success()


@conversation_router.post(
    "/{conversation_id}/switch_reasoning_effort",
    responses=error_responses(
        {
            Invalid: "Model does not support effort, or invalid effort",
            NotFound: "Conversation not found",
            UpstreamTimeout: "ACP server did not answer the switch in time",
        }
    ),
)
async def switch_conversation_reasoning_effort(
    conversation_id: UUID,
    effort: str | None = Body(default=None, embed=True),
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> Success:
    """Switch reasoning effort for a native OpenHands or ACP conversation.

    Use a value from the conversation's ``available_efforts`` when reported.
    For native conversations, the change applies to the active model (or pinned
    route) without modifying saved profiles. ``null`` clears the native override.
    ACP requires a non-empty value: it updates the live session for subsequent
    turns, or stores the value for session startup if the conversation has not run.
    """
    event_service = await conversation_service.get_event_service(conversation_id)
    if event_service is None:
        raise NotFound()
    try:
        await event_service.switch_reasoning_effort(effort)
    except ValueError as e:
        raise Invalid(str(e))
    except TimeoutError as e:
        raise UpstreamTimeout(str(e))
    return Success()


@conversation_router.post(
    "/{conversation_id}/switch_acp_model",
    responses=error_responses(
        {
            Invalid: "Agent is not ACP, or provider can't switch models",
            NotFound: "Conversation not found",
            UpstreamTimeout: "ACP server did not answer the model switch in time",
        }
    ),
)
async def switch_conversation_acp_model(
    conversation_id: UUID,
    model: str = Body(..., embed=True),
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> Success:
    """Switch the model of an ACP conversation.

    For a conversation that has already started, issues a protocol-level
    ``session/set_model`` call to the ACP subprocess so the new model applies to
    subsequent turns without losing context. For one created but not yet run,
    the value is persisted and applied when the first session starts (returns
    ``200`` either way). Only valid for ACP conversations whose provider
    supports model switching.
    """
    event_service = await conversation_service.get_event_service(conversation_id)
    if event_service is None:
        raise NotFound()
    try:
        await event_service.switch_acp_model(model)
    except ValueError as e:
        raise Invalid(str(e))
    except TimeoutError as e:
        # The bounded session/set_model round-trip expired. The ACP server is
        # wedged/slow rather than rejecting the request, so surface a 504
        # instead of an opaque 500.
        raise UpstreamTimeout(str(e))
    return Success()


@conversation_router.post(
    "/{conversation_id}/switch_acp_effort",
    deprecated=True,
    responses=error_responses(
        {
            Invalid: "Agent is not ACP, or the model doesn't offer it",
            NotFound: "Conversation not found",
            UpstreamTimeout: "ACP server did not answer the switch in time",
        }
    ),
)
async def switch_conversation_acp_effort(
    conversation_id: UUID,
    effort: str = Body(..., embed=True),
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> Success:
    """Switch the reasoning effort of an ACP conversation.

    For a conversation that has already started, sets the session's reasoning
    effort option so subsequent turns use it without losing context. For one
    created but not yet run, the value is persisted and applied when the first
    session starts (returns ``200`` either way). ``effort`` must be one of the
    conversation's ``available_efforts`` when the session reports them.

    Deprecated since v1.69.0 and scheduled for removal in v1.74.0.
    Use ``switch_reasoning_effort`` instead.
    """
    event_service = await conversation_service.get_event_service(conversation_id)
    if event_service is None:
        raise NotFound()
    try:
        await event_service.switch_acp_effort(effort)
    except ValueError as e:
        raise Invalid(str(e))
    except TimeoutError as e:
        raise UpstreamTimeout(str(e))
    return Success()


@conversation_router.patch(
    "/{conversation_id}", responses=error_responses({NotFound: "Item not found"})
)
async def update_conversation(
    conversation_id: UUID,
    request: UpdateConversationRequest,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> Success:
    """Update conversation metadata.

    This endpoint allows updating conversation details like title. ``tags``
    replaces the whole set. With Projects on, a member of a project (its
    ``project`` tag names an existing project) keeps the tags the server owns:
    ``project``, ``turn``, ``ask``, ``resolved`` and ``resolvenote``. Resolve
    or reopen it with the project routes ``.../resolve`` and ``.../reopen``.
    Tags that would make a conversation a member answer 422: only a project's
    coordinator starts its conversations.
    """
    updated = await conversation_service.projects.update_conversation_from_client(
        conversation_id, request
    )
    if not updated:
        raise NotFound()
    return Success()


@conversation_router.post(
    "/{conversation_id}/ask_agent",
    responses=error_responses({NotFound: "Item not found"}),
)
async def ask_agent(
    conversation_id: UUID,
    request: AskAgentRequest,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> AskAgentResponse:
    """Ask the agent a simple question without affecting conversation state."""
    response = await conversation_service.ask_agent(conversation_id, request.question)
    if response is None:
        raise NotFound("Conversation not found")
    return AskAgentResponse(response=response)


@conversation_router.post(
    "/{conversation_id}/condense",
    responses=error_responses(
        {
            NotFound: "Item not found",
            Conflict: "The agent has no condenser that handles requests",
        }
    ),
)
async def condense_conversation(
    conversation_id: UUID,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> Success:
    """Force condensation of the conversation history."""
    try:
        success = await conversation_service.condense(conversation_id)
    except CondensationUnavailable as exc:
        raise Conflict(str(exc)) from exc
    if not success:
        raise NotFound("Conversation not found")
    return Success()


@conversation_router.post(
    "/{conversation_id}/fork",
    responses={
        201: {"description": "Forked conversation created"},
        **error_responses(
            {
                NotFound: "Source conversation not found",
                Conflict: "Fork ID already in use",
            }
        ),
    },
    status_code=status.HTTP_201_CREATED,
)
async def fork_conversation(
    conversation_id: UUID,
    request: Annotated[ForkConversationRequest, Body()] = ForkConversationRequest(),  # noqa: B008
    include_skills: Annotated[bool, Query(title=INCLUDE_SKILLS_PARAM_TITLE)] = False,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> ConversationInfo:
    """Fork a conversation, deep-copying its event history.

    The fork starts in ``idle`` status with a fresh event loop.
    Calling ``run`` on the fork resumes from the copied state, meaning
    the agent has full event memory of the source conversation.
    """
    await _refuse_project_member(conversation_service, request.tags)
    try:
        info = await conversation_service.fork_conversation(
            conversation_id,
            fork_id=request.id,
            title=request.title,
            tags=request.tags if request.tags is not None else None,
            reset_metrics=request.reset_metrics,
            from_event_id=request.from_event_id,
        )
    except ValueError as exc:
        if "already exists" in str(exc):
            raise Conflict(str(exc)) from exc
        # An unknown ``from_event_id`` is a bad request against an existing
        # source conversation, not a missing conversation.
        if "from_event_id" in str(exc):
            raise NotFound(str(exc)) from exc
        raise
    if info is None:
        raise NotFound("Source conversation not found")
    if not include_skills:
        info = trim_conversation_response_skills(info)
    return info


@conversation_router.post(
    "/{conversation_id}/children",
    responses={
        201: {"description": "Child conversation created"},
        **error_responses(
            {
                NotFound: "Parent conversation not found",
                Conflict: "Parent is a project member, not its coordinator",
                RateLimited: "Server conversation run capacity is full",
            }
        ),
    },
    status_code=status.HTTP_201_CREATED,
)
async def start_child_conversation(
    conversation_id: UUID,
    request: Annotated[StartChildConversationRequest, Body()],
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> StartChildConversationResponse:
    """Start a child conversation of ``conversation_id`` on this server.

    The child inherits the parent's configuration and workspace (optionally
    isolated in a git worktree), is linked via ``parent_conversation_id`` and
    receives ``task`` as its first user message. When the parent belongs to a
    project, the child runs the project's worker agent profile, or the
    user's active one, instead of a copy of the parent's agent. This is the
    default launcher behind the ``start_child_conversation`` tool.
    """
    try:
        result = await conversation_service.start_child_conversation(
            conversation_id, request
        )
    except ValueError as exc:
        raise Unprocessable(str(exc)) from exc
    if result is None:
        raise NotFound("Parent conversation not found")
    return result


@conversation_router.post(
    "/{conversation_id}/navigate",
    responses=error_responses({NotFound: "Conversation or event not found"}),
)
async def navigate_conversation(
    conversation_id: UUID,
    request: Annotated[NavigateConversationRequest, Body()],
    include_skills: Annotated[bool, Query(title=INCLUDE_SKILLS_PARAM_TITLE)] = False,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> ConversationInfo:
    """Move a conversation's HEAD to an existing event, re-rooting the branch.

    All branches stay on disk; only the active branch the agent runs on next
    changes. Unlike ``fork``, no new conversation is created. Returns the
    updated conversation info (carrying the new ``leaf_event_id``).
    """
    try:
        info = await conversation_service.navigate_conversation(
            conversation_id, event_id=request.event_id
        )
    except ValueError as exc:
        # An unknown ``event_id`` against an existing conversation is a 404;
        # other ValueErrors (e.g. ServiceInactive) are genuine server errors.
        if "event_id" in str(exc):
            raise NotFound(str(exc)) from exc
        raise
    if info is None:
        raise NotFound("Conversation not found")
    if not include_skills:
        info = trim_conversation_response_skills(info)
    return info


# ---------------------------------------------------------------------------
# Voice relay binding — issue #5515
#
# Insider Cat is a saved controller conversation. Voice relay requests must
# route to that same conversation so text and Voice share history. The
# endpoints below let a Voice relay handoff bind to (and later unbind from)
# a specific saved conversation, and look up which conversation a handoff
# ID targets so that reasoning turns cannot silently drop the request.
# ---------------------------------------------------------------------------


@conversation_router.put(
    "/{conversation_id}/voice/bind",
    summary="Bind a Voice relay handoff to this saved conversation",
    description=(
        "Stores ``voice_binding_id`` on the conversation so that later Voice "
        "requests carrying this handoff ID route here. The binding survives "
        "intermediate reasoning turns because it is persisted on the "
        "conversation record, not kept in a turn-local flag."
    ),
)
async def bind_voice_handoff(
    conversation_id: UUID,
    voice_binding_id: Annotated[str, Body(..., embed=True)],
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> dict:
    info = await conversation_service.get_conversation(conversation_id)
    if info is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail="Conversation not found",
        )
    info.voice_binding_id = voice_binding_id
    return {
        "conversation_id": str(conversation_id),
        "voice_binding_id": voice_binding_id,
        "status": "bound",
    }


@conversation_router.delete(
    "/{conversation_id}/voice/bind",
    summary="Unbind a Voice relay handoff from this conversation",
)
async def unbind_voice_handoff(
    conversation_id: UUID,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> dict:
    info = await conversation_service.get_conversation(conversation_id)
    if info is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail="Conversation not found",
        )
    info.voice_binding_id = None
    return {
        "conversation_id": str(conversation_id),
        "voice_binding_id": None,
        "status": "unbound",
    }


@conversation_router.get(
    "/voice/bind/{voice_binding_id}",
    summary="Look up the conversation bound to a Voice handoff ID",
    description=(
        "Reverse lookup: given a Voice handoff ID, return the conversation_id "
        "it is bound to. Voice relay callers use this to discover which saved "
        "controller conversation their request should reach before dispatching."
    ),
)
async def lookup_voice_binding(
    voice_binding_id: str,
    conversation_service: ConversationService = Depends(get_conversation_service),
) -> dict:
    conv_id = await conversation_service.find_by_voice_binding_id(voice_binding_id)
    if conv_id is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            detail=f"No conversation bound to voice handoff '{voice_binding_id}'",
        )
    return {
        "voice_binding_id": voice_binding_id,
        "conversation_id": str(conv_id),
    }
