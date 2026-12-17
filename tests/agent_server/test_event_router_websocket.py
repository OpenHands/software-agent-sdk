"""Tests for websocket functionality in event_router.py"""

import errno
import logging
from datetime import UTC, datetime
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import WebSocketDisconnect
from starlette.websockets import WebSocketState

from openhands.agent_server.event_service import EventService
from openhands.agent_server.models import BashCommand, BashOutput, EventPage
from openhands.agent_server.sockets import (
    STORAGE_FULL_WS_CLOSE_CODE,
    _send_bash_event,
    _WebSocketSubscriber,
)
from openhands.agent_server.utils import STORAGE_FULL_DETAIL
from openhands.sdk import Message
from openhands.sdk.event import Event
from openhands.sdk.event.llm_convertible import MessageEvent
from openhands.sdk.llm.message import TextContent


@pytest.fixture
def mock_websocket():
    """Create a mock WebSocket for testing."""
    websocket = MagicMock()
    websocket.accept = AsyncMock()
    websocket.receive_json = AsyncMock()
    websocket.send_json = AsyncMock()
    websocket.close = AsyncMock()
    websocket.application_state = MagicMock()
    return websocket


@pytest.fixture
def mock_event_service():
    """Create a mock EventService for testing."""
    service = MagicMock(spec=EventService)
    service.subscribe_to_events = AsyncMock(return_value=uuid4())
    service.unsubscribe_from_events = AsyncMock(return_value=True)
    service.send_message = AsyncMock()
    service.search_events = AsyncMock()
    return service


@pytest.fixture
def sample_conversation_id():
    """Return a sample conversation ID."""
    return uuid4()


@pytest.mark.asyncio
async def test_websocket_subscriber_call_success(mock_websocket):
    """Test successful event sending through WebSocket subscriber."""
    subscriber = _WebSocketSubscriber(websocket=mock_websocket)
    event = MessageEvent(
        id="test_event",
        source="user",
        llm_message=Message(role="user", content=[TextContent(text="test")]),
    )

    await subscriber(event)

    mock_websocket.send_json.assert_called_once()
    call_args = mock_websocket.send_json.call_args[0][0]
    assert call_args["id"] == "test_event"


@pytest.mark.asyncio
@pytest.mark.asyncio
@pytest.mark.asyncio
async def test_websocket_subscriber_call_exception(mock_websocket):
    """Test exception handling in WebSocket subscriber."""
    mock_websocket.send_json.side_effect = Exception("Connection error")
    subscriber = _WebSocketSubscriber(websocket=mock_websocket)
    event = MessageEvent(
        id="test_event",
        source="user",
        llm_message=Message(role="user", content=[TextContent(text="test")]),
    )

    # Should not raise exception, just log it
    await subscriber(event)

    mock_websocket.send_json.assert_called_once()


@pytest.mark.asyncio
async def test_websocket_subscriber_skips_send_when_disconnected(mock_websocket):
    """Regression: pub/sub callbacks must not attempt send() on a closed socket.

    Starlette raises ``RuntimeError: Cannot call "send" once a close message
    has been sent.`` if we send after disconnect. The subscriber should detect
    the DISCONNECTED state and skip silently.
    """
    from starlette.websockets import WebSocketState

    mock_websocket.application_state = WebSocketState.DISCONNECTED
    subscriber = _WebSocketSubscriber(websocket=mock_websocket)
    event = MessageEvent(
        id="test_event",
        source="user",
        llm_message=Message(role="user", content=[TextContent(text="test")]),
    )

    await subscriber(event)

    mock_websocket.send_json.assert_not_called()


@pytest.mark.asyncio
async def test_websocket_subscriber_send_runtime_error_not_logged_as_exception(
    mock_websocket,
):
    """Regression: a RuntimeError from send (race between disconnect and send)
    should be logged at debug level, not as a full traceback via
    ``logger.exception``.
    """
    mock_websocket.send_json.side_effect = RuntimeError(
        'Cannot call "send" once a close message has been sent.'
    )
    subscriber = _WebSocketSubscriber(websocket=mock_websocket)
    event = MessageEvent(
        id="test_event",
        source="user",
        llm_message=Message(role="user", content=[TextContent(text="test")]),
    )

    with patch("openhands.agent_server.sockets.logger") as mock_logger:
        await subscriber(event)

    mock_websocket.send_json.assert_called_once()
    mock_logger.exception.assert_not_called()
    mock_logger.debug.assert_called()


