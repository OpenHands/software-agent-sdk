"""Service logic for the OpenAI-compatible agent-server gateway."""

import asyncio
import json
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from uuid import UUID, uuid4

import httpx
from httpx import ConnectTimeout, PoolTimeout
from pydantic import ValidationError

from openhands.agent_server.agent_profiles_router import active_agent_profile
from openhands.agent_server.config import Config
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.docker_runtime.hybrid import HybridConversationRegistry
from openhands.agent_server.docker_runtime.registry import DockerConversationRegistry
from openhands.agent_server.docker_runtime.routers import (
    _container,
    start_docker_conversation,
)
from openhands.agent_server.errors import ForwardedStatus, GatewayTimeout
from openhands.agent_server.event_service import EventService
from openhands.agent_server.launch import launch_error
from openhands.agent_server.openai.models import (
    OpenAIChatCompletionChoice,
    OpenAIChatCompletionChunk,
    OpenAIChatCompletionChunkChoice,
    OpenAIChatCompletionChunkChoiceDelta,
    OpenAIChatCompletionRequest,
    OpenAIChatCompletionResponse,
    OpenAIChatMessage,
    OpenAIModel,
    OpenAIModelListResponse,
    OpenAIResponse,
    OpenAIResponseInputMessage,
    OpenAIResponseInputTokensDetails,
    OpenAIResponseMessage,
    OpenAIResponseOutputMessage,
    OpenAIResponseOutputText,
    OpenAIResponseOutputTokensDetails,
    OpenAIResponseRequest,
    OpenAIResponseUsage,
    OpenAIUsage,
)
from openhands.agent_server.persistence import (
    PersistedSettings,
    ServerStores,
    run_store,
)
from openhands.sdk import Message
from openhands.sdk.conversation.request import (
    AgentLaunchAdditions,
    SendMessageRequest,
    StartConversationRequest,
)
from openhands.sdk.conversation.state import (
    ConversationExecutionStatus,
)
from openhands.sdk.errors import (
    Conflict,
    Invalid,
    NotFound,
    OperationFailed,
    Unavailable,
    UpstreamFailed,
    UpstreamTimeout,
)
from openhands.sdk.launch import AgentLaunchError, LaunchStoreError
from openhands.sdk.llm.message import ImageContent, TextContent
from openhands.sdk.llm.utils.metrics import TokenUsage
from openhands.sdk.profiles import OpenHandsAgentProfile
from openhands.sdk.profiles.resolver import ProfileNotFound
from openhands.sdk.utils.cipher import Cipher
from openhands.sdk.utils.pydantic_secrets import client_context
from openhands.sdk.workspace import LocalWorkspace


_MODEL_PREFIX = "openhands_"
_RESPONSE_ID_PREFIX = "resp_"
# Fixed gateway defaults are sufficient for the initial local-first endpoint;
# promote them to Config only if clients need deployment-specific tuning.
_GATEWAY_TIMEOUT_SECONDS = 120.0
_POLL_INTERVAL_SECONDS = 2


@dataclass(frozen=True)
class OpenAIChatCompletionResult:
    response: OpenAIChatCompletionResponse
    conversation_id: UUID


@dataclass(frozen=True)
class OpenAIResponseResult:
    response: OpenAIResponse
    conversation_id: UUID


@dataclass(frozen=True)
class OpenAIAgentRunResult:
    conversation_id: UUID
    final_response: str
    usage: TokenUsage | None


class GatewayConflict(Conflict):
    """The gateway refused the request before saving its message."""

    retry_safe = True


def _profile_name_from_model(model: str) -> str:
    if model.startswith(_MODEL_PREFIX) and len(model) > len(_MODEL_PREFIX):
        return model[len(_MODEL_PREFIX) :]
    raise NotFound(f"Unknown OpenHands model '{model}'. Use GET /v1/models.")


def _require_llm_profile(
    profile_name: str, stores: ServerStores, cipher: Cipher | None
) -> None:
    try:
        stores.llm_profiles.with_cipher(cipher).load(profile_name)
    except FileNotFoundError:
        raise NotFound(f"Profile '{profile_name}' not found")
    except TimeoutError:
        raise Unavailable("Profile store is busy. Please retry.")
    except ValueError as exc:
        raise Invalid(str(exc))


