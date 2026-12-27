"""
WebSocket endpoints for OpenHands SDK.

These endpoints are separate from the main API routes to handle WebSocket-specific
authentication.  Three auth methods are supported (highest to lowest precedence):

1. **First-message auth** (recommended): The client sends
   ``{"type": "auth", "token": "<jwt>"}`` (a signed JWT with the ``api`` scope) or
   ``{"type": "auth", "session_api_key": "..."}`` as the very first WebSocket
   frame after the connection opens.  This keeps tokens out of URLs and
   therefore out of reverse-proxy / load-balancer access logs.
2. Credentials on the upgrade request — deprecated, kept for backwards compat:
   the ``session_api_key`` query parameter, the ``X-Session-API-Key`` header or
   the ``Authorization: Bearer <jwt>`` header. Browsers cannot set headers on a
   WebSocket, so only non-browser clients can use the headers; first-message
   auth works for every client.
"""

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import (
    APIRouter,
    Depends,
    Query,
    WebSocket,
    WebSocketDisconnect,
)
from starlette.websockets import WebSocketState

from openhands.agent_server.access import authorize
from openhands.agent_server.auth import Principal, Role, authenticate
from openhands.agent_server.bash_service import BashEventService
from openhands.agent_server.config import Config
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.dependencies import (
    get_config,
    get_conversation_service,
    get_server_bash_event_service,
)
from openhands.agent_server.event_router import normalize_datetime_to_server_timezone
from openhands.agent_server.event_service import hide_llm_headers
from openhands.agent_server.exceptions import CredentialBindingActivationRequired
from openhands.agent_server.models import (
    BashError,
    BashEventBase,
    BashOutput,
    ExecuteBashRequest,
    ServerErrorEvent,
)
from openhands.agent_server.pub_sub import MaxSubscribersError, Subscriber
from openhands.sdk import Event, Message
from openhands.sdk.errors import Conflict
from openhands.sdk.event import StreamingDeltaEvent
from openhands.sdk.event.conversation_state import (
    FULL_STATE_KEY,
    ConversationStateUpdateEvent,
)
from openhands.sdk.utils.paging import page_iterator


conversation_sockets_router = APIRouter(prefix="/sockets", tags=["WebSockets"])
bash_sockets_router = APIRouter(prefix="/sockets", tags=["WebSockets"])
logger = logging.getLogger(__name__)


def _websocket_bearer_token(websocket: WebSocket) -> str | None:
    scheme, _, credentials = websocket.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not credentials.strip():
        return None
    return credentials.strip()


def _resolve_websocket_session_api_key(
    websocket: WebSocket,
    session_api_key: str | None,
) -> str | None:
    """Resolve the session API key from multiple sources.

    Precedence order (highest to lowest):
    1. Query parameter (session_api_key) - for browser compatibility
    2. X-Session-API-Key header - for non-browser clients

    Returns None if no key is provided in any source.
    """
    if session_api_key is not None:
        return session_api_key

    header_key = websocket.headers.get("x-session-api-key")
    if header_key is not None:
        return header_key

    return None


# Give clients 10 seconds to send auth frame after connection opens.
# This balances security (don't hold connections indefinitely) with
# accommodating slow networks and client startup time.
_FIRST_MESSAGE_AUTH_TIMEOUT_SECONDS = 10