@pytest.mark.asyncio
async def test_send_bash_event_disconnected_log_omits_command(
    mock_websocket,
    caplog: pytest.LogCaptureFixture,
):
    secret = "ghp_" + "g" * 36
    event = BashCommand(command=f"printf '{secret}'")
    mock_websocket.application_state = WebSocketState.DISCONNECTED
    caplog.set_level(logging.DEBUG, logger="openhands.agent_server.sockets")

    await _send_bash_event(event, mock_websocket)

    mock_websocket.send_json.assert_not_awaited()
    assert "skip_sending_bash_event_socket_disconnected" in caplog.text
    assert str(event.id) in caplog.text
    assert secret not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("exception_type", [RuntimeError, ValueError])
async def test_send_bash_event_error_logs_omit_output_and_exception(
    mock_websocket,
    caplog: pytest.LogCaptureFixture,
    exception_type: type[Exception],
):
    output_secret = "ghp_" + "h" * 36
    exception_secret = "sk-oh-" + "i" * 64
    event = BashOutput(
        command_id=uuid4(),
        stdout=output_secret,
        stderr=f"failed with {output_secret}",
    )
    mock_websocket.send_json.side_effect = exception_type(exception_secret)
    caplog.set_level(logging.DEBUG, logger="openhands.agent_server.sockets")

    await _send_bash_event(event, mock_websocket)

    mock_websocket.send_json.assert_awaited_once()
    assert "error_sending_bash_event" in caplog.text
    assert str(event.command_id) in caplog.text
    assert exception_type.__name__ in caplog.text
    assert output_secret not in caplog.text
    assert exception_secret not in caplog.text


@pytest.mark.asyncio
async def test_websocket_disconnect_breaks_loop(
    mock_websocket, mock_event_service, sample_conversation_id
):
    """Test that WebSocketDisconnect exception breaks the loop."""
    mock_websocket.receive_json.side_effect = WebSocketDisconnect()

    config = MagicMock(
        session_api_keys=None, session_api_key_hashes=[], auth_public_keys=[]
    )
    conv_service = MagicMock()
    conv_service.get_event_service = AsyncMock(return_value=mock_event_service)

    from openhands.agent_server.sockets import events_socket

    await events_socket(
        sample_conversation_id,
        mock_websocket,
        session_api_key=None,
        config=config,
        conv_service=conv_service,
    )

    mock_event_service.unsubscribe_from_events.assert_called()


@pytest.mark.asyncio
async def test_websocket_no_double_unsubscription(
    mock_websocket, mock_event_service, sample_conversation_id
):
    """Test that unsubscription only happens once even with disconnect."""
    subscriber_id = uuid4()
    mock_event_service.subscribe_to_events.return_value = subscriber_id
    mock_websocket.receive_json.side_effect = WebSocketDisconnect()

    config = MagicMock(
        session_api_keys=None, session_api_key_hashes=[], auth_public_keys=[]
    )
    conv_service = MagicMock()
    conv_service.get_event_service = AsyncMock(return_value=mock_event_service)

    from openhands.agent_server.sockets import events_socket

    await events_socket(
        sample_conversation_id,
        mock_websocket,
        session_api_key=None,
        config=config,
        conv_service=conv_service,
    )

    assert mock_event_service.unsubscribe_from_events.call_count == 1
    mock_event_service.unsubscribe_from_events.assert_called_with(subscriber_id)