def _content_to_sdk_parts(
    message: OpenAIChatMessage,
) -> list[TextContent | ImageContent]:
    content = message.content
    if content is None:
        return []
    if isinstance(content, str):
        return [TextContent(text=content)]

    parts: list[TextContent | ImageContent] = []
    for part in content:
        if part.type == "text":
            if part.text:
                parts.append(TextContent(text=part.text))
            continue
        if part.type == "image_url":
            if isinstance(part.image_url, str):
                image_url = part.image_url
            elif part.image_url is not None:
                image_url = part.image_url.url
            else:
                raise Invalid("image_url content part is missing a url")
            parts.append(ImageContent(image_urls=[image_url]))
            continue
        raise Invalid(f"Unsupported content part type: {part.type}")
    return parts


def _message_text(message: OpenAIChatMessage) -> str:
    text_parts: list[str] = []
    for part in _content_to_sdk_parts(message):
        if isinstance(part, TextContent):
            text_parts.append(part.text)
    return "\n".join(text_parts)


def _latest_user_message(messages: list[OpenAIChatMessage]) -> OpenAIChatMessage:
    for message in reversed(messages):
        if message.role == "user":
            return message
    raise Invalid("At least one user message is required")


def _system_text(messages: list[OpenAIChatMessage]) -> str:
    text_parts: list[str] = []
    for message in messages:
        if message.role not in {"system", "developer"}:
            continue
        text = _message_text(message)
        if text:
            text_parts.append(text)
    return "\n\n".join(text_parts)


def _response_content_to_sdk_parts(
    message: OpenAIResponseInputMessage,
) -> list[TextContent | ImageContent]:
    if isinstance(message.content, str):
        return [TextContent(text=message.content)]

    parts: list[TextContent | ImageContent] = []
    for part in message.content:
        if part.type in {"input_text", "output_text"}:
            if part.text:
                parts.append(TextContent(text=part.text))
            continue
        if part.type == "input_image":
            if not part.image_url:
                raise Invalid("input_image content part is missing an image_url")
            parts.append(ImageContent(image_urls=[part.image_url]))
            continue
        raise Invalid(f"Unsupported Responses content part type: {part.type}")
    return parts


def _response_message_text(message: OpenAIResponseInputMessage) -> str:
    return "\n".join(
        part.text
        for part in _response_content_to_sdk_parts(message)
        if isinstance(part, TextContent)
    )


def _response_system_text(request: OpenAIResponseRequest) -> str:
    text_parts = [request.instructions.strip()] if request.instructions else []
    if isinstance(request.input, str):
        return "\n\n".join(text for text in text_parts if text)

    for message in request.input:
        if message.role not in {"system", "developer"}:
            continue
        text = _response_message_text(message)
        if text:
            text_parts.append(text)
    return "\n\n".join(text for text in text_parts if text)


def _response_user_content(
    request: OpenAIResponseRequest,
) -> list[TextContent | ImageContent]:
    if isinstance(request.input, str):
        if not request.input:
            raise Invalid("Responses input must not be empty")
        return [TextContent(text=request.input)]

    messages = [
        message
        for message in request.input
        if message.role not in {"system", "developer"}
    ]
    if not any(message.role == "user" for message in messages):
        raise Invalid("Responses input must include a user message")
    if len(messages) == 1 and messages[0].role == "user":
        return _response_content_to_sdk_parts(messages[0])

    parts: list[TextContent | ImageContent] = []
    for message in messages:
        parts.append(TextContent(text=f'<message role="{message.role}">'))
        parts.extend(_response_content_to_sdk_parts(message))
        parts.append(TextContent(text="</message>"))
    return parts