async def _accept_authenticated_websocket(
    websocket: WebSocket,
    session_api_key: str | None,
    config: Config,
    allow_read: bool = False,
) -> Principal | None:
    """Authenticate and accept the socket, or close with an auth error.

    Returns who the socket was authenticated as, or ``None`` once closed.
    With ``allow_read`` an ``api:read`` token is accepted; the caller must then
    check each inbound frame with :func:`authorize`.

    Authentication is attempted in the following order:

    1. Query parameter / ``X-Session-API-Key`` / ``Authorization: Bearer``
       (all deprecated).
    2. First-message auth — the client sends ``{"type": "auth", "token": "<jwt>"}``
       or ``{"type": "auth", "session_api_key": "..."}`` as the first frame.

    The WebSocket is always *accepted* before first-message auth is attempted
    because raw WebSocket requires ``accept()`` before any frames can be read.
    """
    # Nothing presented: only a server that requires no credential passes.
    principal = authenticate(config)
    if principal is not None:
        await websocket.accept()
        return principal

    resolved_key = _resolve_websocket_session_api_key(websocket, session_api_key)
    bearer_token = _websocket_bearer_token(websocket)

    # Credential supplied on the upgrade request (query param or headers).
    if resolved_key is not None or bearer_token is not None:
        principal = authenticate(
            config, resolved_key, bearer_token=bearer_token, allow_read=allow_read
        )
        if principal is not None:
            logger.warning(
                "Credentials passed on the WebSocket upgrade request (query "
                "param or headers) are deprecated. Use first-message auth instead."
            )
            await websocket.accept()
            return principal
        logger.warning("WebSocket authentication failed: invalid credential")
        await websocket.close(code=4001, reason="Authentication failed")
        return None

    # First-message auth: we must accept() before reading frames because the
    # WebSocket protocol requires the handshake to complete first.  The legacy
    # path above can reject *before* accepting (close on an un-accepted socket
    # sends an HTTP 403-style response), but here we need to read a frame.
    await websocket.accept()
    try:
        raw = await asyncio.wait_for(
            websocket.receive_text(),
            timeout=_FIRST_MESSAGE_AUTH_TIMEOUT_SECONDS,
        )
        data = json.loads(raw)
    except TimeoutError:
        logger.warning(
            "WebSocket first-message auth failed: timeout waiting for auth frame"
        )
        await _safe_close_websocket(
            websocket, code=4001, reason="Authentication failed"
        )
        return None
    except json.JSONDecodeError:
        logger.warning("WebSocket first-message auth failed: malformed JSON")
        await _safe_close_websocket(
            websocket, code=4001, reason="Authentication failed"
        )
        return None
    except WebSocketDisconnect:
        logger.warning("WebSocket first-message auth failed: client disconnected")
        await _safe_close_websocket(
            websocket, code=4001, reason="Authentication failed"
        )
        return None

    if not isinstance(data, dict):
        logger.warning(
            "WebSocket first-message auth failed: payload is not a JSON object"
        )
        await _safe_close_websocket(
            websocket, code=4001, reason="Authentication failed"
        )
        return None
    if data.get("type") != "auth":
        logger.warning("WebSocket first-message auth failed: wrong message type")
        await _safe_close_websocket(
            websocket, code=4001, reason="Authentication failed"
        )
        return None
    presented_key = data.get("session_api_key")
    presented_token = data.get("token")
    principal = authenticate(
        config,
        presented_key if isinstance(presented_key, str) else None,
        bearer_token=presented_token if isinstance(presented_token, str) else None,
        allow_read=allow_read,
    )
    if principal is None:
        logger.warning("WebSocket first-message auth failed: invalid credential")
        await _safe_close_websocket(
            websocket, code=4001, reason="Authentication failed"
        )
        return None

    logger.info("WebSocket authenticated via first-message auth")
    return principal


