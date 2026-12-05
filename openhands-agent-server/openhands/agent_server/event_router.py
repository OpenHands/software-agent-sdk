"""
Local Event router for OpenHands SDK.
"""

import asyncio
import logging
import time
from datetime import datetime
from typing import Annotated, Any, cast
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    Query,
    Request,
)
from starlette.responses import JSONResponse

from openhands.agent_server.conversation_registry import ConversationRegistry
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.dependencies import (
    get_conversation_registry,
    get_conversation_service,
    get_event_service,
    get_settings_store,
)
from openhands.agent_server.errors import GatewayTimeout, error_responses
from openhands.agent_server.event_service import EventService
from openhands.agent_server.exceptions import ServiceInactive, TrajectoryCaptureDisabled
from openhands.agent_server.experimental_features import (
    host_experimental_features,
    is_enabled,
)
from openhands.agent_server.message_sender import SenderError, sender_message_line
from openhands.agent_server.models import (
    AskUserAnswerRequest,
    ConfirmationResponseRequest,
    EventSortOrder,
    ReactionRequest,
    SendMessageRequest,
    Success,
)
from openhands.agent_server.openai.usage import token_usage_delta
from openhands.agent_server.persistence import (
    FileSettingsStore,
    SettingsStore,
    run_store,
)
from openhands.agent_server.persistence.trajectory_webhook import ingress_reference
from openhands.agent_server.project_wake import project_sender_line
from openhands.agent_server.server_context import ServerContext, get_server_context
from openhands.sdk import Message, TextContent
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.conversation.types import conversation_sender
from openhands.sdk.errors import (
    Conflict,
    Invalid,
    NotFound,
    PreconditionFailed,
    RateLimited,
    Unavailable,
    Unprocessable,
)
from openhands.sdk.event import Event, ReactionEvent
from openhands.sdk.event.ask_user import AskUserAnswerEvent
from openhands.sdk.observability.trajectory_capture import shadow_spool_for, use_ingress


event_read_router = APIRouter(
    prefix="/conversations/{conversation_id}/events", tags=["Events"]
)
event_write_router = APIRouter(
    prefix="/conversations/{conversation_id}/events", tags=["Events"]
)
logger = logging.getLogger(__name__)
_GATEWAY_RUN_TIMEOUT_SECONDS = 120.0


# Read methods


def normalize_datetime_to_server_timezone(dt: datetime) -> datetime:
    """
    Normalize datetime to server timezone for consistent comparison with events.

    Event timestamps are stored as naive datetimes in server local time.
    This function ensures filter datetimes are also naive in server local time
    so they can be compared correctly.

    If the datetime has timezone info, convert to server native timezone and
    strip the tzinfo to make it naive.
    If it's naive (no timezone), assume it's already in server timezone.

    Args:
        dt: Input datetime (may be timezone-aware or naive)

    Returns:
        Naive datetime in server local time
    """
    if dt.tzinfo is not None:
        # Timezone-aware: convert to server native timezone, then make naive
        return dt.astimezone(None).replace(tzinfo=None)
    else:
        # Naive datetime: assume it's already in server timezone
        return dt


@event_read_router.get(
    "/search", responses=error_responses({NotFound: "Conversation not found"})
)
async def search_conversation_events(
    page_id: Annotated[
        str | None,
        Query(title="Optional next_page_id from the previously returned page"),
    ] = None,
    limit: Annotated[
        int,
        Query(title="The max number of results in the page", gt=0, le=100),
    ] = 100,
    kind: Annotated[
        str | None,
        Query(
            title="Optional filter by event kind/type (e.g., ActionEvent, MessageEvent)"
        ),
    ] = None,
    source: Annotated[
        str | None,
        Query(title="Optional filter by event source (e.g., agent, user, environment)"),
    ] = None,
    body: Annotated[
        str | None,
        Query(title="Optional filter by message content (case-insensitive)"),
    ] = None,
    sort_order: Annotated[
        EventSortOrder,
        Query(title="Sort order for events"),
    ] = EventSortOrder.TIMESTAMP,
    timestamp__gte: Annotated[
        datetime | None,
        Query(title="Filter: event timestamp >= this datetime"),
    ] = None,
    timestamp__lt: Annotated[
        datetime | None,
        Query(title="Filter: event timestamp < this datetime"),
    ] = None,
    event_service: EventService = Depends(get_event_service),
) -> JSONResponse:
    """Search / List local events"""

    # Normalize timezone-aware datetimes to server timezone
    normalized_gte = (
        normalize_datetime_to_server_timezone(timestamp__gte)
        if timestamp__gte
        else None
    )
    normalized_lt = (
        normalize_datetime_to_server_timezone(timestamp__lt) if timestamp__lt else None
    )

    page = await event_service.search_events(
        page_id, limit, kind, source, body, sort_order, normalized_gte, normalized_lt
    )
    if isinstance(page, dict):
        items = cast(list[Any], page.get("items", []))
        next_page_id = cast(str | None, page.get("next_page_id"))
    else:
        items = page.items
        next_page_id = page.next_page_id
    return JSONResponse(
        {
            "items": [
                dict(event)
                if isinstance(event, dict)
                else event.model_dump(mode="json", exclude_none=True)
                for event in items
            ],
            "next_page_id": next_page_id,
        }
    )


