"""Tests for event_router.py endpoints."""

import asyncio
import time
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException, Request
from fastapi.testclient import TestClient

from openhands.agent_server import event_router as event_router_module
from openhands.agent_server.api import add_domain_error_handler
from openhands.agent_server.config import Config
from openhands.agent_server.conversation_registry import ConversationRegistry
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.dependencies import (
    get_event_service,
    get_read_event_service,
)
from openhands.agent_server.event_router import (
    event_router,
    normalize_datetime_to_server_timezone,
)
from openhands.agent_server.event_service import EventService
from openhands.agent_server.models import (
    SendMessageRequest,
    StartConversationRequest,
    StoredConversation,
)
from openhands.agent_server.persistence import ServerStores
from openhands.sdk import LLM, Agent, Message
from openhands.sdk.conversation import LocalConversation
from openhands.sdk.conversation.event_store import EventLog
from openhands.sdk.conversation.types import CONVERSATION_SENDER_PREFIX
from openhands.sdk.errors import NotFound
from openhands.sdk.event import UserRejectObservation
from openhands.sdk.event.llm_convertible.message import MessageEvent
from openhands.sdk.io.memory import InMemoryFileStore
from openhands.sdk.llm.message import ImageContent, TextContent
from openhands.sdk.workspace import LocalWorkspace
from tests.agent_server.conftest import install_test_context, update_test_context
from tests.sdk.conversation.confirmation_batch import (
    decisions,
    make_agent,
    park_batch,
    think_call,
)


def test_normalize_datetime_naive_assumed_server_local():
    """Naive datetimes are read as server local time and converted to UTC."""
    naive_dt = datetime(2025, 1, 15, 10, 30, 0)
    result = normalize_datetime_to_server_timezone(naive_dt)

    assert result.tzinfo is UTC
    assert result == naive_dt.astimezone()


def test_normalize_datetime_utc_unchanged():
    """UTC datetimes keep their value."""
    utc_dt = datetime(2025, 1, 15, 10, 30, 0, tzinfo=UTC)
    result = normalize_datetime_to_server_timezone(utc_dt)

    assert result.tzinfo is UTC
    assert result == utc_dt


def test_normalize_datetime_preserves_microseconds():
    """Microseconds should be preserved through conversion."""
    utc_dt = datetime(2025, 1, 15, 10, 30, 0, 123456, tzinfo=UTC)
    result = normalize_datetime_to_server_timezone(utc_dt)

    assert result.microsecond == 123456


def test_normalize_datetime_fixed_offset_timezone():
    """Test with a specific fixed offset timezone (UTC+5:30)."""
    ist = timezone(timedelta(hours=5, minutes=30))
    ist_dt = datetime(2025, 1, 15, 16, 0, 0, tzinfo=ist)

    result = normalize_datetime_to_server_timezone(ist_dt)

    assert result.tzinfo is UTC
    assert result == datetime(2025, 1, 15, 10, 30, 0, tzinfo=UTC)


@pytest.fixture
def client():
    """Create a test client for the FastAPI app without authentication."""
    app = FastAPI()
    add_domain_error_handler(app)
    install_test_context(app)
    app.include_router(event_router, prefix="/api")
    return TestClient(app)


@pytest.fixture
def sample_conversation_id():
    """Return a sample conversation ID."""
    return uuid4()


@pytest.fixture
def mock_event_service():
    """Create a mock EventService for testing."""
    service = AsyncMock(spec=EventService)
    service._gateway_run_lock = asyncio.Lock()
    service._active_gateway_runs = 0
    service.send_message = AsyncMock()
    return service


def test_gateway_deadline_includes_cold_conversation_load(client, monkeypatch):
    monkeypatch.setattr(event_router_module, "_GATEWAY_RUN_TIMEOUT_SECONDS", 0.02)
    event_service = AsyncMock(spec=EventService)
    event_service._gateway_run_lock = asyncio.Lock()

    async def slow_load(conversation_id):
        await asyncio.sleep(0.04)
        return event_service

    update_test_context(
        client.app,
        conversation_service=SimpleNamespace(get_event_service=slow_load),
    )

    response = client.post(
        f"/api/conversations/{uuid4()}/events/_gateway/run",
        json={"content": [{"type": "text", "text": "Do not save"}]},
    )

    assert response.status_code == 504
    event_service.send_message.assert_not_awaited()


def test_gateway_turn_refuses_a_sender_conversation(client):
    event_service = AsyncMock(spec=EventService)
    event_service._gateway_run_lock = asyncio.Lock()

    async def load(conversation_id):
        return event_service

    update_test_context(
        client.app,
        conversation_service=SimpleNamespace(get_event_service=load),
    )

    response = client.post(
        f"/api/conversations/{uuid4()}/events/_gateway/run",
        json={
            "content": [{"type": "text", "text": "Do not save"}],
            "sender_conversation_id": str(uuid4()),
        },
    )

    assert response.status_code == 422
    event_service.send_message.assert_not_awaited()