def _create_conversation_request(
    *,
    model: str,
    system_text: str,
    user_content: list[TextContent | ImageContent],
    config: Config,
    stores: ServerStores,
    conversation_id: UUID | None,
) -> StartConversationRequest:
    llm_profile = _profile_name_from_model(model)
    _require_llm_profile(llm_profile, stores, config.cipher)
    profile = active_agent_profile(stores, config.cipher)
    if profile is None:
        raise Conflict("No active Agent Profile; activate one to use the gateway")
    settings = stores.settings.load_existing() or PersistedSettings()
    try:
        additions = AgentLaunchAdditions(
            # An ACP server runs its own model.
            llm_profile_ref=(
                llm_profile if isinstance(profile, OpenHandsAgentProfile) else None
            ),
            system_message_suffix_append=system_text or None,
        )
    except ValidationError:
        raise Invalid("System instructions are too long") from None
    return settings.conversation_settings.create_request(
        StartConversationRequest,
        agent_profile_id=profile.id,
        agent_launch_additions=additions,
        workspace=LocalWorkspace(working_dir=config.workspace_path),
        conversation_id=conversation_id,
        initial_message=SendMessageRequest(
            role="user",
            content=user_content,
            run=True,
        ),
        autotitle=False,
    )


def _conversation_request(
    *,
    request: OpenAIChatCompletionRequest,
    config: Config,
    stores: ServerStores,
    conversation_id: UUID | None,
) -> StartConversationRequest:
    user_message = _latest_user_message(request.messages)
    return _create_conversation_request(
        model=request.model,
        system_text=_system_text(request.messages),
        user_content=_content_to_sdk_parts(user_message),
        config=config,
        stores=stores,
        conversation_id=conversation_id,
    )


def _response_conversation_request(
    *,
    request: OpenAIResponseRequest,
    user_content: list[TextContent | ImageContent],
    config: Config,
    stores: ServerStores,
    conversation_id: UUID | None,
) -> StartConversationRequest:
    return _create_conversation_request(
        model=request.model,
        system_text=_response_system_text(request),
        user_content=user_content,
        config=config,
        stores=stores,
        conversation_id=conversation_id,
    )


def _response_id() -> str:
    return f"{_RESPONSE_ID_PREFIX}{uuid4().hex}"


# A continued conversation takes one gateway turn at a time. The gateway reads
# the conversation's latest final answer once the run ends, so an overlapping
# request (queued for a rerun) would hand its answer to the earlier request.
_GATEWAY_TURNS_IN_FLIGHT: set[UUID] = set()


def _conversation_busy_error() -> GatewayConflict:
    return GatewayConflict(
        "Conversation is already running; wait for its current turn to "
        "finish before sending another message"
    )


@contextmanager
def _exclusive_gateway_turn(conversation_id: UUID | None) -> Iterator[None]:
    if conversation_id is None:
        yield
        return
    if conversation_id in _GATEWAY_TURNS_IN_FLIGHT:
        raise _conversation_busy_error()
    _GATEWAY_TURNS_IN_FLIGHT.add(conversation_id)
    try:
        yield
    finally:
        _GATEWAY_TURNS_IN_FLIGHT.discard(conversation_id)


# A run also stops, without being terminal, when it waits for the user; the
# fresh-conversation path sees this because its run task ends there.
_STOPPED_RUN_STATUSES = frozenset(
    {
        ConversationExecutionStatus.PAUSED,
        ConversationExecutionStatus.WAITING_FOR_CONFIRMATION,
    }
)


# Reused Chat Completions conversations do not expose a request-specific run
# task, so wait for both new events and a stopped state. Fresh conversations
# use EventService.wait_for_run_completion() below.
async def _wait_for_reused_conversation_completion(
    event_service: EventService,
    *,
    min_event_count: int,
    timeout_seconds: float = _GATEWAY_TIMEOUT_SECONDS,
) -> ConversationExecutionStatus:
    deadline = time.monotonic() + timeout_seconds
    observed_run = False
    last_status = ConversationExecutionStatus.IDLE

    while True:
        state = await event_service.get_state()
        last_status = state.execution_status
        enough_new_events = len(state.events) > min_event_count
        run_task = event_service._run_task
        # A run that was just scheduled has not replaced the status the
        # previous run left behind (paused, error) yet.
        if last_status == ConversationExecutionStatus.RUNNING or (
            run_task is not None and not run_task.done()
        ):
            observed_run = True
        elif (last_status.is_terminal() or last_status in _STOPPED_RUN_STATUSES) and (
            observed_run or enough_new_events
        ):
            return last_status

        if time.monotonic() >= deadline:
            raise UpstreamTimeout("Agent run timed out")
        await asyncio.sleep(_POLL_INTERVAL_SECONDS)


