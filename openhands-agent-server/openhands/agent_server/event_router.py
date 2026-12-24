"""
Local Event router for OpenHands SDK.
"""

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Annotated, Any, cast
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    Query,
)
from starlette.responses import JSONResponse

from openhands.agent_server.access import reads
from openhands.agent_server.auth import Principal, Role
from openhands.agent_server.conversation_registry import ConversationRegistry
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.dependencies import (
    check_api_credential,
    get_conversation_registry,
    get_conversation_service,
    get_event_service,
    get_read_event_service,
    get_settings_store,
)
from openhands.agent_server.errors import GatewayTimeout, error_responses
from openhands.agent_server.event_service import EventService, hide_llm_headers
from openhands.agent_server.exceptions import ServiceInactive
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
from openhands.agent_server.project_wake import project_sender_line
from openhands.agent_server.server_context import ServerContext, get_server_context
from openhands.sdk import Message, TextContent
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.conversation.types import conversation_sender
from openhands.sdk.errors import (
    Conflict,
    Invalid,
    NotFound,
    RateLimited,
    Unavailable,
    Unprocessable,
)
from openhands.sdk.event import Event, ReactionEvent
from openhands.sdk.event.ask_user import AskUserAnswerEvent
from openhands.sdk.event.user_input import (
    ASK_USER_CHOICE,
    ASK_USER_WORDS,
    UserInputAnswerEvent,
)
from openhands.sdk.user_input import AnswerValue, UserInputAnswer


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
    Normalize a filter datetime to UTC for comparison with event timestamps.

    Event timestamps are ISO strings in UTC with an explicit offset (older
    naive ones are converted when read). A naive filter datetime is assumed to
    be in server local time.

    Args:
        dt: Input datetime (may be timezone-aware or naive)

    Returns:
        Timezone-aware datetime in UTC
    """
    return dt.astimezone(UTC)


@event_read_router.get(
    "/search", responses=error_responses({NotFound: "Conversation not found"})
)
@reads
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
    event_service: EventService = Depends(get_read_event_service),
    principal: Principal = Depends(check_api_credential),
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
    items = [
        dict(event)
        if isinstance(event, dict)
        else event.model_dump(mode="json", exclude_none=True)
        for event in items
    ]
    if principal.role is Role.READ:
        items = [hide_llm_headers(event) for event in items]
    return JSONResponse(
        {
            "items": items,
            "next_page_id": next_page_id,
        }
    )


@event_read_router.get(
    "/count", responses=error_responses({NotFound: "Conversation not found"})
)
@reads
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
    event_service: EventService = Depends(get_read_event_service),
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
@reads
async def get_conversation_event(
    event_id: str,
    event_service: EventService = Depends(get_read_event_service),
    principal: Principal = Depends(check_api_credential),
) -> Event:
    """Get a local event given an id"""
    event = await event_service.get_event(event_id)
    if event is None:
        raise NotFound()
    return hide_llm_headers(event) if principal.role is Role.READ else event


@event_read_router.get("")
@reads
async def batch_get_conversation_events(
    event_ids: list[str],
    event_service: EventService = Depends(get_read_event_service),
    principal: Principal = Depends(check_api_credential),
) -> list[Event | None]:
    """Get a batch of local events given their ids, returning null for any
    missing item."""
    events = await event_service.batch_get_events(event_ids)
    if principal.role is Role.READ:
        events = [e and hide_llm_headers(e) for e in events]
    return events


@event_read_router.post("/batch")
@reads
async def batch_get_conversation_events_via_post(
    event_ids: list[str],
    event_service: EventService = Depends(get_read_event_service),
    principal: Principal = Depends(check_api_credential),
) -> list[Event | None]:
    """Browser-safe form of the batch get above.

    The canonical batch endpoint is a GET with a required JSON body, which
    `fetch` and browsers reject, so browser clients cannot call it. This POST
    alias carries the same bare JSON array of event ids and returns the same
    ordered list, with null for any missing item. The GET route is unchanged.
    """
    events = await event_service.batch_get_events(event_ids)
    if principal.role is Role.READ:
        events = [e and hide_llm_headers(e) for e in events]
    return events


@event_write_router.post(
    "",
    responses=error_responses(
        {
            Conflict: "Gateway run in progress; message not saved",
            RateLimited: "Message saved but server run capacity is full",
        }
    ),
)
async def send_message(
    conversation_id: UUID,
    request: SendMessageRequest,
    event_service: EventService = Depends(get_event_service),
    context: ServerContext = Depends(get_server_context),
) -> Success:
    """Send a message to a conversation.

    A 409 response means a gateway run is active and the message was not saved.
    If starting the run returns 429, the message is already saved. Retry the
    conversation's /run endpoint instead of resending the message.

    With ``sender_conversation_id``, the saved message records
    ``sender: "conversation:<id hex>"`` and opens with a line telling the
    receiving agent which conversation sent it, so agents and UIs can tell it
    from the user's words. The sender must be another existing conversation,
    and a sender in a project may only message its own project's
    conversations (422 otherwise).

    With ``message_id``, the request can be sent again after a lost or failed
    response: the message is saved once, under that id. Sending it again with
    ``run`` starts a run only while the conversation is idle and the message is
    still the latest one the agent would read; otherwise it answers 200 without
    starting one. If the message still waits for a run then, as in a paused
    conversation or with a later message saved after it, call the /run endpoint.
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
        await event_service.send_message(
            message, request.run, sender=sender, message_id=request.message_id
        )
    return Success()