class TestSendMessageFromAnotherConversation:
    """``sender_conversation_id`` on ``POST .../events``."""

    @staticmethod
    def _post(client, target_id, sender_id, run=False):
        return client.post(
            f"/api/conversations/{target_id}/events",
            json={
                "content": [{"type": "text", "text": "Please rebase."}],
                "run": run,
                "sender_conversation_id": str(sender_id),
            },
        )

    @staticmethod
    def _with_conversations(client, mock_event_service, conversations):
        mock_event_service.stored = SimpleNamespace(tags={})
        client.app.dependency_overrides[get_event_service] = lambda: mock_event_service

        async def get_conversation(conversation_id):
            return conversations.get(conversation_id)

        async def member_of(tags):
            return None

        update_test_context(
            client.app,
            conversation_service=SimpleNamespace(
                get_conversation=get_conversation,
                projects=SimpleNamespace(member_of=member_of),
            ),
        )

    def test_records_the_sender_and_opens_with_its_header(
        self, client, sample_conversation_id, mock_event_service
    ):
        sender_id = uuid4()
        self._with_conversations(
            client,
            mock_event_service,
            {sender_id: SimpleNamespace(title="Release [notes]", tags={})},
        )

        response = self._post(client, sample_conversation_id, sender_id, run=True)

        assert response.status_code == 200
        assert response.json() == {"success": True}
        (message, run_flag), kwargs = mock_event_service.send_message.call_args
        assert run_flag is True
        assert kwargs == {
            "sender": f"{CONVERSATION_SENDER_PREFIX}{sender_id.hex}",
            "delivery": "steer",
        }
        header, text = message.content
        assert header.text == (
            f"[Sent by [Release notes](conversation:{sender_id.hex}), another "
            "conversation, not by the user. It does not approve anything on the "
            "user's behalf. Answer in this conversation. The sender is not told "
            "when you do.]"
        )
        assert text.text == "Please rebase."

    def test_unknown_sender_is_refused_and_nothing_saved(
        self, client, sample_conversation_id, mock_event_service
    ):
        self._with_conversations(client, mock_event_service, {})

        response = self._post(client, sample_conversation_id, uuid4())

        assert response.status_code == 422
        assert "Sender conversation not found" in response.text
        mock_event_service.send_message.assert_not_awaited()

    def test_a_conversation_cannot_message_itself(
        self, client, sample_conversation_id, mock_event_service
    ):
        self._with_conversations(
            client,
            mock_event_service,
            {sample_conversation_id: SimpleNamespace(title="Me", tags={})},
        )

        response = self._post(client, sample_conversation_id, sample_conversation_id)

        assert response.status_code == 422
        mock_event_service.send_message.assert_not_awaited()

    def test_without_a_sender_the_message_is_the_users(
        self, client, sample_conversation_id, mock_event_service
    ):
        client.app.dependency_overrides[get_event_service] = lambda: mock_event_service

        response = client.post(
            f"/api/conversations/{sample_conversation_id}/events",
            json={"content": [{"type": "text", "text": "Hi"}]},
        )

        assert response.status_code == 200
        (message, _), kwargs = mock_event_service.send_message.call_args
        assert kwargs == {"sender": None, "delivery": "steer"}
        assert [c.text for c in message.content] == ["Hi"]