def _raise_for_terminal_error(status_value: ConversationExecutionStatus) -> None:
    if status_value in (
        ConversationExecutionStatus.ERROR,
        ConversationExecutionStatus.STUCK,
    ):
        raise OperationFailed(f"Agent run ended with status: {status_value.value}")
    if status_value in (
        ConversationExecutionStatus.PAUSED,
        ConversationExecutionStatus.WAITING_FOR_CONFIRMATION,
    ):
        raise Conflict(f"Agent run ended with status: {status_value.value}")
    if status_value != ConversationExecutionStatus.FINISHED:
        raise OperationFailed(
            f"Agent run ended with unexpected status: {status_value.value}"
        )


def _openai_usage_from_tokens(token_usage: TokenUsage | None) -> OpenAIUsage:
    if token_usage is None:
        return OpenAIUsage(
            prompt_tokens=0,
            completion_tokens=0,
            total_tokens=0,
        )

    prompt_tokens = token_usage.prompt_tokens
    completion_tokens = token_usage.completion_tokens
    return OpenAIUsage(
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
    )


def _openai_response_usage_from_tokens(
    token_usage: TokenUsage | None,
) -> OpenAIResponseUsage:
    if token_usage is None:
        prompt_tokens = 0
        completion_tokens = 0
        cached_tokens = 0
        reasoning_tokens = 0
    else:
        prompt_tokens = token_usage.prompt_tokens
        completion_tokens = token_usage.completion_tokens
        cached_tokens = token_usage.cache_read_tokens
        reasoning_tokens = token_usage.reasoning_tokens
    return OpenAIResponseUsage(
        input_tokens=prompt_tokens,
        input_tokens_details=OpenAIResponseInputTokensDetails(
            cached_tokens=cached_tokens
        ),
        output_tokens=completion_tokens,
        output_tokens_details=OpenAIResponseOutputTokensDetails(
            reasoning_tokens=reasoning_tokens
        ),
        total_tokens=prompt_tokens + completion_tokens,
    )


def _openai_stream_event(payload: OpenAIChatCompletionChunk) -> str:
    data = payload.model_dump(mode="json", exclude_none=True)
    return f"data: {json.dumps(data, separators=(',', ':'))}\n\n"


def iter_openai_chat_completion_sse(
    response: OpenAIChatCompletionResponse,
    *,
    include_usage: bool,
) -> Iterator[str]:
    created = int(response.created)
    completion_id = response.id
    model = response.model
    content = response.choices[0].message.content
    finish_reason = response.choices[0].finish_reason

    yield _openai_stream_event(
        OpenAIChatCompletionChunk(
            id=completion_id,
            object="chat.completion.chunk",
            created=created,
            model=model,
            choices=[
                OpenAIChatCompletionChunkChoice(
                    index=0,
                    delta=OpenAIChatCompletionChunkChoiceDelta(role="assistant"),
                    finish_reason=None,
                )
            ],
        )
    )
    yield _openai_stream_event(
        OpenAIChatCompletionChunk(
            id=completion_id,
            object="chat.completion.chunk",
            created=created,
            model=model,
            choices=[
                OpenAIChatCompletionChunkChoice(
                    index=0,
                    delta=OpenAIChatCompletionChunkChoiceDelta(content=content),
                    finish_reason=None,
                )
            ],
        )
    )
    yield _openai_stream_event(
        OpenAIChatCompletionChunk(
            id=completion_id,
            object="chat.completion.chunk",
            created=created,
            model=model,
            choices=[
                OpenAIChatCompletionChunkChoice(
                    index=0,
                    delta=OpenAIChatCompletionChunkChoiceDelta(),
                    finish_reason=finish_reason,
                )
            ],
        )
    )
    if include_usage:
        yield _openai_stream_event(
            OpenAIChatCompletionChunk(
                id=completion_id,
                object="chat.completion.chunk",
                created=created,
                model=model,
                choices=[],
                usage=response.usage,
            )
        )
    yield "data: [DONE]\n\n"