@pytest.mark.asyncio
async def test_websocket_general_exception_continues_loop(
    mock_websocket, mock_event_service, sample_conversation_id
):
    """Test that general exceptions don't break the loop immediately."""
    call_count = 0

    def side_effect():
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise ValueError("Some error")
        elif call_count == 2:
            raise WebSocketDisconnect()

    mock_websocket.receive_json.side_effect = side_effect

    config = MagicMock(
        session_api_keys=None, session_api_key_hashes=[], auth_public_keys=[]
    )
    conv_service = MagicMock()
    conv_service.get_event_service = AsyncMock(return_value=mock_event_service)
    with patch("openhands.agent_server.sockets.logger.exception") as log_exception:
        from openhands.agent_server.sockets import events_socket

        await events_socket(
            sample_conversation_id,
            mock_websocket,
            session_api_key=None,
            config=config,
            conv_service=conv_service,
        )

        log_exception.assert_called_once_with("error_in_subscription")

    assert mock_websocket.receive_json.call_count == 2
    mock_event_service.unsubscribe_from_events.assert_called_once()


@pytest.mark.asyncio
async def test_websocket_successful_message_processing(
    mock_websocket, mock_event_service, sample_conversation_id
):
    """Test successful message processing before disconnect."""
    message_data = {"role": "user", "content": "Hello"}
    call_count = 0

    def side_effect():
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return message_data
        else:
            raise WebSocketDisconnect()

    mock_websocket.receive_json.side_effect = side_effect

    config = MagicMock(
        session_api_keys=None, session_api_key_hashes=[], auth_public_keys=[]
    )
    conv_service = MagicMock()
    conv_service.get_event_service = AsyncMock(return_value=mock_event_service)

    from openhands.agent_server.sockets import events_socket

    await events_socket(
        sample_conversation_id,
        mock_websocket,
        session_api_key=None,
        config=config,
        conv_service=conv_service,
    )

    mock_event_service.send_message.assert_called_once()
    assert mock_websocket.receive_json.call_count == 2


@pytest.mark.asyncio
async def test_attach_on_full_storage_closes_with_storage_full_code(
    mock_websocket, sample_conversation_id
):
    config = MagicMock(
        session_api_keys=None, session_api_key_hashes=[], auth_public_keys=[]
    )
    conv_service = MagicMock()
    conv_service.get_event_service = AsyncMock(
        side_effect=OSError(errno.ENOSPC, "No space left on device")
    )

    from openhands.agent_server.sockets import events_socket

    await events_socket(
        sample_conversation_id,
        mock_websocket,
        session_api_key=None,
        config=config,
        conv_service=conv_service,
    )

    mock_websocket.close.assert_called_once_with(
        code=STORAGE_FULL_WS_CLOSE_CODE, reason=STORAGE_FULL_DETAIL
    )


@pytest.mark.asyncio
async def test_attach_on_other_os_errors_still_raises(
    mock_websocket, sample_conversation_id
):
    config = MagicMock(
        session_api_keys=None, session_api_key_hashes=[], auth_public_keys=[]
    )
    conv_service = MagicMock()
    conv_service.get_event_service = AsyncMock(
        side_effect=OSError(errno.EIO, "Input/output error")
    )

    from openhands.agent_server.sockets import events_socket

    with pytest.raises(OSError):
        await events_socket(
            sample_conversation_id,
            mock_websocket,
            session_api_key=None,
            config=config,
            conv_service=conv_service,
        )

    mock_websocket.close.assert_not_called()


@pytest.mark.asyncio
async def test_disconnect_and_unsubscribe_when_send_error_fails(
    mock_websocket, mock_event_service, sample_conversation_id
):
    """Test that unsubscribe is called and the socket disconnects when sending
    an error event fails."""
    mock_websocket.receive_json.side_effect = RuntimeError("Connection broken")
    mock_websocket.send_json.side_effect = RuntimeError("Connection broken")

    config = MagicMock(
        session_api_keys=None, session_api_key_hashes=[], auth_public_keys=[]
    )
    conv_service = MagicMock()
    conv_service.get_event_service = AsyncMock(return_value=mock_event_service)
    with patch("openhands.agent_server.sockets.logger.debug") as log_debug:
        from openhands.agent_server.sockets import events_socket

        # RuntimeError is caught gracefully (like WebSocketDisconnect)
        # and the function returns normally
        await events_socket(
            sample_conversation_id,
            mock_websocket,
            session_api_key=None,
            config=config,
            conv_service=conv_service,
        )

    log_debug.assert_called_once()
    mock_event_service.unsubscribe_from_events.assert_called_once()