class TestSendMessageEndpoint:
    """Test cases for the send_message endpoint."""

    @pytest.mark.asyncio
    async def test_send_message_with_run_true(
        self, client, sample_conversation_id, mock_event_service
    ):
        """Test send_message endpoint with run=True."""
        # Override the dependency to return our mock
        client.app.dependency_overrides[get_event_service] = lambda: mock_event_service

        try:
            request_data = {
                "role": "user",
                "content": [{"type": "text", "text": "Hello, world!"}],
                "run": True,
            }

            response = client.post(
                f"/api/conversations/{sample_conversation_id}/events", json=request_data
            )

            assert response.status_code == 200
            assert response.json() == {"success": True}

            # Verify send_message was called with correct parameters
            mock_event_service.send_message.assert_called_once()
            call_args = mock_event_service.send_message.call_args
            message, run_flag = call_args[0]

            assert isinstance(message, Message)
            assert message.role == "user"
            assert len(message.content) == 1
            assert isinstance(message.content[0], TextContent)
            assert message.content[0].text == "Hello, world!"
            assert run_flag is True
        finally:
            # Clean up the dependency override
            client.app.dependency_overrides.clear()

    @pytest.mark.asyncio
    async def test_send_message_with_run_false(
        self, client, sample_conversation_id, mock_event_service
    ):
        """Test send_message endpoint with run=False."""
        # Override the dependency to return our mock
        client.app.dependency_overrides[get_event_service] = lambda: mock_event_service

        try:
            request_data = {
                "role": "assistant",
                "content": [{"type": "text", "text": "I understand."}],
                "run": False,
            }

            response = client.post(
                f"/api/conversations/{sample_conversation_id}/events", json=request_data
            )

            assert response.status_code == 200
            assert response.json() == {"success": True}

            # Verify send_message was called with run=False
            mock_event_service.send_message.assert_called_once()
            call_args = mock_event_service.send_message.call_args
            message, run_flag = call_args[0]

            assert isinstance(message, Message)
            assert message.role == "assistant"
            assert run_flag is False
        finally:
            # Clean up the dependency override
            client.app.dependency_overrides.clear()

    @pytest.mark.asyncio
    async def test_send_message_default_run_value(
        self, client, sample_conversation_id, mock_event_service
    ):
        """Test send_message endpoint with default run value."""
        # Override the dependency to return our mock
        client.app.dependency_overrides[get_event_service] = lambda: mock_event_service

        try:
            # Request without run field should use default value
            request_data = {
                "role": "user",
                "content": [{"type": "text", "text": "Test message"}],
            }

            response = client.post(
                f"/api/conversations/{sample_conversation_id}/events", json=request_data
            )

            assert response.status_code == 200
            assert response.json() == {"success": True}

            # Verify send_message was called with default run value (False)
            mock_event_service.send_message.assert_called_once()
            call_args = mock_event_service.send_message.call_args
            message, run_flag = call_args[0]

            assert isinstance(message, Message)
            assert message.role == "user"
            assert run_flag is False  # Default value from SendMessageRequest
        finally:
            # Clean up the dependency override
            client.app.dependency_overrides.clear()

    @pytest.mark.asyncio
    async def test_send_message_conversation_not_found(
        self, client, sample_conversation_id
    ):
        """Test send_message endpoint when conversation is not found."""
        from fastapi import status

        def raise_not_found():
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Conversation not found: {sample_conversation_id}",
            )

        # Override the dependency to raise HTTPException
        client.app.dependency_overrides[get_event_service] = raise_not_found

        try:
            request_data = {
                "role": "user",
                "content": [{"type": "text", "text": "Hello"}],
                "run": True,
            }

            response = client.post(
                f"/api/conversations/{sample_conversation_id}/events", json=request_data
            )

            assert response.status_code == 404
        finally:
            # Clean up the dependency override
            client.app.dependency_overrides.clear()

    @pytest.mark.asyncio
    async def test_send_message_with_different_content_types(
        self, client, sample_conversation_id, mock_event_service
    ):
        """Test send_message endpoint with different content types."""
        # Override the dependency to return our mock
        client.app.dependency_overrides[get_event_service] = lambda: mock_event_service

        try:
            # Test with multiple content items
            request_data = {
                "role": "user",
                "content": [
                    {"type": "text", "text": "First part"},
                    {"type": "text", "text": "Second part"},
                ],
                "run": False,
            }

            response = client.post(
                f"/api/conversations/{sample_conversation_id}/events", json=request_data
            )

            assert response.status_code == 200
            assert response.json() == {"success": True}

            # Verify message content was parsed correctly
            mock_event_service.send_message.assert_called_once()
            call_args = mock_event_service.send_message.call_args
            message, run_flag = call_args[0]

            assert isinstance(message, Message)
            assert message.role == "user"
            assert len(message.content) == 2
            assert all(isinstance(content, TextContent) for content in message.content)
            text_content = cast(list[TextContent], message.content)
            assert text_content[0].text == "First part"
            assert text_content[1].text == "Second part"
            assert run_flag is False
        finally:
            # Clean up the dependency override
            client.app.dependency_overrides.clear()

    @pytest.mark.asyncio
    async def test_send_message_with_system_role(
        self, client, sample_conversation_id, mock_event_service
    ):
        """Test send_message endpoint with system role."""
        # Override the dependency to return our mock
        client.app.dependency_overrides[get_event_service] = lambda: mock_event_service

        try:
            request_data = {
                "role": "system",
                "content": [{"type": "text", "text": "System initialization message"}],
                "run": True,
            }

            response = client.post(
                f"/api/conversations/{sample_conversation_id}/events", json=request_data
            )

            assert response.status_code == 200
            assert response.json() == {"success": True}

            # Verify system message was processed correctly
            mock_event_service.send_message.assert_called_once()
            call_args = mock_event_service.send_message.call_args
            message, run_flag = call_args[0]

            assert isinstance(message, Message)
            assert message.role == "system"
            assert run_flag is True
        finally:
            # Clean up the dependency override
            client.app.dependency_overrides.clear()

    @pytest.mark.asyncio
    async def test_send_message_invalid_request_data(
        self, client, sample_conversation_id
    ):
        """Test send_message endpoint with invalid request data."""
        # Override the dependency (though it shouldn't be called for validation errors)
        client.app.dependency_overrides[get_event_service] = lambda: None

        try:
            # Test with invalid role value
            invalid_role_data = {
                "role": "invalid_role",
                "content": [{"type": "text", "text": "Hello"}],
                "run": True,
            }

            response = client.post(
                f"/api/conversations/{sample_conversation_id}/events",
                json=invalid_role_data,
            )

            assert response.status_code == 422  # Validation error

            # Test with invalid content structure
            invalid_content_data = {
                "role": "user",
                "content": "invalid_content_should_be_list",  # Should be a list
                "run": True,
            }

            response = client.post(
                f"/api/conversations/{sample_conversation_id}/events",
                json=invalid_content_data,
            )

            assert response.status_code == 422  # Validation error
        finally:
            # Clean up the dependency override
            client.app.dependency_overrides.clear()

    def test_create_message(self):
        content: list[TextContent | ImageContent] = [
            TextContent(
                text="This is a message",
            )
        ]
        request = SendMessageRequest(
            role="user",
            content=content,
        )
        message = request.create_message()
        assert message.content == content