async def list_openai_models(stores: ServerStores) -> OpenAIModelListResponse:
    try:
        profiles = await run_store(stores.llm_profiles.list_summaries)
    except TimeoutError:
        raise Unavailable("Profile store is busy. Please retry.")
    data = [
        OpenAIModel(
            id=f"{_MODEL_PREFIX}{profile['name']}",
            object="model",
            created=0,
            owned_by="openhands",
        )
        for profile in profiles
        if isinstance(profile.get("name"), str)
    ]
    data.sort(key=lambda model: model.id)
    return OpenAIModelListResponse(data=data)


async def _run_reused_local_agent(
    event_service: EventService,
    conversation_id: UUID,
    user_content: list[TextContent | ImageContent],
) -> OpenAIAgentRunResult:
    async with event_service._gateway_run_lock:
        run_task = event_service._run_task
        if (
            event_service._active_gateway_runs == 0
            and run_task is not None
            and not run_task.done()
        ):
            raise GatewayConflict("Conversation run in progress; message not saved")
        event_service._active_gateway_runs += 1
    try:
        state_before = await event_service.get_state()
        if state_before.execution_status == ConversationExecutionStatus.RUNNING:
            raise _conversation_busy_error()
        min_event_count = len(state_before.events) + 1
        usage_baseline = state_before.stats.get_combined_metrics().deep_copy()
        # Claim capacity before saving the message: a 429 must leave nothing
        # behind so an OpenAI client can retry the same request.
        run_slot = await event_service.reserve_run_slot()
        try:
            await event_service.send_message(
                Message(role="user", content=user_content),
                run=True,
                run_slot=run_slot,
            )
        finally:
            if run_slot is not None:
                run_slot.release()
        try:
            status_value = await _wait_for_reused_conversation_completion(
                event_service,
                min_event_count=min_event_count,
                timeout_seconds=_GATEWAY_TIMEOUT_SECONDS,
            )
        except UpstreamTimeout as exc:
            raise GatewayTimeout(
                retry_safe=False, conversation_id=conversation_id
            ) from exc
        _raise_for_terminal_error(status_value)
        state = await event_service.get_state()
        final_response = await event_service.get_agent_final_response()
        metrics = state.stats.get_combined_metrics()
        return OpenAIAgentRunResult(
            conversation_id=conversation_id,
            final_response=final_response,
            usage=metrics.diff(usage_baseline).accumulated_token_usage,
        )
    finally:
        event_service._active_gateway_runs -= 1


async def _run_agent(
    *,
    start_request: StartConversationRequest,
    user_content: list[TextContent | ImageContent],
    conversation_service: ConversationService,
    reusable_conversation_id: UUID | None,
    config: Config,
    registry: DockerConversationRegistry | None,
) -> OpenAIAgentRunResult:
    docker_owned = (
        registry is not None
        and reusable_conversation_id is not None
        and registry.provisioning.manifest_path(reusable_conversation_id).is_file()
    )
    local_owned = (
        isinstance(registry, HybridConversationRegistry)
        and reusable_conversation_id is not None
        and not docker_owned
        and registry.conversation_dir(reusable_conversation_id)
        .joinpath("meta.json")
        .is_file()
    )
    if (
        registry is not None
        and not local_owned
        and (config.conversation_runtime == "docker" or docker_owned)
    ):
        return await _run_docker_agent(
            start_request=start_request,
            user_content=user_content,
            conversation_service=conversation_service,
            reusable_conversation_id=reusable_conversation_id,
            registry=registry,
        )
    if config.conversation_runtime == "docker" and registry is None:
        raise Unavailable("Docker conversation runtime is unavailable")
    event_service = None
    conversation_id = reusable_conversation_id
    if reusable_conversation_id is not None:
        event_service = await conversation_service.get_event_service(
            reusable_conversation_id
        )
        if event_service is not None:
            return await _run_reused_local_agent(
                event_service, reusable_conversation_id, user_content
            )

    try:
        conversation_info, created = await conversation_service.start_conversation(
            start_request, gateway_run=True
        )
    except (ProfileNotFound, AgentLaunchError, LaunchStoreError) as exc:
        raise launch_error(exc) from exc
    conversation_id = conversation_info.id
    created_event_service = None
    if created:
        # Capture the registration before the lookup can wait on a lifecycle lock.
        event_services = conversation_service._event_services
        if event_services is None or conversation_id not in event_services:
            raise OperationFailed("Conversation did not start")
        created_event_service = event_services[conversation_id]

    try:
        event_service = await conversation_service.get_event_service(conversation_id)
        if event_service is None:
            raise OperationFailed("Conversation did not start")
        if not created:
            return await _run_reused_local_agent(
                event_service, conversation_id, user_content
            )
        try:
            status_value = await event_service.wait_for_run_completion(
                timeout=_GATEWAY_TIMEOUT_SECONDS
            )
        except TimeoutError:
            raise GatewayTimeout(
                retry_safe=False, conversation_id=conversation_id
            ) from None
        _raise_for_terminal_error(status_value)
        state = await event_service.get_state()
        final_response = await event_service.get_agent_final_response()
        usage = state.stats.get_combined_metrics().accumulated_token_usage
        assert conversation_id is not None
        return OpenAIAgentRunResult(
            conversation_id=conversation_id,
            final_response=final_response,
            usage=usage,
        )
    finally:
        if created_event_service is not None:
            created_event_service._active_gateway_runs -= 1