@pytest.mark.asyncio
async def test_resend_mode_none_no_resend(
    mock_websocket, mock_event_service, sample_conversation_id
):
    """Test that resend_mode=None doesn't trigger event resend."""
    mock_websocket.receive_json.side_effect = WebSocketDisconnect()

    config = MagicMock(
        session_api_keys=None, session_api_key_hashes=[], auth_public_keys=[]
    )
    conv_service = MagicMock()
    conv_service.get_event_service = AsyncMock(return_value=mock_event_service)

    from openhands.agent_server.sockets import events_socket

    await events_socket(
        sample_conversation_id,
        mock_websocket,
        session_api_key=None,
        resend_mode=None,
        config=config,
        conv_service=conv_service,
    )

    mock_event_service.search_events.assert_not_called()


@pytest.mark.asyncio
async def test_resend_mode_all_resends_events(
    mock_websocket, mock_event_service, sample_conversation_id
):
    """Test that resend_mode='all' resends all existing events."""
    mock_events = [
        MessageEvent(
            id="event1",
            source="user",
            llm_message=Message(role="user", content=[TextContent(text="Hello")]),
        ),
        MessageEvent(
            id="event2",
            source="agent",
            llm_message=Message(role="assistant", content=[TextContent(text="Hi")]),
        ),
    ]
    mock_event_page = EventPage(items=cast(list[Event], mock_events), next_page_id=None)
    mock_event_service.search_events = AsyncMock(return_value=mock_event_page)
    mock_websocket.receive_json.side_effect = WebSocketDisconnect()

    config = MagicMock(
        session_api_keys=None, session_api_key_hashes=[], auth_public_keys=[]
    )
    conv_service = MagicMock()
    conv_service.get_event_service = AsyncMock(return_value=mock_event_service)

    from openhands.agent_server.sockets import events_socket

    await events_socket(
        sample_conversation_id,
        mock_websocket,
        session_api_key=None,
        resend_mode="all",
        config=config,
        conv_service=conv_service,
    )

    mock_event_service.search_events.assert_called_once_with(page_id=None)
    assert mock_websocket.send_json.call_count == 2
    sent_events = [call[0][0] for call in mock_websocket.send_json.call_args_list]
    assert sent_events[0]["id"] == "event1"
    assert sent_events[1]["id"] == "event2"


@pytest.mark.asyncio
async def test_resend_mode_since_with_timestamp(
    mock_websocket, mock_event_service, sample_conversation_id
):
    """Test that resend_mode='since' with after_timestamp filters events."""
    mock_events = [
        MessageEvent(
            id="event1",
            source="user",
            llm_message=Message(role="user", content=[TextContent(text="Hello")]),
        ),
    ]
    mock_event_page = EventPage(items=cast(list[Event], mock_events), next_page_id=None)
    mock_event_service.search_events = AsyncMock(return_value=mock_event_page)
    mock_websocket.receive_json.side_effect = WebSocketDisconnect()

    # Use a naive timestamp
    test_timestamp = datetime(2024, 1, 15, 10, 30, 0)

    config = MagicMock(
        session_api_keys=None, session_api_key_hashes=[], auth_public_keys=[]
    )
    conv_service = MagicMock()
    conv_service.get_event_service = AsyncMock(return_value=mock_event_service)

    from openhands.agent_server.sockets import events_socket

    await events_socket(
        sample_conversation_id,
        mock_websocket,
        session_api_key=None,
        resend_mode="since",
        after_timestamp=test_timestamp,
        config=config,
        conv_service=conv_service,
    )

    # A naive timestamp is server local time, passed on as UTC.
    mock_event_service.search_events.assert_called_once_with(
        page_id=None, timestamp__gte=test_timestamp.astimezone(UTC)
    )