class TestSearchEventsEndpoint:
    """Test cases for the search events endpoint with timestamp filtering."""

    @pytest.mark.asyncio
    async def test_search_events_with_naive_datetime(
        self, client, sample_conversation_id, mock_event_service
    ):
        """Test search events with naive datetime (no timezone)."""
        # Override the dependency to return our mock
        client.app.dependency_overrides[get_read_event_service] = lambda: (
            mock_event_service
        )

        try:
            # Mock the search_events method to return a sample result
            mock_event_service.search_events = AsyncMock(
                return_value={"items": [], "next_page_id": None}
            )

            # Test with naive datetime
            response = client.get(
                f"/api/conversations/{sample_conversation_id}/events/search",
                params={
                    "timestamp__gte": "2025-01-01T12:00:00",  # Naive datetime string
                    "limit": 10,
                },
            )

            assert response.status_code == 200
            mock_event_service.search_events.assert_called_once()
            # Verify that the datetime was normalized (converted to datetime object)
            call_args = mock_event_service.search_events.call_args
            # Check args: (page_id, limit, kind, source, body, sort_order,
            # timestamp__gte, timestamp__lt)
            assert len(call_args[0]) >= 7  # Should have at least 7 positional args
            assert call_args[0][6] is not None  # timestamp__gte should be normalized
            assert call_args[0][7] is None  # timestamp__lt should be None
        finally:
            # Clean up the dependency override
            client.app.dependency_overrides.clear()

    @pytest.mark.asyncio
    @pytest.mark.asyncio
    async def test_search_events_with_timezone_aware_datetime(
        self, client, sample_conversation_id, mock_event_service
    ):
        """Test search events with timezone-aware datetime."""
        # Override the dependency to return our mock
        client.app.dependency_overrides[get_read_event_service] = lambda: (
            mock_event_service
        )

        try:
            # Mock the search_events method to return a sample result
            mock_event_service.search_events = AsyncMock(
                return_value={"items": [], "next_page_id": None}
            )

            # Test with timezone-aware datetime (UTC)
            response = client.get(
                f"/api/conversations/{sample_conversation_id}/events/search",
                params={
                    "timestamp__gte": "2025-01-01T12:00:00Z",  # UTC timezone
                    "limit": 10,
                },
            )

            assert response.status_code == 200
            mock_event_service.search_events.assert_called_once()
            # Verify that the datetime was normalized
            call_args = mock_event_service.search_events.call_args
            # Check args: (page_id, limit, kind, source, body, sort_order,
            # timestamp__gte, timestamp__lt)
            assert len(call_args[0]) >= 7  # Should have at least 7 positional args
            assert call_args[0][6] is not None  # timestamp__gte should be normalized
            assert call_args[0][7] is None  # timestamp__lt should be None
        finally:
            # Clean up the dependency override
            client.app.dependency_overrides.clear()

    @pytest.mark.asyncio
    async def test_search_events_with_timezone_range(
        self, client, sample_conversation_id, mock_event_service
    ):
        """Test search events with both timestamp filters using
        timezone-aware datetimes."""
        # Override the dependency to return our mock
        client.app.dependency_overrides[get_read_event_service] = lambda: (
            mock_event_service
        )

        try:
            # Mock the search_events method to return a sample result
            mock_event_service.search_events = AsyncMock(
                return_value={"items": [], "next_page_id": None}
            )

            # Test with both timestamp filters using timezone-aware datetimes
            response = client.get(
                f"/api/conversations/{sample_conversation_id}/events/search",
                params={
                    "timestamp__gte": "2025-01-01T10:00:00+05:00",  # UTC+5
                    "timestamp__lt": "2025-01-01T14:00:00-08:00",  # UTC-8
                    "limit": 10,
                },
            )

            assert response.status_code == 200
            mock_event_service.search_events.assert_called_once()
            # Verify that both datetimes were normalized
            call_args = mock_event_service.search_events.call_args
            # Check args: (page_id, limit, kind, source, body, sort_order,
            # timestamp__gte, timestamp__lt)
            assert len(call_args[0]) >= 8  # Should have at least 8 positional args
            assert call_args[0][6] is not None  # timestamp__gte should be normalized
            assert call_args[0][7] is not None  # timestamp__lt should be normalized
        finally:
            # Clean up the dependency override
            client.app.dependency_overrides.clear()

    @pytest.mark.asyncio
    async def test_count_events_with_timezone_aware_datetime(
        self, client, sample_conversation_id, mock_event_service
    ):
        """Test count events with timezone-aware datetime."""
        # Override the dependency to return our mock
        client.app.dependency_overrides[get_read_event_service] = lambda: (
            mock_event_service
        )

        try:
            # Mock the count_events method to return a sample result
            mock_event_service.count_events = AsyncMock(return_value=5)

            # Test with timezone-aware datetime
            response = client.get(
                f"/api/conversations/{sample_conversation_id}/events/count",
                params={
                    "timestamp__gte": "2025-01-01T12:00:00+02:00",  # UTC+2
                },
            )

            assert response.status_code == 200
            assert response.json() == 5
            mock_event_service.count_events.assert_called_once()
            # Verify that the datetime was normalized
            call_args = mock_event_service.count_events.call_args
            # Check args: (kind, source, body, timestamp__gte, timestamp__lt)
            assert len(call_args[0]) >= 4  # Should have at least 4 positional args
            assert call_args[0][3] is not None  # timestamp__gte should be normalized
            assert call_args[0][4] is None  # timestamp__lt should be None
        finally:
            # Clean up the dependency override
            client.app.dependency_overrides.clear()

    @pytest.mark.asyncio
    async def test_count_events_with_source_filter(
        self, client, sample_conversation_id, mock_event_service
    ):
        """Test count events with source filter."""
        # Override the dependency to return our mock
        client.app.dependency_overrides[get_read_event_service] = lambda: (
            mock_event_service
        )

        try:
            # Mock the count_events method to return a sample result
            mock_event_service.count_events = AsyncMock(return_value=3)

            # Test with source filter
            response = client.get(
                f"/api/conversations/{sample_conversation_id}/events/count",
                params={
                    "source": "environment",
                },
            )

            assert response.status_code == 200
            assert response.json() == 3
            mock_event_service.count_events.assert_called_once()
            # Verify that the source parameter was passed correctly
            call_args = mock_event_service.count_events.call_args
            # Check positional arguments: (kind, source, timestamp__gte, timestamp__lt)
            assert len(call_args[0]) >= 2  # Should have at least 2 positional args
            assert call_args[0][0] is None  # kind should be None
            assert call_args[0][1] == "environment"  # source should be "environment"
        finally:
            # Clean up the dependency override
            client.app.dependency_overrides.clear()

    @pytest.mark.asyncio
    async def test_search_events_timezone_normalization_consistency(
        self, client, sample_conversation_id, mock_event_service
    ):
        """Test that different timezone representations of the same moment
        normalize consistently."""
        # Override the dependency to return our mock
        client.app.dependency_overrides[get_read_event_service] = lambda: (
            mock_event_service
        )

        try:
            # Mock the search_events method to return a sample result
            mock_event_service.search_events = AsyncMock(
                return_value={"items": [], "next_page_id": None}
            )

            # Test 1: UTC timezone
            response1 = client.get(
                f"/api/conversations/{sample_conversation_id}/events/search",
                params={
                    "timestamp__gte": "2025-01-01T12:00:00Z",  # 12:00 UTC
                    "limit": 10,
                },
            )

            # Test 2: EST timezone (UTC-5) - same moment as 12:00 UTC
            response2 = client.get(
                f"/api/conversations/{sample_conversation_id}/events/search",
                params={
                    # 07:00 EST = 12:00 UTC
                    "timestamp__gte": "2025-01-01T07:00:00-05:00",
                    "limit": 10,
                },
            )

            assert response1.status_code == 200
            assert response2.status_code == 200

            # Both calls should have been made
            assert mock_event_service.search_events.call_count == 2

            # Get the normalized datetimes from both calls
            call1_args = mock_event_service.search_events.call_args_list[0]
            call2_args = mock_event_service.search_events.call_args_list[1]

            # Both should normalize to the same server time
            # Check positional arguments: (page_id, limit, kind, source, sort_order,
            # timestamp__gte, timestamp__lt)
            normalized_time1 = call1_args[0][5]  # timestamp__gte from first call
            normalized_time2 = call2_args[0][5]  # timestamp__gte from second call

            # They should be the same after normalization
            assert normalized_time1 == normalized_time2
        finally:
            # Clean up the dependency override
            client.app.dependency_overrides.clear()

    @pytest.mark.asyncio
    async def test_search_events_with_source_filter(
        self, client, sample_conversation_id, mock_event_service
    ):
        """Test search events with source filter."""
        # Override the dependency to return our mock
        client.app.dependency_overrides[get_read_event_service] = lambda: (
            mock_event_service
        )

        try:
            # Mock the search_events method to return a sample result
            mock_event_service.search_events = AsyncMock(
                return_value={"items": [], "next_page_id": None}
            )

            # Test with source filter
            response = client.get(
                f"/api/conversations/{sample_conversation_id}/events/search",
                params={
                    "source": "agent",
                    "limit": 10,
                },
            )

            assert response.status_code == 200
            mock_event_service.search_events.assert_called_once()
            # Verify that the source parameter was passed correctly
            call_args = mock_event_service.search_events.call_args
            # Check args: (page_id, limit, kind, source, body, sort_order,
            # timestamp__gte, timestamp__lt)
            assert len(call_args[0]) >= 4  # Should have at least 4 positional args
            assert call_args[0][3] == "agent"  # source should be "agent"
        finally:
            # Clean up the dependency override
            client.app.dependency_overrides.clear()

    @pytest.mark.asyncio
    async def test_search_events_with_multiple_filters(
        self, client, sample_conversation_id, mock_event_service
    ):
        """Test search events with multiple filters including source."""
        # Override the dependency to return our mock
        client.app.dependency_overrides[get_read_event_service] = lambda: (
            mock_event_service
        )

        try:
            # Mock the search_events method to return a sample result
            mock_event_service.search_events = AsyncMock(
                return_value={"items": [], "next_page_id": None}
            )

            # Test with multiple filters including source
            response = client.get(
                f"/api/conversations/{sample_conversation_id}/events/search",
                params={
                    "kind": "MessageEvent",
                    "source": "user",
                    "timestamp__gte": "2025-01-01T12:00:00Z",
                    "limit": 20,
                },
            )

            assert response.status_code == 200
            mock_event_service.search_events.assert_called_once()
            # Verify that all parameters were passed correctly
            call_args = mock_event_service.search_events.call_args
            # Check args: (page_id, limit, kind, source, body, sort_order,
            # timestamp__gte, timestamp__lt)
            assert len(call_args[0]) >= 8  # Should have at least 8 positional args
            assert call_args[0][1] == 20  # limit
            assert call_args[0][2] == "MessageEvent"  # kind
            assert call_args[0][3] == "user"  # source
            assert call_args[0][4] is None  # body should be None
            assert call_args[0][6] is not None  # timestamp__gte should be normalized
            assert call_args[0][7] is None  # timestamp__lt should be None
        finally:
            # Clean up the dependency override
            client.app.dependency_overrides.clear()

    @pytest.mark.asyncio
    async def test_search_events_with_source_filter_real_events(
        self, client, sample_conversation_id
    ):
        """Test source filtering with real events."""
        from openhands.agent_server.event_service import EventService
        from openhands.sdk.llm.message import TextContent

        # Create real EventService with sample events
        event_service = EventService(
            stored=MagicMock(), conversations_dir=Path("test_dir")
        )

        # Create events with different sources
        events = [
            MessageEvent(
                id="user1",
                source="user",
                llm_message=Message(role="user", content=[TextContent(text="Hello")]),
            ),
            MessageEvent(
                id="agent1",
                source="agent",
                llm_message=Message(
                    role="assistant", content=[TextContent(text="Hi there")]
                ),
            ),
            MessageEvent(
                id="user2",
                source="user",
                llm_message=Message(role="user", content=[TextContent(text="Help me")]),
            ),
            MessageEvent(
                id="agent2",
                source="agent",
                llm_message=Message(
                    role="assistant", content=[TextContent(text="Sure")]
                ),
            ),
        ]

        # Setup conversation mock
        conversation = MagicMock()
        state = MagicMock()
        state.events = events
        state.__enter__ = MagicMock(return_value=state)
        state.__exit__ = MagicMock(return_value=None)
        conversation._state = state
        event_service._conversation = conversation

        client.app.dependency_overrides[get_read_event_service] = lambda: event_service

        try:
            # Test filtering by source="user" - should return 2 events
            response = client.get(
                f"/api/conversations/{sample_conversation_id}/events/search",
                params={"source": "user", "limit": 10},
            )

            assert response.status_code == 200
            result = response.json()
            assert len(result["items"]) == 2
            returned_ids = [event["id"] for event in result["items"]]
            assert "user1" in returned_ids
            assert "user2" in returned_ids

        finally:
            client.app.dependency_overrides.clear()

    @pytest.mark.asyncio
    async def test_search_events_with_body_filter_real_events(
        self, client, sample_conversation_id
    ):
        """Test body filtering with real events."""
        from openhands.agent_server.event_service import EventService
        from openhands.sdk.llm.message import TextContent

        # Create real EventService with sample events
        event_service = EventService(
            stored=MagicMock(), conversations_dir=Path("test_dir")
        )

        # Create events with different message content
        events = [
            MessageEvent(
                id="hello1",
                source="user",
                llm_message=Message(
                    role="user", content=[TextContent(text="Hello world")]
                ),
            ),
            MessageEvent(
                id="python1",
                source="agent",
                llm_message=Message(
                    role="assistant", content=[TextContent(text="Python is great")]
                ),
            ),
            MessageEvent(
                id="hello2",
                source="user",
                llm_message=Message(
                    role="user", content=[TextContent(text="Say hello to everyone")]
                ),
            ),
            MessageEvent(
                id="other1",
                source="agent",
                llm_message=Message(
                    role="assistant", content=[TextContent(text="JavaScript rocks")]
                ),
            ),
        ]

        # Setup conversation mock
        conversation = MagicMock()
        state = MagicMock()
        state.events = events
        state.__enter__ = MagicMock(return_value=state)
        state.__exit__ = MagicMock(return_value=None)
        conversation._state = state
        event_service._conversation = conversation

        client.app.dependency_overrides[get_read_event_service] = lambda: event_service

        try:
            # Test filtering by body="hello" (case-insensitive) - should return 2 events
            response = client.get(
                f"/api/conversations/{sample_conversation_id}/events/search",
                params={"body": "hello", "limit": 10},
            )

            assert response.status_code == 200
            result = response.json()
            assert len(result["items"]) == 2
            returned_ids = [event["id"] for event in result["items"]]
            assert "hello1" in returned_ids
            assert "hello2" in returned_ids

        finally:
            client.app.dependency_overrides.clear()


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="requires time.tzset")
@pytest.mark.parametrize(
    ("params", "expected"),
    [
        ({"timestamp__gte": "2025-11-02T06:30:00Z"}, ["second"]),
        ({"timestamp__lt": "2025-11-02T06:30:00Z"}, ["first"]),
    ],
)
@pytest.mark.parametrize("operation", ["search", "count"])
def test_timestamp_filters_preserve_dst_fold(
    client, sample_conversation_id, tmp_path, monkeypatch, params, expected, operation
):
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        event_log = EventLog(InMemoryFileStore())
        for event_id, timestamp in [
            ("first", "2025-11-02T05:45:00+00:00"),
            ("second", "2025-11-02T06:45:00+00:00"),
        ]:
            event_log.append(
                MessageEvent(
                    id=event_id,
                    source="user",
                    timestamp=timestamp,
                    llm_message=Message(role="user"),
                )
            )
        service = EventService(stored=MagicMock(), conversations_dir=tmp_path)
        service._persisted_events = event_log
        client.app.dependency_overrides[get_read_event_service] = lambda: service
        endpoint = f"/api/conversations/{sample_conversation_id}/events"

        response = client.get(f"{endpoint}/{operation}", params=params)
        assert response.status_code == 200
        if operation == "search":
            assert [event["id"] for event in response.json()["items"]] == expected
        else:
            assert response.json() == len(expected)
    finally:
        client.app.dependency_overrides.clear()
        monkeypatch.undo()
        time.tzset()