async def _run_docker_agent(
    *,
    start_request: StartConversationRequest,
    user_content: list[TextContent | ImageContent],
    conversation_service: ConversationService,
    reusable_conversation_id: UUID | None,
    registry: DockerConversationRegistry,
) -> OpenAIAgentRunResult:
    docker_owned = (
        reusable_conversation_id is not None
        and registry.provisioning.manifest_path(reusable_conversation_id).is_file()
    )
    if not docker_owned:
        if (
            reusable_conversation_id is not None
            and registry.conversation_dir(reusable_conversation_id)
            .joinpath("meta.json")
            .is_file()
        ):
            raise NotFound("Conversation not found")
        docker_request = start_request.model_copy(
            update={
                "workspace": LocalWorkspace(working_dir="/workspace"),
                "initial_message": None,
            }
        )
        status_code, _, conversation_id = await start_docker_conversation(
            docker_request.model_dump(mode="json", context=client_context("plaintext")),
            registry,
        )
        if status_code >= 400:
            raise ForwardedStatus(
                status_code, "Conversation runtime rejected the request"
            )
        await conversation_service.refresh_persisted_conversation(conversation_id)
    else:
        assert reusable_conversation_id is not None
        conversation_id = reusable_conversation_id

    container = await _container(registry, conversation_id)
    registry.attach_session(conversation_id)
    try:
        async with httpx.AsyncClient(timeout=130.0, trust_env=False) as client:
            response = await client.post(
                f"{container.host}/api/conversations/{conversation_id}/events/_gateway/run",
                headers={"X-Session-API-Key": container.api_key},
                json=SendMessageRequest(
                    role="user", content=user_content, run=True
                ).model_dump(mode="json"),
            )
        if response.is_error:
            if response.status_code == 504:
                if response.headers.get("x-should-retry") != "true":
                    raise GatewayTimeout(
                        retry_safe=False, conversation_id=conversation_id
                    )
                raise GatewayTimeout(retry_safe=True)
            if response.status_code == 404:
                try:
                    detail = response.json().get("detail")
                except (ValueError, AttributeError):
                    detail = None
                if detail == f"Conversation not found: {conversation_id}":
                    raise NotFound(detail)
                raise UpstreamFailed(
                    "Conversation container does not provide the gateway route"
                )
            raise ForwardedStatus(
                response.status_code, "Conversation runtime rejected the gateway run"
            )
        result = response.json()
        _raise_for_terminal_error(ConversationExecutionStatus(result["status"]))
        await conversation_service.refresh_persisted_conversation(conversation_id)
        return OpenAIAgentRunResult(
            conversation_id=conversation_id,
            final_response=result["final_response"],
            usage=(
                TokenUsage.model_validate(result["usage"])
                if result["usage"] is not None
                else None
            ),
        )
    except httpx.TimeoutException as exc:
        if isinstance(exc, (ConnectTimeout, PoolTimeout)):
            raise UpstreamTimeout("Conversation runtime timed out") from exc
        raise GatewayTimeout(
            retry_safe=False, conversation_id=conversation_id, runtime_timeout=True
        ) from exc

    except httpx.HTTPError as exc:
        raise UpstreamFailed("Conversation container unreachable") from exc
    finally:
        registry.detach_session(conversation_id)