@event_read_router.get(
    "/count", responses=error_responses({NotFound: "Conversation not found"})
)
async def count_conversation_events(
    kind: Annotated[
        str | None,
        Query(
            title="Optional filter by event kind/type (e.g., ActionEvent, MessageEvent)"
        ),
    ] = None,
    source: Annotated[
        str | None,
        Query(title="Optional filter by event source (e.g., agent, user, environment)"),
    ] = None,
    body: Annotated[
        str | None,
        Query(title="Optional filter by message content (case-insensitive)"),
    ] = None,
    timestamp__gte: Annotated[
        datetime | None,
        Query(title="Filter: event timestamp >= this datetime"),
    ] = None,
    timestamp__lt: Annotated[
        datetime | None,
        Query(title="Filter: event timestamp < this datetime"),
    ] = None,
    event_service: EventService = Depends(get_event_service),
) -> int:
    """Count local events matching the given filters"""
    # Normalize timezone-aware datetimes to server timezone
    normalized_gte = (
        normalize_datetime_to_server_timezone(timestamp__gte)
        if timestamp__gte
        else None
    )
    normalized_lt = (
        normalize_datetime_to_server_timezone(timestamp__lt) if timestamp__lt else None
    )

    count = await event_service.count_events(
        kind, source, body, normalized_gte, normalized_lt
    )

    return count


@event_read_router.get(
    "/{event_id}", responses=error_responses({NotFound: "Item not found"})
)
async def get_conversation_event(
    event_id: str,
    event_service: EventService = Depends(get_event_service),
) -> Event:
    """Get a local event given an id"""
    event = await event_service.get_event(event_id)
    if event is None:
        raise NotFound()
    return event


@event_read_router.get("")
async def batch_get_conversation_events(
    event_ids: list[str],
    event_service: EventService = Depends(get_event_service),
) -> list[Event | None]:
    """Get a batch of local events given their ids, returning null for any
    missing item."""
    events = await event_service.batch_get_events(event_ids)
    return events


@event_read_router.post("/batch")
async def batch_get_conversation_events_via_post(
    event_ids: list[str],
    event_service: EventService = Depends(get_event_service),
) -> list[Event | None]:
    """Browser-safe form of the batch get above.

    The canonical batch endpoint is a GET with a required JSON body, which
    `fetch` and browsers reject, so browser clients cannot call it. This POST
    alias carries the same bare JSON array of event ids and returns the same
    ordered list, with null for any missing item. The GET route is unchanged.
    """
    events = await event_service.batch_get_events(event_ids)
    return events