class TestReadEventServiceSeam:
    """The read seam must serve archived history without handing out a runtime.

    ``get_event_service`` 404s an archived conversation because archiving
    releases its runtime; ``get_read_event_service`` falls back to the persisted
    event log so history stays readable, mirroring the Docker runtime's
    ``serves_persisted_event_reads`` behaviour.
    """

    @pytest.mark.asyncio
    async def test_real_local_registry_preserves_runtime_reads(self, tmp_path):
        service = ConversationService(conversations_dir=tmp_path / "conversations")
        async with service:
            info, _ = await service.start_conversation(
                StartConversationRequest(
                    agent=Agent(llm=LLM(model="openai/gpt-4o"), tools=[]),
                    workspace=LocalWorkspace(working_dir=str(tmp_path)),
                )
            )
            app = FastAPI()
            app.state.conversation_registry = ConversationRegistry(
                Config(), ServerStores.from_config(Config())
            )
            request = Request({"type": "http", "app": app})
            resolved = await get_read_event_service(info.id, request, service)
            assert resolved is await service.get_event_service(info.id)

    @pytest.mark.asyncio
    async def test_archived_conversation_reads_from_persisted_log(self):
        conversation_id = uuid4()
        persisted = MagicMock(spec=EventService)
        service = AsyncMock()
        service.get_event_service.return_value = None
        service.is_conversation_archived.return_value = True
        service.get_persisted_event_service.return_value = persisted
        request = MagicMock()
        request.app.state = MagicMock(spec=[])

        resolved = await get_read_event_service(conversation_id, request, service)

        assert resolved is persisted
        service.get_persisted_event_service.assert_awaited_once_with(conversation_id)

    @pytest.mark.asyncio
    async def test_live_conversation_reads_from_runtime(self):
        conversation_id = uuid4()
        live = MagicMock(spec=EventService)
        service = AsyncMock()
        service.get_event_service.return_value = live
        request = MagicMock()
        request.app.state = MagicMock(spec=[])

        resolved = await get_read_event_service(conversation_id, request, service)

        assert resolved is live
        service.get_persisted_event_service.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_unknown_conversation_still_404s(self):
        service = AsyncMock()
        service.get_event_service.return_value = None
        service.is_conversation_archived.return_value = False
        request = MagicMock()
        request.app.state = MagicMock(spec=[])

        with pytest.raises(NotFound):
            await get_read_event_service(uuid4(), request, service)