async def run_chat_completion(
    *,
    request: OpenAIChatCompletionRequest,
    config: Config,
    stores: ServerStores,
    conversation_service: ConversationService,
    reusable_conversation_id: UUID | None,
    observability_overrides: dict[str, object] | None = None,
    registry: DockerConversationRegistry | None = None,
) -> OpenAIChatCompletionResult:
    if request.stream:
        # SSE streaming needs incremental agent-event forwarding; add it separately.
        raise Invalid("Streaming chat completions are not supported yet")

    # Reads the profile and settings stores.
    start_request = await run_store(
        _conversation_request,
        request=request,
        config=config,
        stores=stores,
        conversation_id=reusable_conversation_id,
    )
    if observability_overrides:
        start_request = start_request.model_copy(update=observability_overrides)
    user_message = _latest_user_message(request.messages)
    with _exclusive_gateway_turn(reusable_conversation_id):
        agent_result = await _run_agent(
            start_request=start_request,
            user_content=_content_to_sdk_parts(user_message),
            conversation_service=conversation_service,
            reusable_conversation_id=reusable_conversation_id,
            config=config,
            registry=registry,
        )
    # EventService.get_agent_final_response() returns final text from the SDK's
    # get_agent_final_response(), so the gateway emits assistant text only.
    response = OpenAIChatCompletionResponse(
        id=f"chatcmpl-{uuid4().hex}",
        object="chat.completion",
        created=int(time.time()),
        model=request.model,
        choices=[
            OpenAIChatCompletionChoice(
                index=0,
                finish_reason="stop",
                message=OpenAIResponseMessage(
                    role="assistant",
                    content=agent_result.final_response,
                ),
            )
        ],
        usage=_openai_usage_from_tokens(agent_result.usage),
    )
    return OpenAIChatCompletionResult(
        response=response,
        conversation_id=agent_result.conversation_id,
    )


async def run_response(
    *,
    request: OpenAIResponseRequest,
    config: Config,
    stores: ServerStores,
    conversation_service: ConversationService,
    observability_overrides: dict[str, object] | None = None,
    registry: DockerConversationRegistry | None = None,
) -> OpenAIResponseResult:
    if request.stream:
        raise Invalid("Streaming responses are not supported yet")
    if request.store:
        # `store=True` promises server-side persistence retrievable through
        # GET /v1/responses/{id}, which this gateway does not provide. Rejecting
        # it is safer than silently returning a response no client can fetch.
        raise Invalid("Persistent response storage (store=True) is not supported yet")
    if request.previous_response_id:
        raise Invalid(
            "previous_response_id is not supported; replay input items instead"
        )

    user_content = _response_user_content(request)
    # Reads the profile and settings stores.
    start_request = await run_store(
        _response_conversation_request,
        request=request,
        user_content=user_content,
        config=config,
        stores=stores,
        conversation_id=None,
    )
    if observability_overrides:
        start_request = start_request.model_copy(update=observability_overrides)
    created_at = time.time()
    agent_result = await _run_agent(
        start_request=start_request,
        user_content=user_content,
        conversation_service=conversation_service,
        reusable_conversation_id=None,
        config=config,
        registry=registry,
    )
    completed_at = time.time()
    response = OpenAIResponse(
        id=_response_id(),
        created_at=created_at,
        completed_at=completed_at,
        instructions=request.instructions,
        metadata=request.metadata,
        model=request.model,
        object="response",
        output=[
            OpenAIResponseOutputMessage(
                id=f"msg_{uuid4().hex}",
                content=[
                    OpenAIResponseOutputText(
                        annotations=[],
                        text=agent_result.final_response,
                        type="output_text",
                    )
                ],
                role="assistant",
                status="completed",
                type="message",
            )
        ],
        parallel_tool_calls=False,
        previous_response_id=None,
        status="completed",
        tool_choice="none",
        tools=[],
        usage=_openai_response_usage_from_tokens(agent_result.usage),
    )
    return OpenAIResponseResult(
        response=response,
        conversation_id=agent_result.conversation_id,
    )