@event_write_router.post(
    "",
    response_model=Success,
    responses=error_responses(
        {
            Conflict: "Gateway run in progress or trajectory input conflict",
            RateLimited: "Message saved but server run capacity is full",
        }
    ),
)
async def send_message(
    conversation_id: UUID,
    request: SendMessageRequest,
    event_service: EventService = Depends(get_event_service),
    context: ServerContext = Depends(get_server_context),
    *,
    http_request: Request,
) -> Success | JSONResponse:
    """Send a message to a conversation.

    A gateway run in progress rejects the message with 409 before saving it.
    For trajectory inputs, a 409 with ``trajectory_run_unresolved`` means the
    message is saved but the previous run's outcome is unknown. Review the
    conversation before resuming with POST /run.
    If starting the run returns 429, the message is already saved. Retry the
    conversation's /run endpoint instead of resending the message.

    With ``sender_conversation_id``, the saved message records
    ``sender: "conversation:<id hex>"`` and opens with a line telling the
    receiving agent which conversation sent it, so agents and UIs can tell it
    from the user's words. The sender must be another existing conversation,
    and a sender in a project may only message its own project's
    conversations (422 otherwise).
    """
    content = list(request.content)
    sender: str | None = None
    if request.sender_conversation_id is not None:
        if context.conversation_service is None:
            raise Unavailable("Conversation service is not available")
        try:
            sender_line = await sender_message_line(
                context.conversation_service,
                request.sender_conversation_id,
                conversation_id,
            )
            sender_line = (
                await project_sender_line(
                    context.conversation_service,
                    request.sender_conversation_id,
                    event_service.stored.tags,
                )
                or sender_line
            )
        except SenderError as e:
            raise Unprocessable(str(e))
        content.insert(0, TextContent(text=sender_line))
        sender = conversation_sender(request.sender_conversation_id)
    message = Message(role=request.role, content=content)
    # The inner gateway route holds the lock for its whole turn; refuse before
    # waiting on it so a direct event fails fast instead of queuing behind it.
    _refuse_during_gateway_run(event_service)
    async with event_service._gateway_run_lock:
        _refuse_during_gateway_run(event_service)
        forwarded = http_request.headers.get("X-OpenHands-Trajectory-Ingress")
        forwarded_ref = ingress_reference(forwarded)
        ingress_enabled = (
            isinstance(event_service, EventService)
            and event_service.trajectory_ingress_enabled is True
        )
        if forwarded is not None:
            if forwarded_ref is None:
                raise PreconditionFailed(
                    "Conversation trajectory ingress is unavailable"
                )
            if not ingress_enabled:
                if shadow_spool_for(str(conversation_id)) is None:
                    raise TrajectoryCaptureDisabled()
                raise PreconditionFailed(
                    "Conversation trajectory ingress is unavailable"
                )
        if not ingress_enabled:
            await event_service.send_message(message, request.run, sender=sender)
            return Success()
        with use_ingress(forwarded_ref):
            event_id = await event_service.send_message(
                message,
                request.run,
                sender=sender,
                ingress_channel="agent_server_api",
                request_id=ingress_reference(
                    http_request.headers.get("Idempotency-Key")
                ),
            )
        if event_id is not None:
            return JSONResponse(
                Success().model_dump(mode="json"),
                headers={"X-OpenHands-Trajectory-Event-ID": event_id},
            )
    return Success()


def _refuse_during_gateway_run(event_service: EventService) -> None:
    if event_service._active_gateway_runs:
        raise Conflict("Gateway run in progress; message not saved")


async def _gateway_context(
    conversation_id: UUID,
    conversation_service: ConversationService = Depends(get_conversation_service),
    registry: ConversationRegistry = Depends(get_conversation_registry),
) -> tuple[EventService, float]:
    deadline = time.monotonic() + _GATEWAY_RUN_TIMEOUT_SECONDS
    event_service = await get_event_service(
        conversation_id, conversation_service, registry
    )
    return event_service, deadline


@event_write_router.post("/_gateway/run", include_in_schema=False)
async def _gateway_run_endpoint(
    request: SendMessageRequest,
    context: tuple[EventService, float] = Depends(_gateway_context),
) -> dict[str, Any]:
    if request.sender_conversation_id is not None:
        raise Unprocessable("A gateway turn is not sent by another conversation")
    event_service, deadline = context
    return await run_gateway_message(request, event_service, deadline=deadline)


async def run_gateway_message(
    request: SendMessageRequest,
    event_service: EventService,
    *,
    deadline: float | None = None,
) -> dict[str, Any]:
    """Run one gateway turn at a time for this conversation."""
    if deadline is None:
        deadline = time.monotonic() + _GATEWAY_RUN_TIMEOUT_SECONDS
    event_service._active_gateway_runs += 1
    try:
        try:
            await asyncio.wait_for(
                event_service._gateway_run_lock.acquire(),
                timeout=deadline - time.monotonic(),
            )
        except TimeoutError as exc:
            raise GatewayTimeout(retry_safe=True) from exc
        try:
            return await _run_gateway_message(request, event_service, deadline)
        finally:
            event_service._gateway_run_lock.release()
    finally:
        event_service._active_gateway_runs -= 1


async def _run_gateway_message(
    request: SendMessageRequest, event_service: EventService, deadline: float
) -> dict[str, Any]:
    """Save the message only after run capacity is available."""
    while event_service._run_task is not None:
        try:
            await event_service.wait_for_run_completion(
                timeout=max(0, deadline - time.monotonic())
            )
        except TimeoutError as exc:
            raise GatewayTimeout(retry_safe=True) from exc

    state_before = await event_service.get_state()
    min_event_count = len(state_before.events) + 1
    usage_before = state_before.stats.get_combined_metrics().accumulated_token_usage
    run_slot = await event_service.reserve_run_slot()
    try:
        if time.monotonic() >= deadline:
            raise GatewayTimeout(retry_safe=True)

        await event_service.send_message(
            request.create_message(), run=True, run_slot=run_slot
        )
    finally:
        if run_slot is not None:
            run_slot.release()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise GatewayTimeout(retry_safe=False)
        try:
            run_status = await event_service.wait_for_run_completion(timeout=remaining)
        except TimeoutError as exc:
            raise GatewayTimeout(retry_safe=False) from exc

        state = await event_service.get_state()
        if len(state.events) > min_event_count and (
            run_status.is_terminal()
            or run_status
            in (
                ConversationExecutionStatus.PAUSED,
                ConversationExecutionStatus.WAITING_FOR_CONFIRMATION,
            )
        ):
            break
        await asyncio.sleep(0.1)
    usage = token_usage_delta(
        usage_before, state.stats.get_combined_metrics().accumulated_token_usage
    )
    return {
        "status": run_status.value,
        "final_response": await event_service.get_agent_final_response(),
        "usage": usage.model_dump(mode="json") if usage is not None else None,
    }