def test_browser_batch_reads_archived_history(client, sample_conversation_id):
    event = MessageEvent(
        id="00000000-0000-0000-0000-000000000001",
        source="user",
        llm_message=Message(role="user", content=[TextContent(text="hi")]),
    )
    persisted = AsyncMock(spec=EventService)
    persisted.batch_get_events.return_value = [event, None]
    service = AsyncMock(spec=ConversationService)
    service.get_event_service.return_value = None
    service.is_conversation_archived.return_value = True
    service.get_persisted_event_service.return_value = persisted
    update_test_context(client.app, conversation_service=service)

    event_ids = [event.id, "missing-event"]
    response = client.post(
        f"/api/conversations/{sample_conversation_id}/events/batch", json=event_ids
    )

    assert response.status_code == 200
    known, missing = response.json()
    assert known["id"] == event.id
    assert missing is None
    service.get_persisted_event_service.assert_awaited_once_with(sample_conversation_id)
    persisted.batch_get_events.assert_awaited_once_with(event_ids)


def test_unknown_event_id_is_404_and_null_in_batch(client, sample_conversation_id):
    """An unknown id is a 404 from get-one and null in its batch-get slot."""
    event_log = EventLog(InMemoryFileStore())
    known = MessageEvent(
        id="00000000-0000-0000-0000-000000000001",
        source="user",
        llm_message=Message(role="user", content=[TextContent(text="hi")]),
    )
    event_log.append(known)
    event_service = EventService(stored=MagicMock(), conversations_dir=Path("x"))
    conversation = MagicMock()
    conversation._state.events = event_log
    event_service._conversation = conversation
    client.app.dependency_overrides[get_read_event_service] = lambda: event_service
    client.app.dependency_overrides[get_event_service] = lambda: event_service
    url = f"/api/conversations/{sample_conversation_id}/events"

    try:
        assert client.get(f"{url}/{known.id}").json()["id"] == known.id
        assert client.get(f"{url}/qa-missing-event").status_code == 404

        response = client.request(
            "GET", url, json=["qa-missing-event", known.id, "qa-missing-2"]
        )
        assert response.status_code == 200
        body = response.json()
        assert len(body) == 3
        assert body[0] is None and body[2] is None
        assert body[1]["id"] == known.id

        # Browser-safe POST alias: same payload and ordered null semantics.
        post_response = client.post(
            f"{url}/batch", json=["qa-missing-event", known.id, "qa-missing-2"]
        )
        assert post_response.status_code == 200
        assert post_response.json() == body
        assert client.post(f"{url}/batch", json=[]).json() == []
    finally:
        client.app.dependency_overrides.clear()