@conversation_sockets_router.websocket("/events/{conversation_id}")
async def events_socket(
    conversation_id: UUID,
    websocket: WebSocket,
    session_api_key: Annotated[str | None, Query(alias="session_api_key")] = None,
    resend_mode: Annotated[
        Literal["all", "since"] | None,
        Query(
            description=(
                "Mode for resending historical events on connect. "
                "'all' sends all events, 'since' sends events after 'after_timestamp'."
            )
        ),
    ] = None,
    after_timestamp: Annotated[
        datetime | None,
        Query(
            description=(
                "Required when resend_mode='since'. Events with timestamp >= this "
                "value will be sent. Accepts ISO 8601 format. Timezone-aware "
                "datetimes are converted to server local time; naive datetimes "
                "assumed in server timezone."
            )
        ),
    ] = None,
    # Deprecated parameter - kept for backward compatibility
    resend_all: Annotated[
        bool,
        Query(
            include_in_schema=False,
            deprecated=True,
        ),
    ] = False,
    config: Config = Depends(get_config),
    conv_service: ConversationService = Depends(get_conversation_service),
):
    """WebSocket endpoint for conversation events.

    Args:
        conversation_id: The conversation ID to subscribe to.
        websocket: The WebSocket connection.
        session_api_key: Optional API key for authentication.
        resend_mode: Mode for resending historical events on connect.
            - 'all': Resend all existing events
            - 'since': Resend events after 'after_timestamp' (requires after_timestamp)
            - None: Don't resend, just subscribe to new events
        after_timestamp: Required when resend_mode='since'. Events with
            timestamp >= this value will be sent. Timestamps are interpreted in
            server local time. Timezone-aware datetimes are converted to server
            timezone. Enables efficient bi-directional loading where REST fetches
            historical events and WebSocket handles events after a specific point.
        resend_all: DEPRECATED. Use resend_mode='all' instead. Kept for
            backward compatibility - if True and resend_mode is None, behaves
            as resend_mode='all'.
    """
    principal = await _accept_authenticated_websocket(
        websocket, session_api_key, config, allow_read=True
    )
    if principal is None:
        return

    logger.info(f"Event Websocket Connected: {conversation_id}")
    try:
        event_service = await conv_service.get_event_service(
            conversation_id, wake=principal.role is Role.WRITE
        )
    except CredentialBindingActivationRequired:
        await websocket.close(
            code=1013,
            reason="credential_binding_activation_required",
        )
        return
    except Conflict:  # a reader never wakes an idle conversation
        await websocket.close(code=1013, reason="conversation_not_running")
        return
    if event_service is None:
        logger.warning(f"Converation not found: {conversation_id}")
        await websocket.close(code=4004, reason="Conversation not found")
        return

    subscriber = _WebSocketSubscriber(
        websocket,
        buffering=resend_mode is not None or resend_all,
        reader=principal.role is Role.READ,
    )
    try:
        subscriber_id = await event_service.subscribe_to_events(subscriber)
    except MaxSubscribersError:
        logger.warning(f"Subscriber limit reached for conversation {conversation_id}")
        await websocket.close(
            code=1013, reason="Too many connections for this conversation"
        )
        return

    # Determine effective resend mode (handle deprecated resend_all)
    effective_mode = resend_mode
    if effective_mode is None and resend_all:
        logger.warning(
            "resend_all is deprecated, use resend_mode='all' instead: "
            f"{conversation_id}"
        )
        effective_mode = "all"

    # Normalize timezone-aware datetimes to server timezone
    normalized_after_timestamp = (
        normalize_datetime_to_server_timezone(after_timestamp)
        if after_timestamp
        else None
    )

    try:
        # Resend existing events based on mode
        if effective_mode == "all":
            logger.info(f"Resending all events: {conversation_id}")
            async for event in page_iterator(event_service.search_events):
                await subscriber.send_replayed(event)
        elif effective_mode == "since":
            if not normalized_after_timestamp:
                logger.warning(
                    f"resend_mode='since' requires after_timestamp, "
                    f"no events will be resent: {conversation_id}"
                )
            else:
                logger.info(
                    f"Resending events since {normalized_after_timestamp}: "
                    f"{conversation_id}"
                )
                async for event in page_iterator(
                    event_service.search_events,
                    timestamp__gte=normalized_after_timestamp,
                ):
                    await subscriber.send_replayed(event)
        await subscriber.go_live()

        # Listen for messages over the socket
        while True:
            try:
                data = await _receive_json_until_expiry(websocket, principal)
                if _is_auth_control_message(data):
                    logger.debug(
                        "ignoring redundant auth control frame: %s",
                        conversation_id,
                    )
                    continue
                logger.info(f"Received message: {conversation_id}")
                authorize(config, principal, websocket)
                message = Message.model_validate(data)
                await event_service.send_message(message, True)
            except WebSocketDisconnect:
                logger.info("Event websocket disconnected")
                return
            except Exception as e:
                # Something went wrong - Tell the client so they can handle it
                try:
                    error_event = ServerErrorEvent(
                        source="environment",
                        code=e.__class__.__name__,
                        detail=str(e),
                    )
                    dumped = error_event.model_dump(mode="json", exclude_none=True)
                    await websocket.send_json(dumped)
                    # Log after - if send event raises an error logging is handled
                    # in the except block
                    logger.exception("error_in_subscription")
                except Exception:
                    # Sending the error event failed - likely a closed socket
                    logger.info("Event websocket disconnected")
                    logger.debug("error_sending_error")
                    await _safe_close_websocket(websocket)
                    return
    finally:
        await event_service.unsubscribe_from_events(subscriber_id)