@event_write_router.post(
    "/respond_to_confirmation",
    responses=error_responses(
        {
            NotFound: "Item not found",
            RateLimited: "Server conversation run capacity is full",
        }
    ),
)
async def respond_to_confirmation(
    request: ConfirmationResponseRequest,
    event_service: EventService = Depends(get_event_service),
) -> Success:
    """Accept or reject a pending action in confirmation mode."""
    await event_service.respond_to_confirmation(request)
    return Success()


reaction_router = APIRouter(
    prefix="/conversations/{conversation_id}/reactions", tags=["Events"]
)


async def require_feature_enabled(
    settings_store: SettingsStore, key: str, off_detail: str
) -> None:
    """Refuse with 409 unless the user has experimental feature ``key`` on.

    A Docker runtime's server finds the user's switch on the host, which
    checks it before forwarding the request, so this check is skipped there.
    """
    if host_experimental_features() is not None:
        return
    try:
        features = await run_store(settings_store.experimental_features)
    except (PermissionError, OSError):
        raise Conflict("Cannot read the settings file to check the feature flag")
    if not is_enabled(features, key):
        raise Conflict(off_detail)


@reaction_router.post(
    "",
    responses=error_responses(
        {
            Invalid: "There is no such message to react to",
            NotFound: "Item not found",
            Conflict: "Conversation reactions are turned off",
        }
    ),
)
async def react_to_message(
    request: ReactionRequest,
    event_service: EventService = Depends(get_event_service),
    settings_store: FileSettingsStore = Depends(get_settings_store),
) -> ReactionEvent:
    """Add or remove the user's emoji reaction on a message.

    The reaction is saved as a `ReactionEvent` and streamed like other events;
    it does not run the agent. While tool calls wait for their results (a
    pending confirmation) it is held back and saved once they are answered.
    Without `target_event_id` it goes on the agent's latest message. Needs
    the `conversation_reactions` feature on;
    unlike the agent's tools, which a conversation gets when it starts, this
    check follows the switch at once.
    """
    await require_feature_enabled(
        settings_store,
        "conversation_reactions",
        "Conversation reactions are turned off",
    )
    try:
        return await event_service.react(
            request.emoji, request.target_event_id, removed=request.removed
        )
    except ServiceInactive:
        raise
    except ValueError as exc:
        raise Invalid(str(exc))


ask_user_router = APIRouter(
    prefix="/conversations/{conversation_id}/ask_user", tags=["Events"]
)


@ask_user_router.post(
    "/answer",
    responses=error_responses(
        {
            Invalid: "That question is not waiting for an answer",
            NotFound: "Item not found",
            Conflict: "Decision cards are turned off",
            RateLimited: "Answer saved but server run capacity is full",
        }
    ),
)
async def answer_ask_user(
    request: AskUserAnswerRequest,
    event_service: EventService = Depends(get_event_service),
    settings_store: FileSettingsStore = Depends(get_settings_store),
) -> AskUserAnswerEvent:
    """Answer the agent's pending `ask_user` question, and run the agent.

    Pick an option (`option_index`), give words (`text`), or both. The answer
    is saved as an `AskUserAnswerEvent`, which clients use to show the card as
    answered, followed by a user message the agent reads; then the agent runs.
    `ask_id` must be the pending question: one the user already answered,
    by a tap or by writing in the chat, is refused (400). There is no field
    for another conversation to answer on the user's behalf. Needs the
    `ask_user` feature on; this check follows the switch at once.
    """
    await require_feature_enabled(
        settings_store, "ask_user", "Decision cards are turned off"
    )
    _refuse_during_gateway_run(event_service)
    async with event_service._gateway_run_lock:
        _refuse_during_gateway_run(event_service)
        try:
            return await event_service.answer_ask(
                request.ask_id, request.option_index, request.text
            )
        except ServiceInactive:
            raise
        except ValueError as exc:
            raise Invalid(str(exc))


event_router = APIRouter()
event_router.include_router(event_read_router)
event_router.include_router(event_write_router)
event_router.include_router(reaction_router)
event_router.include_router(ask_user_router)