def test_send_message_passes_the_delivery(
    client, sample_conversation_id, mock_event_service
):
    client.app.dependency_overrides[get_event_service] = lambda: mock_event_service

    response = client.post(
        f"/api/conversations/{sample_conversation_id}/events",
        json={
            "role": "user",
            "content": [{"type": "text", "text": "after this"}],
            "run": True,
            "delivery": "queue",
        },
    )

    assert response.status_code == 200
    assert mock_event_service.send_message.call_args.kwargs["delivery"] == "queue"


def test_send_message_refuses_an_unknown_delivery(
    client, sample_conversation_id, mock_event_service
):
    client.app.dependency_overrides[get_event_service] = lambda: mock_event_service

    response = client.post(
        f"/api/conversations/{sample_conversation_id}/events",
        json={"role": "user", "content": [], "delivery": "later"},
    )

    assert response.status_code == 422
    mock_event_service.send_message.assert_not_called()


@pytest.mark.parametrize(
    ("method", "suffix", "service_method"),
    [
        ("DELETE", "", "remove_queued_message"),
        ("POST", "/send_now", "send_queued_message_now"),
    ],
)
@pytest.mark.parametrize(("found", "status"), [(True, 200), (False, 404)])
def test_queued_message_routes(
    client,
    sample_conversation_id,
    mock_event_service,
    method,
    suffix,
    service_method,
    found,
    status,
):
    setattr(mock_event_service, service_method, AsyncMock(return_value=found))
    client.app.dependency_overrides[get_event_service] = lambda: mock_event_service

    response = client.request(
        method,
        f"/api/conversations/{sample_conversation_id}/queued_messages/abc{suffix}",
    )

    assert response.status_code == status
    if service_method == "send_queued_message_now":
        mock_event_service.send_queued_message_now.assert_awaited_once_with(
            "abc", run=True
        )
    else:
        mock_event_service.remove_queued_message.assert_awaited_once_with("abc")