@bash_sockets_router.websocket("/bash-events")
async def bash_events_socket(
    websocket: WebSocket,
    session_api_key: Annotated[str | None, Query(alias="session_api_key")] = None,
    resend_mode: Annotated[
        Literal["all"] | None,
        Query(
            description=(
                "Mode for resending historical events on connect. "
                "'all' sends all events."
            )
        ),
    ] = None,
    # Deprecated parameter - kept for backward compatibility
    resend_all: Annotated[
        bool,
        Query(
            include_in_schema=False,
            deprecated=True,
        ),
    ] = False,
    config: Config = Depends(get_config),
    bash_service: BashEventService = Depends(get_server_bash_event_service),
):
    """WebSocket endpoint for bash events.

    Args:
        websocket: The WebSocket connection.
        session_api_key: Optional API key for authentication.
        resend_mode: Mode for resending historical events on connect.
            - 'all': Resend all existing bash events
            - None: Don't resend, just subscribe to new events
        resend_all: DEPRECATED. Use resend_mode='all' instead.
    """
    principal = await _accept_authenticated_websocket(
        websocket, session_api_key, config, allow_read=True
    )
    if principal is None:
        return

    logger.info("Bash Websocket Connected")
    try:
        subscriber_id = await bash_service.subscribe_to_events(
            _BashWebSocketSubscriber(websocket)
        )
    except MaxSubscribersError:
        logger.warning("Subscriber limit reached for bash events")
        await websocket.close(code=1013, reason="Too many bash event connections")
        return

    # Determine effective resend mode (handle deprecated resend_all)
    effective_mode = resend_mode
    if effective_mode is None and resend_all:
        logger.warning("resend_all is deprecated, use resend_mode='all' instead")
        effective_mode = "all"

    try:
        # Resend all existing events if requested
        if effective_mode == "all":
            logger.info("Resending bash events")
            async for event in page_iterator(bash_service.search_bash_events):
                await _send_bash_event(event, websocket)

        while True:
            try:
                # Keep the connection alive and handle any incoming messages
                data = await _receive_json_until_expiry(websocket, principal)
                if _is_auth_control_message(data):
                    continue
                authorize(config, principal, websocket)
                logger.info("Received bash request")
                request = ExecuteBashRequest.model_validate(data)
                await bash_service.start_bash_command(request)
            except WebSocketDisconnect:
                logger.info("Bash websocket disconnected")
                return
            except Exception as e:
                try:
                    error_event = BashError(
                        code=e.__class__.__name__,
                        detail=str(e),
                    )
                    dumped = error_event.model_dump(mode="json")
                    await websocket.send_json(dumped)
                    logger.error(
                        "error_in_bash_event_subscription (error_type=%s)",
                        type(e).__name__,
                    )
                except Exception as send_error:
                    logger.info("Bash websocket disconnected")
                    logger.debug(
                        "error_sending_bash_error (error_type=%s, send_error_type=%s)",
                        type(e).__name__,
                        type(send_error).__name__,
                    )
                    await _safe_close_websocket(websocket)
                    return
    finally:
        await bash_service.unsubscribe_from_events(subscriber_id)


async def _send_event(event: Event, websocket: WebSocket):
    if not _is_websocket_connected(websocket):
        # Client already disconnected; the pub/sub callback was racing with
        # cleanup. Avoid noisy tracebacks from starlette refusing to send.
        logger.debug("skip_sending_event_socket_disconnected: %r", event)
        return
    try:
        await websocket.send_json(event.model_dump(mode="json", exclude_none=True))
    except (RuntimeError, WebSocketDisconnect) as e:
        # Expected race: client disconnected between our state check and send.
        logger.debug("error_sending_event_disconnected: %r (%s)", event, e)
    except Exception:
        logger.exception("error_sending_event: %r", event, stack_info=True)


def _is_auth_control_message(data: object) -> bool:
    """Match redundant auth frames left unread after legacy authentication."""
    return (
        isinstance(data, dict)
        and data.get("type") == "auth"
        and set(data) <= {"type", "session_api_key", "token"}
    )


async def _safe_close_websocket(
    websocket: WebSocket,
    code: int = 1000,
    reason: str = "Connection closed",
):
    try:
        await websocket.close(code=code, reason=reason)
    except Exception:
        # WebSocket may already be closed or in inconsistent state
        logger.debug("WebSocket close failed (may already be closed)")


# A peer that stopped reading must not hold up the DELETE or the shutdown.
SUBSCRIBER_CLOSE_TIMEOUT_SECONDS = 5.0


async def _close_subscribed_websocket(
    websocket: WebSocket, code: int, reason: str
) -> None:
    try:
        await asyncio.wait_for(
            _safe_close_websocket(websocket, code=code, reason=reason),
            timeout=SUBSCRIBER_CLOSE_TIMEOUT_SECONDS,
        )
    except TimeoutError:
        logger.info("WebSocket close timed out; peer is not reading")