@pytest.mark.asyncio
async def test_resend_mode_since_without_timestamp_logs_warning(
    mock_websocket, mock_event_service, sample_conversation_id
):
    """Test that resend_mode='since' without after_timestamp logs warning."""
    mock_websocket.receive_json.side_effect = WebSocketDisconnect()

    config = MagicMock(
        session_api_keys=None, session_api_key_hashes=[], auth_public_keys=[]
    )
    conv_service = MagicMock()
    conv_service.get_event_service = AsyncMock(return_value=mock_event_service)
    with patch("openhands.agent_server.sockets.logger") as mock_logger:
        from openhands.agent_server.sockets import events_socket

        await events_socket(
            sample_conversation_id,
            mock_websocket,
            session_api_key=None,
            resend_mode="since",
            after_timestamp=None,
            config=config,
            conv_service=conv_service,
        )

    # Should log a warning and not call search_events
    mock_logger.warning.assert_called()
    warning_call = str(mock_logger.warning.call_args)
    assert "resend_mode='since' requires after_timestamp" in warning_call
    mock_event_service.search_events.assert_not_called()


@pytest.mark.asyncio
async def test_resend_mode_since_timezone_aware_is_normalized(
    mock_websocket, mock_event_service, sample_conversation_id
):
    """Test that timezone-aware timestamps are normalized to UTC."""
    mock_events = [
        MessageEvent(
            id="event1",
            source="user",
            llm_message=Message(role="user", content=[TextContent(text="Hello")]),
        ),
    ]
    mock_event_page = EventPage(items=cast(list[Event], mock_events), next_page_id=None)
    mock_event_service.search_events = AsyncMock(return_value=mock_event_page)
    mock_websocket.receive_json.side_effect = WebSocketDisconnect()

    # Use a timezone-aware timestamp (UTC)
    test_timestamp = datetime(2024, 1, 15, 10, 30, 0, tzinfo=UTC)

    config = MagicMock(
        session_api_keys=None, session_api_key_hashes=[], auth_public_keys=[]
    )
    conv_service = MagicMock()
    conv_service.get_event_service = AsyncMock(return_value=mock_event_service)

    from openhands.agent_server.sockets import events_socket

    await events_socket(
        sample_conversation_id,
        mock_websocket,
        session_api_key=None,
        resend_mode="since",
        after_timestamp=test_timestamp,
        config=config,
        conv_service=conv_service,
    )

    # search_events should be called with the normalized timestamp
    mock_event_service.search_events.assert_called_once()
    call_args = mock_event_service.search_events.call_args
    passed_timestamp = call_args.kwargs["timestamp__gte"]
    assert passed_timestamp is not None
    assert passed_timestamp.tzinfo is UTC
    assert passed_timestamp == test_timestamp


# Backward compatibility tests for deprecated resend_all parameter


@pytest.mark.asyncio
async def test_deprecated_resend_all_true_still_works(
    mock_websocket, mock_event_service, sample_conversation_id
):
    """Test backward compatibility: resend_all=True still resends all events."""
    mock_events = [
        MessageEvent(
            id="event1",
            source="user",
            llm_message=Message(role="user", content=[TextContent(text="Hello")]),
        ),
    ]
    mock_event_page = EventPage(items=cast(list[Event], mock_events), next_page_id=None)
    mock_event_service.search_events = AsyncMock(return_value=mock_event_page)
    mock_websocket.receive_json.side_effect = WebSocketDisconnect()

    config = MagicMock(
        session_api_keys=None, session_api_key_hashes=[], auth_public_keys=[]
    )
    conv_service = MagicMock()
    conv_service.get_event_service = AsyncMock(return_value=mock_event_service)
    with patch("openhands.agent_server.sockets.logger") as mock_logger:
        from openhands.agent_server.sockets import events_socket

        await events_socket(
            sample_conversation_id,
            mock_websocket,
            session_api_key=None,
            resend_all=True,
            config=config,
            conv_service=conv_service,
        )

    # Should log deprecation warning
    mock_logger.warning.assert_called()
    warning_call = str(mock_logger.warning.call_args)
    assert "resend_all is deprecated" in warning_call

    # But still function correctly
    mock_event_service.search_events.assert_called_once_with(page_id=None)
    assert mock_websocket.send_json.call_count == 1