def _refuse_during_gateway_run(event_service: EventService) -> None:
    if event_service._active_gateway_runs:
        raise Conflict("Gateway run in progress; message not saved")


async def _gateway_context(
    conversation_id: UUID,
    conversation_service: ConversationService = Depends(get_conversation_service),
    registry: ConversationRegistry = Depends(get_conversation_registry),
    principal: Principal = Depends(check_api_credential),
) -> tuple[EventService, float]:
    deadline = time.monotonic() + _GATEWAY_RUN_TIMEOUT_SECONDS
    event_service = await get_event_service(
        conversation_id, conversation_service, registry, principal
    )
    return event_service, deadline


@event_write_router.post("/_gateway/run", include_in_schema=False)
async def _gateway_run_endpoint(
    request: SendMessageRequest,
    context: tuple[EventService, float] = Depends(_gateway_context),
) -> dict[str, Any]:
    if request.sender_conversation_id is not None:
        raise Unprocessable("A gateway turn is not sent by another conversation")
    if request.message_id is not None:
        raise Unprocessable("A gateway turn does not take a message_id")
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
        }
    ),
)
async def react_to_message(
    request: ReactionRequest,
    event_service: EventService = Depends(get_event_service),
) -> ReactionEvent:
    """Add or remove the user's emoji reaction on a message.

    The reaction is saved as a `ReactionEvent` and streamed like other events;
    it does not run the agent. While tool calls wait for their results (a
    pending confirmation) it is held back and saved once they are answered.
    Without `target_event_id` it goes on the agent's latest message.
    """
    try:
        return await event_service.react(
            request.emoji, request.target_event_id, removed=request.removed
        )
    except ServiceInactive:
        raise
    except ValueError as exc:
        raise Invalid(str(exc))


user_input_router = APIRouter(
    prefix="/conversations/{conversation_id}/user_input", tags=["Events"]
)


@user_input_router.post(
    "/{request_id}/answer",
    responses=error_responses(
        {
            Invalid: "That request is not waiting, or the answer does not fit it",
            NotFound: "Item not found",
            Conflict: "Decision cards are turned off",
            RateLimited: "Answer saved but server run capacity is full",
        }
    ),
)
async def answer_user_input(
    request_id: str,
    answer: UserInputAnswer,
    event_service: EventService = Depends(get_event_service),
    settings_store: FileSettingsStore = Depends(get_settings_store),
) -> UserInputAnswerEvent:
    """Answer the request waiting on the user, and run the agent.

    The answer is MCP elicitation's: `accept` with the filled form, `decline`
    (the user skips it) or `cancel`. It is saved as a `UserInputAnswerEvent`,
    which clients use to show the card as answered, followed by a user message
    the agent reads; then the agent runs. `request_id` must be the pending
    request: one the user already answered, by the card or by writing in the
    chat, is refused (400), and so is an answer that does not fit its form.
    There is no field for another conversation to answer on the user's
    behalf. Needs the `ask_user` feature on; this check follows the switch at
    once.
    """
    return await _answer(event_service, settings_store, request_id, answer)


async def _answer(
    event_service: EventService,
    settings_store: FileSettingsStore,
    request_id: str,
    answer: UserInputAnswer,
) -> UserInputAnswerEvent:
    await require_feature_enabled(
        settings_store, "ask_user", "Decision cards are turned off"
    )
    _refuse_during_gateway_run(event_service)
    async with event_service._gateway_run_lock:
        _refuse_during_gateway_run(event_service)
        try:
            return await event_service.answer_user_input(request_id, answer)
        except ServiceInactive:
            raise
        except ValueError as exc:
            raise Invalid(str(exc))


ask_user_router = APIRouter(
    prefix="/conversations/{conversation_id}/ask_user", tags=["Events"]
)


@ask_user_router.post(
    "/answer",
    deprecated=True,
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
    """Answer the agent's pending `ask_user` question by option index.

    Saves the same `UserInputAnswerEvent` as the `user_input` route and
    returns it in this route's older shape.

    Deprecated since v1.74.0 and scheduled for removal in v1.79.0.
    Use ``POST /conversations/{conversation_id}/user_input/{request_id}/answer``
    instead.
    """
    content: dict[str, AnswerValue] = {}
    label: str | None = None
    if request.option_index is not None:
        pending = event_service.pending_user_input()
        choice = (
            pending.choice
            if pending is not None and pending.request_id == request.ask_id
            else None
        )
        if choice is None:
            raise Invalid("That question is not waiting for an answer.")
        if request.option_index >= len(choice.options):
            raise Invalid(
                f"The question has {len(choice.options)} options; "
                f"there is no option {request.option_index}."
            )
        label = choice.options[request.option_index].const
        content[ASK_USER_CHOICE] = label
    words = (request.text or "").strip()
    if words:
        content[ASK_USER_WORDS] = words
    event = await _answer(
        event_service,
        settings_store,
        request.ask_id,
        UserInputAnswer(action="accept", content=content or None),
    )
    return AskUserAnswerEvent(
        id=event.id,
        timestamp=event.timestamp,
        parent_id=event.parent_id,
        ask_id=request.ask_id,
        option_index=request.option_index,
        option_label=label,
        text=words or None,
    )


event_router = APIRouter()
event_router.include_router(event_read_router)
event_router.include_router(event_write_router)
event_router.include_router(reaction_router)
event_router.include_router(user_input_router)
event_router.include_router(ask_user_router)