def _is_websocket_connected(websocket: WebSocket) -> bool:
    """Best-effort check that the websocket is still in the CONNECTED state.

    Starlette raises ``RuntimeError('Cannot call "send" once a close message
    has been sent.')`` if we try to send on a socket whose ``application_state``
    is ``DISCONNECTED``. Pre-checking avoids noisy tracebacks when a pub/sub
    callback fires after the peer has gone away.

    Returns ``True`` when the state is unknown (e.g. tests using ``MagicMock``)
    so callers still attempt the send and get the original behaviour.
    """
    app_state = getattr(websocket, "application_state", None)
    client_state = getattr(websocket, "client_state", None)
    if app_state is WebSocketState.DISCONNECTED:
        return False
    if client_state is WebSocketState.DISCONNECTED:
        return False
    return True


async def _receive_json_until_expiry(websocket: WebSocket, principal: Principal):
    """The client's next frame. A token's socket is closed (4001) when the
    token lapses, idle or not, so a removed or demoted member reconnects with
    a fresh token instead of keeping an old role."""
    if principal.expires_at is None:
        return await websocket.receive_json()
    remaining = max(principal.expires_at - time.time(), 0)
    try:
        return await asyncio.wait_for(websocket.receive_json(), timeout=remaining)
    except TimeoutError:
        await _safe_close_websocket(websocket, code=4001, reason="Token expired")
        raise WebSocketDisconnect(code=4001, reason="Token expired")


@dataclass
class _WebSocketSubscriber(Subscriber):
    """WebSocket subscriber for conversation events."""

    # The live socket is what token streaming is for.
    receives_streaming_deltas = True

    websocket: WebSocket
    buffering: bool = False
    reader: bool = False
    _buffer: list[Event] = field(default_factory=list)
    _replayed_ids: set[str] = field(default_factory=set)

    async def __call__(self, event: Event):
        if self.buffering and not (
            isinstance(event, StreamingDeltaEvent)
            or (
                isinstance(event, ConversationStateUpdateEvent)
                and event.key == FULL_STATE_KEY
            )
        ):
            self._buffer.append(event)
            return
        if event.id in self._replayed_ids:
            return
        await self._send(event)

    async def _send(self, event: Event) -> None:
        await _send_event(
            hide_llm_headers(event) if self.reader else event, self.websocket
        )

    async def close_connection(self, code: int, reason: str) -> None:
        # The handler is parked in receive_json(); closing ends it too.
        await _close_subscribed_websocket(self.websocket, code, reason)

    async def on_initial_state(self, event: Event, log_length: int | None) -> None:  # noqa: ARG002
        await self._send(event)

    async def send_replayed(self, event: Event) -> None:
        self._replayed_ids.add(event.id)
        await self._send(event)

    async def go_live(self) -> None:
        while self._buffer:
            event = self._buffer.pop(0)
            if event.id not in self._replayed_ids:
                await self._send(event)
        self.buffering = False


async def _send_bash_event(event: BashEventBase, websocket: WebSocket):
    metadata: dict[str, str | int | None] = {
        "kind": event.kind,
        "event_id": str(event.id),
        "command_id": None,
        "order": None,
        "exit_code": None,
    }
    if isinstance(event, BashOutput):
        metadata.update(
            command_id=str(event.command_id),
            order=event.order,
            exit_code=event.exit_code,
        )

    if not _is_websocket_connected(websocket):
        logger.debug("skip_sending_bash_event_socket_disconnected: %s", metadata)
        return
    try:
        dumped = event.model_dump(mode="json")
        await websocket.send_json(dumped)
    except (RuntimeError, WebSocketDisconnect) as e:
        logger.debug(
            "error_sending_bash_event_disconnected: %s (error_type=%s)",
            metadata,
            type(e).__name__,
        )
    except Exception as e:
        logger.error(
            "error_sending_bash_event: %s (error_type=%s)",
            metadata,
            type(e).__name__,
            stack_info=True,
        )


@dataclass
class _BashWebSocketSubscriber(Subscriber[BashEventBase]):
    """WebSocket subscriber for bash events."""

    websocket: WebSocket

    async def __call__(self, event: BashEventBase):
        await _send_bash_event(event, self.websocket)