@pytest.mark.asyncio
async def test_deprecated_resend_all_false_no_resend(
    mock_websocket, mock_event_service, sample_conversation_id
):
    """Test backward compatibility: resend_all=False doesn't trigger event resend."""
    mock_websocket.receive_json.side_effect = WebSocketDisconnect()

    config = MagicMock(
        session_api_keys=None, session_api_key_hashes=[], auth_public_keys=[]
    )
    conv_service = MagicMock()
    conv_service.get_event_service = AsyncMock(return_value=mock_event_service)

    from openhands.agent_server.sockets import events_socket

    await events_socket(
        sample_conversation_id,
        mock_websocket,
        session_api_key=None,
        resend_all=False,
        config=config,
        conv_service=conv_service,
    )

    mock_event_service.search_events.assert_not_called()


@pytest.mark.asyncio
async def test_resend_mode_takes_precedence_over_resend_all(
    mock_websocket, mock_event_service, sample_conversation_id
):
    """Test that resend_mode takes precedence over deprecated resend_all."""
    mock_websocket.receive_json.side_effect = WebSocketDisconnect()

    config = MagicMock(
        session_api_keys=None, session_api_key_hashes=[], auth_public_keys=[]
    )
    conv_service = MagicMock()
    conv_service.get_event_service = AsyncMock(return_value=mock_event_service)
    with patch("openhands.agent_server.sockets.logger") as mock_logger:
        from openhands.agent_server.sockets import events_socket

        # If resend_mode is explicitly None and resend_all=True, it should
        # fallback to resend_all behavior for backward compat. But if
        # resend_mode is set, it takes precedence over resend_all.
        # Let's test with resend_mode="all" and resend_all=False
        mock_events = [
            MessageEvent(
                id="event1",
                source="user",
                llm_message=Message(role="user", content=[TextContent(text="Hello")]),
            ),
        ]
        mock_event_page = EventPage(
            items=cast(list[Event], mock_events), next_page_id=None
        )
        mock_event_service.search_events = AsyncMock(return_value=mock_event_page)

        await events_socket(
            sample_conversation_id,
            mock_websocket,
            session_api_key=None,
            resend_mode="all",
            resend_all=False,  # This should be ignored since resend_mode is set
            config=config,
            conv_service=conv_service,
        )

    # resend_mode="all" should trigger resend, not the resend_all=False
    mock_event_service.search_events.assert_called_once()
    # No deprecation warning since we're using the new API
    warning_calls = [str(c) for c in mock_logger.warning.call_args_list]
    assert not any("resend_all is deprecated" in w for w in warning_calls)


@pytest.mark.asyncio
async def test_websocket_subscriber_close_connection_closes_socket(mock_websocket):
    """Delete and shutdown close the socket with their code, not leave it silent."""
    subscriber = _WebSocketSubscriber(websocket=mock_websocket)

    await subscriber.close_connection(4004, "Conversation deleted")

    mock_websocket.close.assert_awaited_once_with(
        code=4004, reason="Conversation deleted"
    )


@pytest.mark.asyncio
async def test_websocket_subscriber_close_leaves_socket_open(mock_websocket):
    """PubSub.close() alone (sandbox pause) does not close the socket."""
    subscriber = _WebSocketSubscriber(websocket=mock_websocket)

    await subscriber.close()

    mock_websocket.close.assert_not_awaited()


@pytest.mark.asyncio
async def test_websocket_subscriber_close_is_bounded_for_stalled_peer(
    mock_websocket, monkeypatch
):
    """A peer that stopped reading cannot hold up the delete or the shutdown."""
    import asyncio

    monkeypatch.setattr(
        "openhands.agent_server.sockets.SUBSCRIBER_CLOSE_TIMEOUT_SECONDS", 0.05
    )

    async def hang(**_):
        await asyncio.Event().wait()

    # An async side_effect is awaited; a lambda returning a coroutine is not.
    mock_websocket.close.side_effect = hang
    subscriber = _WebSocketSubscriber(websocket=mock_websocket)

    await asyncio.wait_for(
        subscriber.close_connection(4004, "Conversation deleted"), timeout=2
    )

    mock_websocket.close.assert_awaited_once()