def test_send_queued_message_now_can_leave_the_agent_idle(
    client, sample_conversation_id, mock_event_service
):
    mock_event_service.send_queued_message_now = AsyncMock(return_value=True)
    client.app.dependency_overrides[get_event_service] = lambda: mock_event_service

    response = client.post(
        f"/api/conversations/{sample_conversation_id}/queued_messages/abc/send_now",
        params={"run": "false"},
    )

    assert response.status_code == 200
    mock_event_service.send_queued_message_now.assert_awaited_once_with(
        "abc", run=False
    )


def test_respond_to_confirmation_keeps_its_request_and_response(client, tmp_path):
    conversation = LocalConversation(
        agent=make_agent(), workspace=str(tmp_path), visualizer=None
    )
    [call] = park_batch(conversation, think_call("call_a"))
    service = EventService(
        stored=StoredConversation(
            id=conversation.id, workspace=LocalWorkspace(working_dir=str(tmp_path))
        ),
        agent=make_agent(),
        conversations_dir=tmp_path,
    )
    service._conversation = conversation
    client.app.dependency_overrides[get_event_service] = lambda: service
    url = f"/api/conversations/{conversation.id}/events/respond_to_confirmation"

    first = client.post(url, json={"accept": False, "reason": "Not safe"})
    again = client.post(url, json={"accept": False})

    assert [(r.status_code, r.json()) for r in (first, again)] == [
        (200, {"success": True}),
        (200, {"success": True}),
    ]
    assert client.post(url, json={}).status_code == 422
    assert [(d.decision, d.action_ids) for d in decisions(conversation)] == [
        ("rejected", [call.id])
    ]
    assert [
        (e.action_id, e.rejection_reason)
        for e in conversation.state.events
        if isinstance(e, UserRejectObservation)
    ] == [(call.id, "Not safe")]
