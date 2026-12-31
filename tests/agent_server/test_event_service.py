import asyncio
import contextlib
import io
import json
import logging
import shutil
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from datetime import UTC, datetime
from pathlib import Path
from typing import cast
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from pydantic import SecretStr

from openhands.agent_server import (
    event_router,
    event_service as event_service_module,
    server_details_router as sdr,
)
from openhands.agent_server.conversation_lease import LEASE_FILE_NAME
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.errors import status_for
from openhands.agent_server.event_router import run_gateway_message
from openhands.agent_server.event_service import (
    EventService,
    RunSlot,
    _log_emit_failure,
)
from openhands.agent_server.exceptions import (
    CondensationUnavailable,
    ConversationRunLimitExceeded,
    ServiceInactive,
)
from openhands.agent_server.file_router import _create_zip_from_directory
from openhands.agent_server.models import (
    ConfirmationResponseRequest,
    EventPage,
    EventSortOrder,
    StoredConversation,
)
from openhands.agent_server.pub_sub import Subscriber
from openhands.agent_server.title_executor import TitleExecutor
from openhands.sdk import LLM, Agent, AgentBase, Conversation, Message
from openhands.sdk.agent import ACPAgent
from openhands.sdk.context import AgentContext
from openhands.sdk.context.condenser import NoOpCondenser
from openhands.sdk.conversation.event_store import EventLog
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.conversation.fifo_lock import FIFOLock
from openhands.sdk.conversation.impl.local_conversation import (
    ACP_INFLIGHT_PROMPT_USER_MESSAGE_ID,
    ACP_SUPERSEDE_INFLIGHT_PROMPT,
    LocalConversation,
)
from openhands.sdk.conversation.message_request import SendMessageRequest
from openhands.sdk.conversation.state import (
    ConversationExecutionStatus,
    ConversationState,
)
from openhands.sdk.credential import CredentialSyncError
from openhands.sdk.errors import DomainError
from openhands.sdk.event import AgentErrorEvent, Event, UserRejectObservation
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.event.conversation_state import ConversationStateUpdateEvent
from openhands.sdk.event.llm_convertible import (
    ActionEvent,
    MessageEvent,
    ObservationEvent,
)
from openhands.sdk.io.local import LocalFileStore
from openhands.sdk.io.memory import InMemoryFileStore
from openhands.sdk.llm import MessageToolCall, TextContent
from openhands.sdk.llm.llm_registry import LLMRegistry
from openhands.sdk.mcp.config import coerce_mcp_config
from openhands.sdk.secret import StaticSecret
from openhands.sdk.security.confirmation_policy import NeverConfirm
from openhands.sdk.skills import Skill
from openhands.sdk.subagent.schema import AgentDefinition
from openhands.sdk.utils.cipher import FERNET_TOKEN_PREFIX, Cipher
from openhands.sdk.utils.pydantic_secrets import REDACTED_SECRET_VALUE
from openhands.sdk.workspace import LocalWorkspace
from openhands.tools.terminal import TerminalAction, TerminalObservation
from tests.agent_server.stress.scripts import (
    SlowTestLLM,
    start_conversation_with_test_llm,
    text_message,
)
from tests.sdk.conversation.confirmation_batch import (
    decisions,
    finish_call,
    make_agent,
    park_batch,
    think_call,
)


# Agent for a new conversation. meta.json (StoredConversation) no longer carries
# the agent — base_state.json is its single source of truth — so tests pass it to
# EventService separately.
def _sample_agent() -> Agent:
    return Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[])


def _status_tracking_mock() -> MagicMock:
    """A mocked ConversationState whose transition() sets execution_status."""
    state = MagicMock()

    def transition(to: ConversationExecutionStatus, reason: str) -> None:
        state.execution_status = to

    state.transition.side_effect = transition
    return state


@pytest.fixture
def sample_agent():
    return _sample_agent()


@pytest.fixture
def sample_stored_conversation():
    """Create a sample StoredConversation for testing."""
    return StoredConversation(
        id=uuid4(),
        workspace=LocalWorkspace(working_dir="workspace/project"),
        confirmation_policy=NeverConfirm(),
        initial_message=None,
        metrics=None,
        created_at=datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC),
        updated_at=datetime(2025, 1, 1, 12, 30, 0, tzinfo=UTC),
    )


@pytest.fixture
def event_service(sample_stored_conversation, sample_agent):
    """Create an EventService instance for testing."""
    service = EventService(
        stored=sample_stored_conversation,
        agent=sample_agent,
        conversations_dir=Path("test_conversation_dir"),
    )
    return service


@pytest.mark.asyncio
async def test_gateway_does_not_save_while_a_previous_run_remains_active(
    event_service, monkeypatch
):
    monkeypatch.setattr(event_router, "_GATEWAY_RUN_TIMEOUT_SECONDS", 0.02)
    previous_run = asyncio.create_task(asyncio.Event().wait())
    event_service._run_task = previous_run
    event_service.send_message = AsyncMock()
    try:
        with pytest.raises(DomainError) as error:
            await run_gateway_message(SendMessageRequest(), event_service)
    finally:
        previous_run.cancel()
        with suppress(asyncio.CancelledError):
            await previous_run

    assert status_for(error.value) == 504
    event_service.send_message.assert_not_awaited()


@pytest.fixture
def mock_conversation_with_events():
    """Create a mock conversation with sample events."""
    conversation = MagicMock(spec=Conversation)
    state = MagicMock(spec=ConversationState)

    # Create sample events with different timestamps and kinds
    events = [
        MessageEvent(
            id=f"event{index}", source="user", llm_message=Message(role="user")
        )
        for index in range(1, 6)
    ]

    state.events = events
    state.__enter__ = MagicMock(return_value=state)
    state.__exit__ = MagicMock(return_value=None)
    conversation._state = state

    return conversation


@pytest.fixture
def mock_conversation_with_timestamped_events():
    """Create a mock conversation with events having specific timestamps for testing."""
    conversation = MagicMock(spec=Conversation)
    state = MagicMock(spec=ConversationState)

    # Create events with specific ISO format timestamps
    # These timestamps are in chronological order
    timestamps = [
        "2025-01-01T10:00:00.000000",
        "2025-01-01T11:00:00.000000",
        "2025-01-01T12:00:00.000000",
        "2025-01-01T13:00:00.000000",
        "2025-01-01T14:00:00.000000",
    ]

    events = []
    for index, timestamp in enumerate(timestamps, 1):
        event = MessageEvent(
            id=f"event{index}",
            source="user",
            llm_message=Message(role="user"),
            timestamp=timestamp,
        )
        events.append(event)

    state.events = events
    state.__enter__ = MagicMock(return_value=state)
    state.__exit__ = MagicMock(return_value=None)
    conversation._state = state

    return conversation


def _message_event(event_id: str, text: str, timestamp: str) -> MessageEvent:
    return MessageEvent(
        id=event_id,
        source="user",
        llm_message=Message(role="user", content=[TextContent(text=text)]),
        timestamp=timestamp,
    )


def _event_log_with_unreadable_middle(
    fs, unreadable_payload: str | bytes
) -> tuple[EventLog, MessageEvent, MessageEvent, str]:
    event0 = _message_event(
        "00000000-0000-0000-0000-000000000001",
        "first",
        "2026-06-16T09:00:00",
    )
    unreadable_event_id = "00000000-0000-0000-0000-000000000002"
    event2 = _message_event(
        "00000000-0000-0000-0000-000000000003",
        "third",
        "2026-06-16T09:00:02",
    )
    unreadable_path = f"events/event-00001-{unreadable_event_id}.json"
    fs.write(
        f"events/event-00000-{event0.id}.json",
        event0.model_dump_json(exclude_none=True),
    )
    fs.write(unreadable_path, unreadable_payload)
    fs.write(
        f"events/event-00002-{event2.id}.json",
        event2.model_dump_json(exclude_none=True),
    )
    return EventLog(fs), event0, event2, unreadable_path


def _attach_event_log(event_service, event_log: EventLog) -> None:
    conversation = MagicMock(spec=Conversation)
    state = MagicMock(spec=ConversationState)
    state.events = event_log
    conversation._state = state
    event_service._conversation = conversation


class TestEventServiceSearchEvents:
    """Test cases for EventService.search_events method."""

    @pytest.mark.asyncio
    async def test_search_events_inactive_service(self, event_service):
        """Test that search_events raises ValueError when conversation is not active."""
        event_service._conversation = None

        with pytest.raises(ServiceInactive):
            await event_service.search_events()

    @pytest.mark.asyncio
    async def test_search_events_empty_result(self, event_service):
        """Test search_events with no events."""
        # Mock conversation with empty events
        conversation = MagicMock(spec=Conversation)
        state = MagicMock(spec=ConversationState)
        state.events = []
        state.__enter__ = MagicMock(return_value=state)
        state.__exit__ = MagicMock(return_value=None)
        conversation._state = state

        event_service._conversation = conversation

        result = await event_service.search_events()

        assert isinstance(result, EventPage)
        assert result.items == []
        assert result.next_page_id is None

    @pytest.mark.asyncio
    async def test_search_events_basic(
        self, event_service, mock_conversation_with_events
    ):
        """Test basic search_events functionality."""
        event_service._conversation = mock_conversation_with_events

        result = await event_service.search_events()

        assert len(result.items) == 5
        assert result.next_page_id is None
        # Default sort is TIMESTAMP (ascending), so first event should be earliest
        assert result.items[0].timestamp < result.items[-1].timestamp

    @pytest.mark.asyncio
    async def test_search_events_kind_filter(
        self, event_service, mock_conversation_with_events
    ):
        """Test filtering events by kind."""
        event_service._conversation = mock_conversation_with_events

        # Test filtering by ActionEvent
        result = await event_service.search_events(kind="ActionEvent")
        assert len(result.items) == 0

        # Test filtering by MessageEvent
        result = await event_service.search_events(
            kind="openhands.sdk.event.llm_convertible.message.MessageEvent"
        )
        assert len(result.items) == 5
        for event in result.items:
            assert event.__class__.__name__ == "MessageEvent"

        # Test filtering by non-existent kind
        result = await event_service.search_events(kind="NonExistentEvent")
        assert len(result.items) == 0

    @pytest.mark.asyncio
    async def test_search_events_short_kind_matches_qualified_kind(
        self, event_service, mock_conversation_with_events
    ):
        """The bare class name (the wire ``kind``) filters like the full path."""
        event_service._conversation = mock_conversation_with_events

        qualified = await event_service.search_events(
            kind="openhands.sdk.event.llm_convertible.message.MessageEvent"
        )
        short = await event_service.search_events(kind="MessageEvent")
        assert len(short.items) == 5
        assert [e.id for e in short.items] == [e.id for e in qualified.items]
        assert short.next_page_id == qualified.next_page_id

        # Combined with another filter, both apply.
        result = await event_service.search_events(kind="MessageEvent", source="user")
        assert len(result.items) == 5
        result = await event_service.search_events(kind="MessageEvent", source="agent")
        assert len(result.items) == 0

        # A partial module path is neither the short nor the full name.
        result = await event_service.search_events(kind="message.MessageEvent")
        assert len(result.items) == 0

    @pytest.mark.asyncio
    async def test_search_events_sorting(
        self, event_service, mock_conversation_with_events
    ):
        """Test sorting events by timestamp."""
        event_service._conversation = mock_conversation_with_events

        # Test TIMESTAMP (ascending) - default
        result = await event_service.search_events(sort_order=EventSortOrder.TIMESTAMP)
        assert len(result.items) == 5
        for i in range(len(result.items) - 1):
            assert result.items[i].timestamp <= result.items[i + 1].timestamp

        # Test TIMESTAMP_DESC (descending)
        result = await event_service.search_events(
            sort_order=EventSortOrder.TIMESTAMP_DESC
        )
        assert len(result.items) == 5
        for i in range(len(result.items) - 1):
            assert result.items[i].timestamp >= result.items[i + 1].timestamp

    @pytest.mark.asyncio
    async def test_search_events_pagination(
        self, event_service, mock_conversation_with_events
    ):
        """Test pagination functionality."""
        event_service._conversation = mock_conversation_with_events

        # Test first page with limit 2
        result = await event_service.search_events(limit=2)
        assert len(result.items) == 2
        assert result.next_page_id is not None

        # Test second page using next_page_id
        result = await event_service.search_events(page_id=result.next_page_id, limit=2)
        assert len(result.items) == 2
        assert result.next_page_id is not None

        # Test third page
        result = await event_service.search_events(page_id=result.next_page_id, limit=2)
        assert len(result.items) == 1  # Only one item left
        assert result.next_page_id is None

    @pytest.mark.asyncio
    async def test_search_events_combined_filter_and_sort(
        self, event_service, mock_conversation_with_events
    ):
        """Test combining kind filtering with sorting."""
        event_service._conversation = mock_conversation_with_events

        # Filter by ActionEvent and sort by TIMESTAMP_DESC
        result = await event_service.search_events(
            kind="openhands.sdk.event.llm_convertible.message.MessageEvent",
            sort_order=EventSortOrder.TIMESTAMP_DESC,
        )

        assert len(result.items) == 5
        for event in result.items:
            assert event.__class__.__name__ == "MessageEvent"
        # Should be sorted by timestamp descending (newest first)
        assert result.items[0].timestamp > result.items[1].timestamp

    @pytest.mark.asyncio
    async def test_search_events_pagination_with_filter(
        self, event_service, mock_conversation_with_events
    ):
        """Test pagination with filtering."""
        event_service._conversation = mock_conversation_with_events

        # Filter by MessageEvent with limit 1
        result = await event_service.search_events(
            kind="openhands.sdk.event.llm_convertible.message.MessageEvent", limit=1
        )
        assert len(result.items) == 1
        assert result.items[0].__class__.__name__ == "MessageEvent"
        assert result.next_page_id is not None

        # Get second page
        result = await event_service.search_events(
            kind="openhands.sdk.event.llm_convertible.message.MessageEvent",
            page_id=result.next_page_id,
            limit=4,
        )
        assert len(result.items) == 4
        assert result.items[0].__class__.__name__ == "MessageEvent"
        assert result.next_page_id is None  # No more MessageEvents

    @pytest.mark.asyncio
    async def test_search_events_invalid_page_id(
        self, event_service, mock_conversation_with_events
    ):
        """Test search_events with invalid page_id."""
        event_service._conversation = mock_conversation_with_events

        # Use a non-existent page_id
        invalid_page_id = "invalid_event_id"
        result = await event_service.search_events(page_id=invalid_page_id)

        # Should return all items since page_id doesn't match any event
        assert len(result.items) == 5
        assert result.next_page_id is None

    @pytest.mark.asyncio
    async def test_search_events_large_limit(
        self, event_service, mock_conversation_with_events
    ):
        """Test search_events with limit larger than available events."""
        event_service._conversation = mock_conversation_with_events

        result = await event_service.search_events(limit=100)

        assert len(result.items) == 5  # All available events
        assert result.next_page_id is None

    @pytest.mark.parametrize("unreadable_payload", ["", "{not-json", "{}"])
    @pytest.mark.asyncio
    async def test_search_events_skips_unreadable_event_files(
        self, event_service, unreadable_payload
    ):
        fs = InMemoryFileStore()
        event_log, event0, event2, _ = _event_log_with_unreadable_middle(
            fs, unreadable_payload
        )
        _attach_event_log(event_service, event_log)

        result = await event_service.search_events(limit=10)

        assert [event.id for event in result.items] == [event0.id, event2.id]
        assert result.next_page_id is None

    @pytest.mark.asyncio
    async def test_search_events_skips_missing_event_files(self, event_service):
        fs = InMemoryFileStore()
        event_log, event0, event2, unreadable_path = _event_log_with_unreadable_middle(
            fs, "will be deleted"
        )
        fs.delete(unreadable_path)
        _attach_event_log(event_service, event_log)

        result = await event_service.search_events(limit=10)

        assert [event.id for event in result.items] == [event0.id, event2.id]
        assert result.next_page_id is None

    @pytest.mark.asyncio
    async def test_search_events_skips_non_utf8_event_files(
        self, event_service, tmp_path
    ):
        fs = LocalFileStore(str(tmp_path))
        event_log, event0, event2, _ = _event_log_with_unreadable_middle(fs, b"\xff")
        _attach_event_log(event_service, event_log)

        result = await event_service.search_events(limit=10)

        assert [event.id for event in result.items] == [event0.id, event2.id]
        assert result.next_page_id is None

    @pytest.mark.asyncio
    async def test_search_events_zero_limit(
        self, event_service, mock_conversation_with_events
    ):
        """Test search_events with zero limit."""
        event_service._conversation = mock_conversation_with_events

        result = await event_service.search_events(limit=0)

        assert len(result.items) == 0
        # Should still have next_page_id if there are events available
        assert result.next_page_id is not None

    @pytest.mark.asyncio
    async def test_search_events_does_not_scan_whole_log(self, event_service):
        """Loading the most recent N events must be O(limit), not O(total).

        Regression test for a previous implementation that read every event
        from the EventLog before returning a single page, making long
        conversations effectively unusable.
        """

        class _CountingEvents:
            """Sequence wrapper that counts ``__getitem__`` accesses."""

            def __init__(self, items: list[Event]):
                self._items = items
                self.getitem_calls = 0
                # ``get_index`` is what EventLog exposes; mirroring it lets us
                # verify the O(1) page_id lookup path is exercised.
                self._id_to_idx = {e.id: i for i, e in enumerate(items)}

            def __len__(self) -> int:
                return len(self._items)

            def __getitem__(self, idx: int) -> Event:
                self.getitem_calls += 1
                return self._items[idx]

            def __iter__(self):  # pragma: no cover - must NOT be used in fast path
                raise AssertionError(
                    "search_events fell back to full iteration; expected "
                    "index-based access only"
                )

            def get_index(self, event_id: str) -> int:
                return self._id_to_idx[event_id]

        total = 1000
        events = [
            MessageEvent(
                id=f"event{i:05d}",
                source="user",
                llm_message=Message(role="user"),
            )
            for i in range(total)
        ]
        wrapper = _CountingEvents(cast(list[Event], events))

        conversation = MagicMock(spec=Conversation)
        state = MagicMock(spec=ConversationState)
        state.events = wrapper
        state.__enter__ = MagicMock(return_value=state)
        state.__exit__ = MagicMock(return_value=None)
        conversation._state = state
        event_service._conversation = conversation

        # First page: 50 most recent events out of 1000.
        result = await event_service.search_events(
            limit=50, sort_order=EventSortOrder.TIMESTAMP_DESC
        )
        assert len(result.items) == 50
        assert result.items[0].id == events[-1].id
        assert result.items[-1].id == events[-50].id
        assert result.next_page_id == events[-51].id
        # Must read at most limit + 1 events (one extra for next_page_id).
        assert wrapper.getitem_calls <= 51, (
            f"Expected <=51 getitem calls, got {wrapper.getitem_calls}"
        )

        # Second page via page_id: also O(limit) and uses get_index (no scan).
        wrapper.getitem_calls = 0
        next_page = await event_service.search_events(
            page_id=result.next_page_id,
            limit=50,
            sort_order=EventSortOrder.TIMESTAMP_DESC,
        )
        assert len(next_page.items) == 50
        assert next_page.items[0].id == events[-51].id
        assert wrapper.getitem_calls <= 51

    @pytest.mark.asyncio
    async def test_search_events_exact_pagination_boundary(self, event_service):
        """Test pagination when the number of events exactly matches the limit."""
        # Create exactly 3 events
        conversation = MagicMock(spec=Conversation)
        state = MagicMock(spec=ConversationState)

        events = [
            MessageEvent(
                id=f"event{index}", source="user", llm_message=Message(role="user")
            )
            for index in range(1, 4)
        ]

        state.events = events
        state.__enter__ = MagicMock(return_value=state)
        state.__exit__ = MagicMock(return_value=None)
        conversation._state = state

        event_service._conversation = conversation

        # Request exactly 3 events (same as available)
        result = await event_service.search_events(limit=3)

        assert len(result.items) == 3
        assert result.next_page_id is None  # No more events available

    @pytest.mark.asyncio
    async def test_search_events_timestamp_gte_filter(
        self, event_service, mock_conversation_with_timestamped_events
    ):
        """Test filtering events with timestamp__gte (greater than or equal)."""
        event_service._conversation = mock_conversation_with_timestamped_events

        # Filter events >= 12:00:00 (should return events 3, 4, 5)
        filter_time = datetime(2025, 1, 1, 12, 0, 0)
        result = await event_service.search_events(timestamp__gte=filter_time)

        assert len(result.items) == 3
        assert result.items[0].id == "event3"
        assert result.items[1].id == "event4"
        assert result.items[2].id == "event5"
        # All returned events should have timestamp >= filter value
        filter_iso = filter_time.isoformat()
        for event in result.items:
            assert event.timestamp >= filter_iso

    @pytest.mark.asyncio
    async def test_search_events_timestamp_lt_filter(
        self, event_service, mock_conversation_with_timestamped_events
    ):
        """Test filtering events with timestamp__lt (less than)."""
        event_service._conversation = mock_conversation_with_timestamped_events

        # Filter events < 13:00:00 (should return events 1, 2, 3)
        filter_time = datetime(2025, 1, 1, 13, 0, 0)
        result = await event_service.search_events(timestamp__lt=filter_time)

        assert len(result.items) == 3
        assert result.items[0].id == "event1"
        assert result.items[1].id == "event2"
        assert result.items[2].id == "event3"
        # All returned events should have timestamp < filter value
        filter_iso = filter_time.isoformat()
        for event in result.items:
            assert event.timestamp < filter_iso

    @pytest.mark.asyncio
    async def test_search_events_timestamp_range_filter(
        self, event_service, mock_conversation_with_timestamped_events
    ):
        """Test filtering events with both timestamp__gte and timestamp__lt."""
        event_service._conversation = mock_conversation_with_timestamped_events

        # Filter events between 11:00:00 and 13:00:00 (should return events 2, 3)
        gte_time = datetime(2025, 1, 1, 11, 0, 0)
        lt_time = datetime(2025, 1, 1, 13, 0, 0)
        result = await event_service.search_events(
            timestamp__gte=gte_time, timestamp__lt=lt_time
        )

        assert len(result.items) == 2
        assert result.items[0].id == "event2"
        assert result.items[1].id == "event3"
        # All returned events should be within the range
        gte_iso = gte_time.isoformat()
        lt_iso = lt_time.isoformat()
        for event in result.items:
            assert event.timestamp >= gte_iso
            assert event.timestamp < lt_iso

    @pytest.mark.asyncio
    async def test_search_events_timestamp_filter_with_timezone_aware(
        self, event_service, mock_conversation_with_timestamped_events
    ):
        """Test filtering events with timezone-aware datetime requires normalization.

        Event timestamps are naive (server local time), so callers must normalize
        timezone-aware datetimes to naive before filtering. This is done by the
        REST/WebSocket API layer via normalize_datetime_to_server_timezone().
        """
        event_service._conversation = mock_conversation_with_timestamped_events

        # Filter events >= 12:00:00 (naive, as if normalized by API layer)
        # The API layer would convert a tz-aware datetime to naive server time
        filter_time = datetime(2025, 1, 1, 12, 0, 0)  # naive datetime
        result = await event_service.search_events(timestamp__gte=filter_time)

        assert len(result.items) == 3
        assert result.items[0].id == "event3"
        assert result.items[1].id == "event4"
        assert result.items[2].id == "event5"

    @pytest.mark.asyncio
    async def test_search_events_timestamp_filter_no_matches(
        self, event_service, mock_conversation_with_timestamped_events
    ):
        """Test filtering events with timestamps that don't match any events."""
        event_service._conversation = mock_conversation_with_timestamped_events

        # Filter events >= 15:00:00 (should return no events)
        filter_time = datetime(2025, 1, 1, 15, 0, 0)
        result = await event_service.search_events(timestamp__gte=filter_time)

        assert len(result.items) == 0
        assert result.next_page_id is None

    @pytest.mark.asyncio
    async def test_search_events_timestamp_filter_all_events(
        self, event_service, mock_conversation_with_timestamped_events
    ):
        """Test filtering events with timestamps that include all events."""
        event_service._conversation = mock_conversation_with_timestamped_events

        # Filter events >= 09:00:00 (should return all events)
        filter_time = datetime(2025, 1, 1, 9, 0, 0)
        result = await event_service.search_events(timestamp__gte=filter_time)

        assert len(result.items) == 5
        assert result.items[0].id == "event1"
        assert result.items[4].id == "event5"


class TestEventServiceCountEvents:
    """Test cases for EventService.count_events method."""

    @pytest.mark.asyncio
    async def test_count_events_inactive_service(self, event_service):
        """Test that count_events raises ValueError when service is inactive."""
        event_service._conversation = None

        with pytest.raises(ServiceInactive):
            await event_service.count_events()

    @pytest.mark.asyncio
    async def test_count_events_empty_result(self, event_service):
        """Test count_events with no events."""
        conversation = MagicMock(spec=Conversation)
        state = MagicMock(spec=ConversationState)
        state.events = []
        state.__enter__ = MagicMock(return_value=state)
        state.__exit__ = MagicMock(return_value=None)
        conversation._state = state

        event_service._conversation = conversation

        result = await event_service.count_events()
        assert result == 0

    @pytest.mark.asyncio
    async def test_count_events_basic(
        self, event_service, mock_conversation_with_events
    ):
        """Test basic count_events functionality."""
        event_service._conversation = mock_conversation_with_events

        result = await event_service.count_events()
        assert result == 5  # Total events in mock_conversation_with_events

    @pytest.mark.asyncio
    async def test_count_events_kind_filter(
        self, event_service, mock_conversation_with_events
    ):
        """Test counting events with kind filter."""
        event_service._conversation = mock_conversation_with_events

        # Count all events
        result = await event_service.count_events()
        assert result == 5

        # Count ActionEvent events (should be 5)
        result = await event_service.count_events(
            kind="openhands.sdk.event.llm_convertible.message.MessageEvent"
        )
        assert result == 5

        # The bare class name (the wire ``kind``) counts the same events
        result = await event_service.count_events(kind="MessageEvent")
        assert result == 5
        result = await event_service.count_events(kind="MessageEvent", source="agent")
        assert result == 0

        # Count non-existent event type (should be 0)
        result = await event_service.count_events(kind="NonExistentEvent")
        assert result == 0

    @pytest.mark.asyncio
    async def test_count_events_skips_unreadable_event_files_when_filtering(
        self, event_service
    ):
        fs = InMemoryFileStore()
        event_log, _, _, _ = _event_log_with_unreadable_middle(fs, "")
        _attach_event_log(event_service, event_log)

        assert await event_service.count_events() == 3
        assert await event_service.count_events(source="user") == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("filter_time", "expected"),
        [
            pytest.param(datetime(2025, 1, 1, 12, 0, 0), 3, id="gte_filter"),
            # Event timestamps are naive (server local time); the REST/WebSocket
            # layer normalizes timezone-aware datetimes to naive via
            # normalize_datetime_to_server_timezone() before filtering.
            pytest.param(
                datetime(2025, 1, 1, 12, 0, 0), 3, id="filter_with_timezone_aware"
            ),
            pytest.param(datetime(2025, 1, 1, 15, 0, 0), 0, id="filter_no_matches"),
            pytest.param(datetime(2025, 1, 1, 9, 0, 0), 5, id="filter_all_events"),
        ],
    )
    async def test_count_events_timestamp_gte(
        self,
        event_service,
        mock_conversation_with_timestamped_events,
        filter_time,
        expected,
    ):
        event_service._conversation = mock_conversation_with_timestamped_events

        result = await event_service.count_events(timestamp__gte=filter_time)
        assert result == expected

    @pytest.mark.asyncio
    async def test_count_events_timestamp_lt_filter(
        self, event_service, mock_conversation_with_timestamped_events
    ):
        """Test counting events with timestamp__lt filter."""
        event_service._conversation = mock_conversation_with_timestamped_events

        # Count events < 13:00:00 (should return 3)
        filter_time = datetime(2025, 1, 1, 13, 0, 0)
        result = await event_service.count_events(timestamp__lt=filter_time)
        assert result == 3

    @pytest.mark.asyncio
    async def test_count_events_timestamp_range_filter(
        self, event_service, mock_conversation_with_timestamped_events
    ):
        """Test counting events with both timestamp filters."""
        event_service._conversation = mock_conversation_with_timestamped_events

        # Count events between 11:00:00 and 13:00:00 (should return 2)
        gte_time = datetime(2025, 1, 1, 11, 0, 0)
        lt_time = datetime(2025, 1, 1, 13, 0, 0)
        result = await event_service.count_events(
            timestamp__gte=gte_time, timestamp__lt=lt_time
        )
        assert result == 2


class TestEventServiceSendMessage:
    """Test cases for EventService.send_message method."""

    async def _mock_executor(self, *args):
        """Helper to create a mock coroutine for run_in_executor."""
        return None

    @pytest.mark.asyncio
    async def test_send_message_inactive_service(self, event_service):
        """Test that send_message raises ValueError when service is inactive."""
        event_service._conversation = None
        message = Message(role="user", content=[])

        with pytest.raises(ServiceInactive):
            await event_service.send_message(message)

    @pytest.mark.asyncio
    async def test_send_message_with_run_false_default(self, event_service):
        """Test send_message with default run=True."""
        # Mock conversation and its methods
        conversation = MagicMock()
        state = MagicMock()
        state.execution_status = ConversationExecutionStatus.IDLE
        state.__enter__ = MagicMock(return_value=state)
        state.__exit__ = MagicMock(return_value=None)
        conversation.state = state
        conversation._state = state
        conversation.send_message = MagicMock()
        conversation.run = MagicMock()

        event_service._conversation = conversation
        message = Message(role="user", content=[])

        # Mock the event loop and executor
        with patch("asyncio.get_running_loop") as mock_get_loop:
            mock_loop = MagicMock()
            mock_get_loop.return_value = mock_loop
            mock_loop.run_in_executor.side_effect = lambda *args: self._mock_executor()

            # Call send_message with default run=True
            await event_service.send_message(message)

            # Verify send_message was called via executor
            mock_loop.run_in_executor.assert_any_call(
                None, conversation.send_message, message
            )
            # Verify run was called via executor since run=True and agent is not running
            assert (
                None,
                conversation.run,
            ) not in mock_loop.run_in_executor.call_args_list

    @pytest.mark.asyncio
    async def test_send_message_with_run_false(self, event_service):
        """Test send_message with run=False."""
        # Mock conversation and its methods
        conversation = MagicMock()
        conversation.send_message = MagicMock()
        conversation.run = MagicMock()

        event_service._conversation = conversation
        message = Message(role="user", content=[])

        # Mock the event loop and executor
        with patch("asyncio.get_running_loop") as mock_get_loop:
            mock_loop = MagicMock()
            mock_get_loop.return_value = mock_loop
            mock_loop.run_in_executor.side_effect = lambda *args: self._mock_executor()

            # Call send_message with run=False
            await event_service.send_message(message, run=False)

            # Verify send_message was called via executor
            mock_loop.run_in_executor.assert_called_once_with(
                None, conversation.send_message, message
            )
            # Verify run was NOT called since run=False
            assert mock_loop.run_in_executor.call_count == 1  # Only send_message call

    @pytest.mark.asyncio
    async def test_send_message_records_sender(self, event_service):
        """A sender is passed on to the conversation, which saves it."""
        conversation = MagicMock()
        conversation.send_message = MagicMock()
        event_service._conversation = conversation
        message = Message(role="user", content=[])

        with patch("asyncio.get_running_loop") as mock_get_loop:
            mock_loop = MagicMock()
            mock_get_loop.return_value = mock_loop
            mock_loop.run_in_executor.side_effect = lambda *args: self._mock_executor()

            await event_service.send_message(
                message, run=False, sender="conversation:abc"
            )

        (_, send, sent), _ = mock_loop.run_in_executor.call_args
        assert sent is message
        assert send.func is conversation.send_message
        assert send.keywords == {"sender": "conversation:abc"}

    @pytest.mark.asyncio
    async def test_send_message_with_run_true_agent_already_running(
        self, event_service
    ):
        """Test send_message with run=True but agent already running."""
        # Mock conversation and its methods
        conversation = MagicMock()
        state = MagicMock()
        state.execution_status = ConversationExecutionStatus.RUNNING
        state.__enter__ = MagicMock(return_value=state)
        state.__exit__ = MagicMock(return_value=None)
        conversation.state = state
        conversation._state = state
        conversation.send_message = MagicMock()
        conversation.run = MagicMock()

        event_service._conversation = conversation
        # Simulate conversation already running to test the ValueError path
        event_service._run_task = asyncio.create_task(asyncio.sleep(10))
        message = Message(role="user", content=[])

        # Call send_message with run=True — should silently skip run
        await event_service.send_message(message, run=True)

        conversation.send_message.assert_called_once_with(message)
        # run() delegates to self.run() which checks status under lock
        # and raises ValueError (caught by send_message) — so
        # conversation.run is never invoked.
        conversation.run.assert_not_called()

        # Clean up the simulated running task
        event_service._run_task.cancel()
        with suppress(asyncio.CancelledError):
            await event_service._run_task

    @pytest.mark.asyncio
    async def test_send_message_with_run_true_agent_idle(self, event_service):
        """Test send_message with run=True and agent idle triggers run."""
        # Mock conversation and its methods
        conversation = MagicMock()
        state = MagicMock()
        state.execution_status = ConversationExecutionStatus.IDLE
        state.__enter__ = MagicMock(return_value=state)
        state.__exit__ = MagicMock(return_value=None)
        conversation.state = state
        conversation._state = state
        conversation.send_message = MagicMock()
        conversation.run = MagicMock()

        event_service._conversation = conversation
        event_service._publish_state_update = AsyncMock()
        message = Message(role="user", content=[])

        # Call send_message with run=True
        await event_service.send_message(message, run=True)

        # Verify send_message was called
        conversation.send_message.assert_called_once_with(message)

        # send_message delegates to self.run() which creates a background task
        assert event_service._run_task is not None
        await event_service._run_task

        # Verify run was called since agent was idle
        conversation.run.assert_called_once()

    @pytest.mark.asyncio
    async def test_send_message_with_run_true_interrupts_running_acp_turn(
        self, event_service, tmp_path
    ):
        """A new user message should interrupt an in-flight ACP prompt."""
        agent = ACPAgent(acp_command=["echo", "test"])
        conversation = LocalConversation(
            agent=agent,
            workspace=str(tmp_path),
            max_iteration_per_run=4,
            stuck_detection=False,
        )
        conversation.send_message("initial request")
        event_service._conversation = conversation
        event_service._publish_state_update = AsyncMock()

        first_step_started = asyncio.Event()
        first_step_cancelled = asyncio.Event()
        second_step_seen = asyncio.Event()
        prompts_seen: list[str] = []

        def user_text(event: MessageEvent | None) -> str:
            assert event is not None
            content = event.llm_message.content[0]
            assert isinstance(content, TextContent)
            return content.text

        async def blocking_astep(
            self,  # noqa: ARG001
            conv: LocalConversation,  # noqa: ARG001
            on_event,  # noqa: ARG001
            on_token=None,  # noqa: ARG001
            prompt_message: MessageEvent | None = None,
        ) -> None:
            prompts_seen.append(user_text(prompt_message))
            if len(prompts_seen) == 1:
                first_step_started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    first_step_cancelled.set()
                    raise

            second_step_seen.set()
            conv.state.execution_status = ConversationExecutionStatus.FINISHED

        with (
            patch.object(ACPAgent, "init_state", autospec=True),
            patch.object(ACPAgent, "astep", new=blocking_astep),
        ):
            try:
                await event_service.run()
                await asyncio.wait_for(first_step_started.wait(), timeout=1.0)

                await event_service.send_message(
                    Message(role="user", content=[TextContent(text="intervening")]),
                    run=True,
                )

                await asyncio.wait_for(first_step_cancelled.wait(), timeout=1.0)
                await asyncio.wait_for(second_step_seen.wait(), timeout=1.0)
            finally:
                if (
                    event_service._run_task is not None
                    and not event_service._run_task.done()
                ):
                    conversation.interrupt()
                    with suppress(asyncio.CancelledError, TimeoutError):
                        await asyncio.wait_for(event_service._run_task, timeout=1.0)

        assert prompts_seen == ["initial request", "intervening"]

    @pytest.mark.asyncio
    async def test_send_message_with_run_true_does_not_interrupt_current_acp_prompt(
        self, event_service, tmp_path
    ):
        """Do not cancel the ACP prompt if it already advanced to the new message."""
        agent = ACPAgent(acp_command=["echo", "test"])
        conversation = LocalConversation(
            agent=agent,
            workspace=str(tmp_path),
            max_iteration_per_run=4,
            stuck_detection=False,
        )
        conversation.send_message("initial request")
        conversation.state.execution_status = ConversationExecutionStatus.RUNNING
        event_service._conversation = conversation
        event_service._publish_state_update = AsyncMock()

        release_run = asyncio.Event()
        event_service._run_task = asyncio.create_task(release_run.wait())
        original_send_message = conversation.send_message

        def send_and_mark_active_prompt(message):
            original_send_message(message)
            conversation.state.execution_status = ConversationExecutionStatus.RUNNING
            conversation.state.agent_state = {
                **conversation.state.agent_state,
                ACP_INFLIGHT_PROMPT_USER_MESSAGE_ID: (
                    conversation.state.last_user_message_id
                ),
            }

        conversation.send_message = send_and_mark_active_prompt  # type: ignore[method-assign]
        conversation.interrupt = MagicMock()  # type: ignore[method-assign]

        try:
            await event_service.send_message(
                Message(role="user", content=[TextContent(text="intervening")]),
                run=True,
            )
        finally:
            release_run.set()
            await event_service._run_task
            event_service._run_task = None

        conversation.interrupt.assert_not_called()
        assert event_service._rerun_requested is False

    @pytest.mark.asyncio
    async def test_acp_supersede_holds_capacity_across_interrupt(
        self, event_service, tmp_path
    ):
        """The ACP supersede restart must keep the permit its predecessor held.

        ``send_message(run=True)`` interrupts the in-flight ACP prompt, which
        makes that run yield its permit on the way out, and only then starts the
        replacement run. If the replacement had to acquire a fresh permit it
        could be refused (429) after the conversation's working run was already
        killed -- dropping the user's request with no retryable signal. Holding
        the session permit across the whole supersede window makes the restart
        capacity-safe even when the server is at its limit.
        """
        agent = ACPAgent(acp_command=["echo", "test"])
        conversation = LocalConversation(
            agent=agent,
            workspace=str(tmp_path),
            max_iteration_per_run=4,
            stuck_detection=False,
        )
        conversation.send_message("initial request")
        conversation.state.execution_status = ConversationExecutionStatus.RUNNING
        event_service._conversation = conversation
        event_service._publish_state_update = AsyncMock()
        event_service._mark_running_acp_prompt_superseded = AsyncMock(
            return_value=(True, False)
        )
        # The server is at capacity: one slot, held by the run being superseded.
        event_service._run_semaphore = asyncio.Semaphore(1)
        owner = await RunSlot.acquire(event_service._run_semaphore)
        event_service._run_session_slot = owner
        event_service._run_task = asyncio.create_task(asyncio.Event().wait())

        async def interrupt_and_yield(*, internal_acp_rerun=False):
            # Model the outgoing run yielding its own handle as the interrupt
            # drains it; the session permit survives via the pin.
            run_task = event_service._run_task
            if run_task is not None:
                run_task.cancel()
                with suppress(asyncio.CancelledError):
                    await run_task
            event_service._run_task = None
            conversation.state.execution_status = ConversationExecutionStatus.IDLE
            # With the predecessor's handle gone, a fresh acquire would have
            # succeeded pre-fix -- and a competing caller could have taken it,
            # making the restart below fail with 429.
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(
                    event_service._run_semaphore.acquire(), timeout=0.25
                )
            capacity_held_at_interrupt.set()

        event_service.interrupt = interrupt_and_yield
        replacement_started = asyncio.Event()
        capacity_held_at_interrupt = asyncio.Event()

        async def finishing_astep(
            self,  # noqa: ARG001
            conv: LocalConversation,
            on_event,  # noqa: ARG001
            on_token=None,  # noqa: ARG001
            prompt_message=None,  # noqa: ARG001
        ) -> None:
            replacement_started.set()
            conv.state.execution_status = ConversationExecutionStatus.FINISHED

        with (
            patch.object(ACPAgent, "init_state", autospec=True),
            patch.object(ACPAgent, "astep", new=finishing_astep),
        ):
            # Must not raise ConversationRunLimitExceeded: the restart reuses the
            # session permit its predecessor held instead of acquiring a new one.
            await event_service.send_message(
                Message(role="user", content=[TextContent(text="intervening")]),
                run=True,
            )

            assert event_service._run_task is not None
            await asyncio.wait_for(event_service._run_task, timeout=5)

        assert replacement_started.is_set()
        # Capacity stayed held across the whole supersede window, and the session
        # permit is returned to the shared pool once the chain settles.
        assert capacity_held_at_interrupt.is_set()
        assert event_service._run_session_pins == 0
        assert event_service._run_session_slot is None
        await asyncio.wait_for(event_service._run_semaphore.acquire(), timeout=5)
        event_service._run_semaphore.release()

    @pytest.mark.asyncio
    async def test_acp_supersede_pin_released_when_interrupt_raises(
        self, event_service, tmp_path
    ):
        """The supersede pin must be released even when the interrupt raises."""
        agent = ACPAgent(acp_command=["echo", "test"])
        conversation = LocalConversation(
            agent=agent,
            workspace=str(tmp_path),
            max_iteration_per_run=4,
            stuck_detection=False,
        )
        conversation.send_message("initial request")
        event_service._conversation = conversation
        event_service._publish_state_update = AsyncMock()
        event_service._mark_running_acp_prompt_superseded = AsyncMock(
            return_value=(True, False)
        )
        event_service._run_semaphore = asyncio.Semaphore(1)
        event_service.interrupt = AsyncMock(side_effect=RuntimeError("teardown"))

        with pytest.raises(RuntimeError, match="teardown"):
            await event_service.send_message(
                Message(role="user", content=[TextContent(text="intervening")]),
                run=True,
            )
        assert event_service._run_session_pins == 0

    @pytest.mark.asyncio
    async def test_acp_supersede_mark_rechecks_current_prompt(
        self, event_service, tmp_path
    ):
        """Do not attach the supersede marker to a replacement ACP prompt."""
        agent = ACPAgent(acp_command=["echo", "test"])
        conversation = LocalConversation(
            agent=agent,
            workspace=str(tmp_path),
            max_iteration_per_run=4,
            stuck_detection=False,
        )
        conversation.send_message("initial request")
        conversation.send_message("replacement request")
        latest_user_message_id = conversation.state.last_user_message_id
        assert latest_user_message_id is not None
        conversation.state.execution_status = ConversationExecutionStatus.RUNNING
        conversation.state.agent_state = {
            **conversation.state.agent_state,
            ACP_INFLIGHT_PROMPT_USER_MESSAGE_ID: latest_user_message_id,
        }
        event_service._conversation = conversation
        release_run = asyncio.Event()
        event_service._run_task = asyncio.create_task(release_run.wait())

        try:
            (
                marked,
                active_prompt_has_latest,
            ) = await event_service._mark_running_acp_prompt_superseded()
        finally:
            release_run.set()
            await event_service._run_task
            event_service._run_task = None

        assert marked is False
        assert active_prompt_has_latest is True
        assert ACP_SUPERSEDE_INFLIGHT_PROMPT not in conversation.state.agent_state

    @pytest.mark.asyncio
    async def test_explicit_interrupt_clears_internal_acp_rerun_request(
        self, event_service
    ):
        """A later explicit stop should win over an earlier internal ACP rerun."""
        conversation = MagicMock()
        event_service._conversation = conversation
        event_service._publish_state_update = AsyncMock()
        event_service._rerun_requested = True
        event_service._acp_internal_rerun_requested = True

        await event_service.interrupt()

        conversation.interrupt.assert_called_once()
        assert event_service._rerun_requested is False
        assert event_service._acp_internal_rerun_requested is False

    @pytest.mark.asyncio
    async def test_internal_acp_rerun_does_not_override_explicit_interrupt(
        self, event_service
    ):
        """Explicit Stop/Pause should win while an internal ACP interrupt drains."""
        conversation = MagicMock()
        conversation.send_message = MagicMock()
        event_service._conversation = conversation
        event_service._mark_running_acp_prompt_superseded = AsyncMock(
            return_value=(True, False)
        )
        event_service.run = AsyncMock()

        async def interrupt_and_simulate_user_stop(internal_acp_rerun=False):
            assert internal_acp_rerun is True
            event_service._explicit_interrupt_generation += 1
            event_service._rerun_requested = False
            event_service._acp_internal_rerun_requested = False

        event_service.interrupt = interrupt_and_simulate_user_stop

        await event_service.send_message(Message(role="user", content=[]), run=True)

        event_service.run.assert_not_awaited()
        assert event_service._rerun_requested is False
        assert event_service._acp_internal_rerun_requested is False

    @pytest.mark.asyncio
    async def test_internal_acp_send_message_restart_rechecks_generation_in_run(
        self, event_service, tmp_path
    ):
        """A late explicit Stop/Pause should prevent direct ACP restart."""
        agent = ACPAgent(acp_command=["echo", "test"])
        conversation = LocalConversation(
            agent=agent,
            workspace=str(tmp_path),
            max_iteration_per_run=3,
            stuck_detection=False,
        )
        mock_arun = AsyncMock()
        event_service._conversation = conversation
        event_service._publish_state_update = AsyncMock()
        event_service._mark_running_acp_prompt_superseded = AsyncMock(
            return_value=(True, False)
        )
        event_service.interrupt = AsyncMock()

        async def status_with_late_explicit_interrupt():
            event_service._explicit_interrupt_generation += 1
            event_service._rerun_requested = False
            event_service._acp_internal_rerun_requested = False
            return ConversationExecutionStatus.PAUSED

        event_service._get_execution_status = status_with_late_explicit_interrupt

        with patch.object(conversation, "arun", mock_arun):
            await event_service.send_message(Message(role="user", content=[]), run=True)

        event_service.interrupt.assert_awaited_once_with(internal_acp_rerun=True)
        mock_arun.assert_not_awaited()
        assert event_service._run_task is None
        assert event_service._rerun_requested is False
        assert event_service._acp_internal_rerun_requested is False

    @pytest.mark.asyncio
    async def test_internal_acp_rerun_rechecks_explicit_interrupt_before_restart(
        self, event_service, tmp_path
    ):
        """Explicit Stop/Pause should win during final restart status checks."""
        agent = ACPAgent(acp_command=["echo", "test"])
        conversation = LocalConversation(
            agent=agent,
            workspace=str(tmp_path),
            max_iteration_per_run=3,
            stuck_detection=False,
        )
        mock_arun = AsyncMock()
        event_service._conversation = conversation
        event_service._publish_state_update = AsyncMock()
        event_service._rerun_requested = True
        event_service._acp_internal_rerun_requested = True

        status_calls = 0

        async def status_with_late_explicit_interrupt():
            nonlocal status_calls
            status_calls += 1
            if status_calls == 1:
                return ConversationExecutionStatus.IDLE
            event_service._explicit_interrupt_generation += 1
            event_service._rerun_requested = False
            event_service._acp_internal_rerun_requested = False
            return ConversationExecutionStatus.PAUSED

        event_service._get_execution_status = status_with_late_explicit_interrupt

        with patch.object(conversation, "arun", mock_arun):
            await event_service.run()
            assert event_service._run_task is not None
            await asyncio.wait_for(event_service._run_task, timeout=1.0)

        mock_arun.assert_awaited_once()
        assert status_calls == 2
        assert event_service._rerun_requested is False
        assert event_service._acp_internal_rerun_requested is False

    @pytest.mark.asyncio
    async def test_late_stop_during_run_lock_wait_drops_internal_acp_rerun(
        self, event_service, tmp_path
    ):
        """A stop that lands while run() waits on _run_lock must win, even when
        the old run task is still alive (its interrupt drain timed out)."""
        agent = ACPAgent(acp_command=["echo", "test"])
        conversation = LocalConversation(
            agent=agent,
            workspace=str(tmp_path),
            max_iteration_per_run=3,
            stuck_detection=False,
        )
        event_service._conversation = conversation
        event_service._publish_state_update = AsyncMock()
        event_service._mark_running_acp_prompt_superseded = AsyncMock(
            return_value=(True, False)
        )
        event_service.interrupt = AsyncMock()
        event_service._get_execution_status = AsyncMock(
            return_value=ConversationExecutionStatus.PAUSED
        )
        run_task = asyncio.create_task(asyncio.Event().wait())
        event_service._run_task = run_task
        await event_service._run_lock.acquire()
        try:
            send = asyncio.create_task(
                event_service.send_message(Message(role="user", content=[]), run=True)
            )
            for _ in range(200):
                if event_service.interrupt.await_count:
                    break
                await asyncio.sleep(0.01)
            event_service.interrupt.assert_awaited_once_with(internal_acp_rerun=True)
            for _ in range(5):
                await asyncio.sleep(0)

            event_service._explicit_interrupt_generation += 1
            event_service._rerun_requested = False
            event_service._acp_internal_rerun_requested = False
            event_service._run_lock.release()
            await asyncio.wait_for(send, timeout=2)
        finally:
            run_task.cancel()

        assert event_service._rerun_requested is False
        assert event_service._acp_internal_rerun_requested is False

    @pytest.mark.asyncio
    async def test_send_message_with_run_true_logs_exception(self, event_service):
        """Test that exceptions from conversation.run() are caught and logged."""
        # Mock conversation and its methods
        conversation = MagicMock()
        state = MagicMock()
        state.execution_status = ConversationExecutionStatus.IDLE
        state.__enter__ = MagicMock(return_value=state)
        state.__exit__ = MagicMock(return_value=None)
        conversation.state = state
        conversation._state = state
        conversation.send_message = MagicMock()
        conversation.run = MagicMock(side_effect=RuntimeError("Test error"))

        event_service._conversation = conversation
        event_service._publish_state_update = AsyncMock()
        message = Message(role="user", content=[])

        # Patch the logger to verify exception logging
        with patch("openhands.agent_server.event_service.logger") as mock_logger:
            # Call send_message with run=True
            await event_service.send_message(message, run=True)

            # Wait for the background task to complete
            assert event_service._run_task is not None
            await event_service._run_task

            # Verify the failure was logged with its traceback (logged by
            # run()'s _run_and_publish handler).
            mock_logger.error.assert_called_once()
            fmt, detail = mock_logger.error.call_args.args
            assert fmt == "Error during conversation run\n%s"
            assert detail.startswith("Traceback (most recent call last):")
            assert detail.endswith("RuntimeError: Test error")

        # Verify send_message was still called
        conversation.send_message.assert_called_once_with(message)

        # Verify run was called (and raised the exception)
        conversation.run.assert_called_once()

    @pytest.mark.asyncio
    async def test_run_error_log_has_no_exc_info(self, event_service):
        """A failed run's traceback is logged as plain text, never as exc_info:
        the default Rich console handler renders exc_info synchronously on the
        event loop, which stalled the server for seconds per failed run
        (issue #5633)."""
        conversation = MagicMock()
        state = MagicMock()
        state.execution_status = ConversationExecutionStatus.ERROR
        state.__enter__ = MagicMock(return_value=state)
        state.__exit__ = MagicMock(return_value=None)
        conversation.state = state
        conversation._state = state
        conversation.send_message = MagicMock()
        try:
            try:
                raise ConnectionRefusedError("connection refused")
            except ConnectionRefusedError as cause:
                raise RuntimeError("LLM call failed") from cause
        except RuntimeError as chained:
            conversation.run = MagicMock(side_effect=chained)

        event_service._conversation = conversation
        event_service._publish_state_update = AsyncMock()

        records: list[logging.LogRecord] = []

        class _Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        capture = _Capture(level=logging.DEBUG)
        service_logger = logging.getLogger("openhands.agent_server.event_service")
        service_logger.addHandler(capture)
        try:
            await event_service.send_message(Message(role="user", content=[]), run=True)
            assert event_service._run_task is not None
            await event_service._run_task
        finally:
            service_logger.removeHandler(capture)

        failures = [
            r
            for r in records
            if r.getMessage().startswith("Error during conversation run")
        ]
        assert len(failures) == 1
        record = failures[0]
        assert record.levelno == logging.ERROR
        assert record.exc_info is None
        message = record.getMessage()
        assert "ConnectionRefusedError: connection refused" in message
        assert message.endswith("RuntimeError: LLM call failed")

    @pytest.mark.asyncio
    async def test_run_exception_forces_error_status(self, event_service):
        """A run that raises before setting its own ERROR status (e.g. an ACP
        cold-start failure in init_state, which runs outside run()/arun()'s
        try-block) must be flipped to ERROR so the finally's state publish
        surfaces the failure instead of a stale IDLE/RUNNING status (issue
        #1024)."""
        conversation = MagicMock()
        state = _status_tracking_mock()
        # Status never advanced past IDLE because the failure happened in
        # _ensure_agent_ready() before the run loop set RUNNING.
        state.execution_status = ConversationExecutionStatus.IDLE
        state.__enter__ = MagicMock(return_value=state)
        state.__exit__ = MagicMock(return_value=None)
        conversation.state = state
        conversation._state = state
        conversation.send_message = MagicMock()
        conversation.run = MagicMock(side_effect=RuntimeError("init failed"))

        event_service._conversation = conversation
        event_service._publish_state_update = AsyncMock()

        await event_service.send_message(Message(role="user", content=[]), run=True)
        assert event_service._run_task is not None
        await event_service._run_task

        assert state.execution_status == ConversationExecutionStatus.ERROR
        # The final state update is still published after the flip.
        event_service._publish_state_update.assert_awaited()

    @pytest.mark.asyncio
    async def test_run_exception_preserves_existing_error_status(self, event_service):
        """When the run already set ERROR (the regular Agent path), the backstop
        is a no-op — it must not clobber a status the run already owns."""
        conversation = MagicMock()
        state = MagicMock()
        state.execution_status = ConversationExecutionStatus.ERROR
        state.__enter__ = MagicMock(return_value=state)
        state.__exit__ = MagicMock(return_value=None)
        conversation.state = state
        conversation._state = state
        conversation.send_message = MagicMock()
        conversation.run = MagicMock(side_effect=RuntimeError("boom"))

        event_service._conversation = conversation
        event_service._publish_state_update = AsyncMock()

        await event_service.send_message(Message(role="user", content=[]), run=True)
        assert event_service._run_task is not None
        await event_service._run_task

        assert state.execution_status == ConversationExecutionStatus.ERROR

    @pytest.mark.asyncio
    async def test_run_exception_emits_conversation_error_event(self, event_service):
        """A failure that escapes run()/arun()'s own emission must be surfaced
        by the backstop as a ConversationErrorEvent (issue #16686)."""
        conversation = MagicMock()
        state = _status_tracking_mock()
        state.execution_status = ConversationExecutionStatus.IDLE
        state.__enter__ = MagicMock(return_value=state)
        state.__exit__ = MagicMock(return_value=None)
        conversation.state = state
        conversation._state = state
        conversation.send_message = MagicMock()
        conversation._on_event = MagicMock()
        conversation.run = MagicMock(side_effect=RuntimeError("model does not exist"))

        event_service._conversation = conversation
        event_service._publish_state_update = AsyncMock()

        await event_service.send_message(Message(role="user", content=[]), run=True)
        assert event_service._run_task is not None
        await event_service._run_task

        # A single ConversationErrorEvent was emitted through _on_event, carrying
        # the exception type and message so the UI can render the detail.
        error_events = [
            call.args[0]
            for call in conversation._on_event.call_args_list
            if isinstance(call.args[0], ConversationErrorEvent)
        ]
        assert len(error_events) == 1
        assert error_events[0].code == "RuntimeError"
        assert error_events[0].detail == "model does not exist"
        assert error_events[0].source == "environment"
        assert state.execution_status == ConversationExecutionStatus.ERROR

    @pytest.mark.asyncio
    async def test_run_conversation_run_error_does_not_double_emit(self, event_service):
        """A ConversationRunError is already surfaced by run()/arun(), so the
        backstop must not emit a duplicate ConversationErrorEvent."""
        conversation = MagicMock()
        state = MagicMock()
        state.execution_status = ConversationExecutionStatus.ERROR
        state.__enter__ = MagicMock(return_value=state)
        state.__exit__ = MagicMock(return_value=None)
        conversation.state = state
        conversation._state = state
        conversation.send_message = MagicMock()
        conversation._on_event = MagicMock()
        conversation.run = MagicMock(
            side_effect=ConversationRunError(
                conversation_id=uuid4(),
                original_exception=RuntimeError("already surfaced"),
            )
        )

        event_service._conversation = conversation
        event_service._publish_state_update = AsyncMock()

        await event_service.send_message(Message(role="user", content=[]), run=True)
        assert event_service._run_task is not None
        await event_service._run_task

        error_events = [
            call.args[0]
            for call in conversation._on_event.call_args_list
            if isinstance(call.args[0], ConversationErrorEvent)
        ]
        assert error_events == []

    @pytest.mark.asyncio
    async def test_send_message_with_different_message_types(self, event_service):
        """Test send_message with different message types."""
        # Mock conversation
        conversation = MagicMock()
        conversation.send_message = MagicMock()
        conversation.run = MagicMock()

        event_service._conversation = conversation

        # Mock the event loop and executor
        with patch("asyncio.get_running_loop") as mock_get_loop:
            mock_loop = MagicMock()
            mock_get_loop.return_value = mock_loop
            # Create a side effect that returns a new coroutine each time
            mock_loop.run_in_executor.side_effect = lambda *args: self._mock_executor()

            # Test with user message (run=False to avoid state checking)
            user_message = Message(role="user", content=[])
            await event_service.send_message(user_message, run=False)
            mock_loop.run_in_executor.assert_any_call(
                None, conversation.send_message, user_message
            )

            # Test with assistant message
            assistant_message = Message(role="assistant", content=[])
            await event_service.send_message(assistant_message, run=False)
            mock_loop.run_in_executor.assert_any_call(
                None, conversation.send_message, assistant_message
            )

            # Test with system message
            system_message = Message(role="system", content=[])
            await event_service.send_message(system_message, run=False)
            mock_loop.run_in_executor.assert_any_call(
                None, conversation.send_message, system_message
            )

    @pytest.mark.asyncio
    async def test_load_plugin_delegates_to_conversation(self, event_service):
        """Runtime plugin loads are delegated through the executor."""
        conversation = MagicMock()
        conversation.load_plugin = MagicMock()
        event_service._conversation = conversation

        with patch("asyncio.get_running_loop") as mock_get_loop:
            mock_loop = MagicMock()
            mock_get_loop.return_value = mock_loop
            mock_loop.run_in_executor.side_effect = lambda *args: self._mock_executor()

            await event_service.load_plugin("plugin@team")

        mock_loop.run_in_executor.assert_called_once_with(
            None, conversation.load_plugin, "plugin@team"
        )

    @pytest.mark.asyncio
    async def test_load_plugin_inactive_service(self, event_service):
        """Runtime plugin loads require an active conversation."""
        event_service._conversation = None

        with pytest.raises(ServiceInactive):
            await event_service.load_plugin("plugin@team")


class TestEventServiceRespondToConfirmation:
    """Test cases for confirmation responses and rejection handling."""

    @pytest.mark.asyncio
    async def test_respond_to_confirmation_accept_calls_run(self, event_service):
        """Accepting confirmation should trigger run and not rejection."""
        event_service._conversation = MagicMock()
        event_service.run = AsyncMock()
        event_service.reject_pending_actions = AsyncMock()

        request = ConfirmationResponseRequest(accept=True, reason="ignored")

        await event_service.respond_to_confirmation(request)

        event_service.run.assert_awaited_once_with(approve_pending_actions=True)
        event_service.reject_pending_actions.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_respond_to_confirmation_rejects_actions(self, event_service):
        """Rejecting confirmation should call reject_pending_actions with reason."""
        event_service._conversation = MagicMock()
        event_service.run = AsyncMock()
        event_service.reject_pending_actions = AsyncMock()

        reason = "User rejected actions"
        request = ConfirmationResponseRequest(accept=False, reason=reason)

        await event_service.respond_to_confirmation(request)

        event_service.reject_pending_actions.assert_awaited_once_with(reason)
        event_service.run.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_reject_pending_actions_inactive_service(self, event_service):
        """Rejecting pending actions should fail when service is inactive."""
        event_service._conversation = None

        with pytest.raises(ServiceInactive):
            await event_service.reject_pending_actions("any reason")

    @pytest.mark.asyncio
    async def test_reject_pending_actions_invokes_conversation(self, event_service):
        """Rejecting pending actions should delegate to conversation via executor."""
        conversation = MagicMock()
        conversation.reject_pending_actions = MagicMock()
        event_service._conversation = conversation

        async def _mock_executor(*_args, **_kwargs):
            return None

        with patch("asyncio.get_running_loop") as mock_get_loop:
            mock_loop = MagicMock()
            mock_get_loop.return_value = mock_loop
            mock_loop.run_in_executor.return_value = _mock_executor()

            await event_service.reject_pending_actions("custom reason")

            mock_loop.run_in_executor.assert_called_once_with(
                None, conversation.decide_pending_actions, False, "custom reason"
            )


class TestEventServiceIsOpen:
    """Test cases for EventService.is_open method."""

    def test_is_open_when_conversation_is_none(self, event_service):
        """Test is_open returns False when _conversation is None."""
        event_service._conversation = None
        assert not event_service.is_open()

    def test_is_open_when_conversation_exists(self, event_service):
        """Test is_open returns True when _conversation exists."""
        conversation = MagicMock(spec=Conversation)
        event_service._conversation = conversation
        assert event_service.is_open()

    def test_is_open_when_conversation_is_falsy(self, event_service):
        """Test is_open returns False when _conversation is falsy."""
        # Test with various falsy values
        falsy_values = [None, False, 0, "", [], {}]

        for falsy_value in falsy_values:
            event_service._conversation = falsy_value
            assert not event_service.is_open(), f"Expected False for {falsy_value}"

    def test_is_open_when_conversation_is_truthy(self, event_service):
        """Test is_open returns True when _conversation is truthy."""
        # Test with various truthy values
        truthy_values = [
            MagicMock(spec=Conversation),
            "some_string",
            1,
            [1, 2, 3],
            {"key": "value"},
            True,
        ]

        for truthy_value in truthy_values:
            event_service._conversation = truthy_value
            assert event_service.is_open(), f"Expected True for {truthy_value}"


class TestEventServiceBodyFiltering:
    """Test cases for EventService body filtering functionality."""

    def test_event_matches_body_with_message_event(self, event_service):
        """Test _event_matches_body with MessageEvent containing text content."""
        from openhands.sdk.llm.message import TextContent

        # Create a MessageEvent with text content
        message = Message(role="user", content=[TextContent(text="Hello world")])
        event = MessageEvent(id="test", source="user", llm_message=message)

        # Test case-insensitive matching
        assert event_service._event_matches_body(event, "hello")
        assert event_service._event_matches_body(event, "WORLD")
        assert event_service._event_matches_body(event, "Hello world")
        assert event_service._event_matches_body(event, "llo wor")

        # Test non-matching
        assert not event_service._event_matches_body(event, "goodbye")
        assert not event_service._event_matches_body(event, "xyz")

    def test_event_matches_body_with_non_message_event(self, event_service):
        """Test _event_matches_body with non-MessageEvent (should return False)."""
        from openhands.sdk.event.user_action import PauseEvent

        # Create a non-MessageEvent
        event = PauseEvent(id="test")

        # Should always return False for non-MessageEvent
        assert not event_service._event_matches_body(event, "any text")
        assert not event_service._event_matches_body(event, "")

    def test_event_matches_body_with_empty_content(self, event_service):
        """Test _event_matches_body with MessageEvent containing empty content."""
        # Create a MessageEvent with empty content
        message = Message(role="user", content=[])
        event = MessageEvent(id="test", source="user", llm_message=message)

        # Should not match any non-empty text
        assert not event_service._event_matches_body(event, "any text")
        # Empty string should match empty content (empty string contains empty string)
        assert event_service._event_matches_body(event, "")

    @pytest.mark.asyncio
    async def test_search_events_with_body_filter_integration(self, event_service):
        """Test search_events with body filter using real MessageEvents."""
        from openhands.sdk.llm.message import TextContent

        # Create a conversation with MessageEvents containing different text
        conversation = MagicMock(spec=Conversation)
        state = MagicMock(spec=ConversationState)

        events = [
            MessageEvent(
                id="event1",
                source="user",
                llm_message=Message(
                    role="user", content=[TextContent(text="Hello world")]
                ),
            ),
            MessageEvent(
                id="event2",
                source="agent",
                llm_message=Message(
                    role="assistant", content=[TextContent(text="How can I help?")]
                ),
            ),
            MessageEvent(
                id="event3",
                source="user",
                llm_message=Message(
                    role="user", content=[TextContent(text="Create a Python script")]
                ),
            ),
        ]

        state.events = events
        state.__enter__ = MagicMock(return_value=state)
        state.__exit__ = MagicMock(return_value=None)
        conversation._state = state

        event_service._conversation = conversation

        # Test filtering by "hello" (should match event1)
        result = await event_service.search_events(body="hello")
        assert len(result.items) == 1
        assert result.items[0].id == "event1"

        # Test filtering by "python" (should match event3)
        result = await event_service.search_events(body="python")
        assert len(result.items) == 1
        assert result.items[0].id == "event3"

        # Test filtering by "help" (should match event2)
        result = await event_service.search_events(body="help")
        assert len(result.items) == 1
        assert result.items[0].id == "event2"

        # Test filtering by non-matching text
        result = await event_service.search_events(body="nonexistent")
        assert len(result.items) == 0

    @pytest.mark.asyncio
    async def test_count_events_with_body_filter_integration(self, event_service):
        """Test count_events with body filter using real MessageEvents."""
        from openhands.sdk.llm.message import TextContent

        # Create a conversation with MessageEvents containing different text
        conversation = MagicMock(spec=Conversation)
        state = MagicMock(spec=ConversationState)

        events = [
            MessageEvent(
                id="event1",
                source="user",
                llm_message=Message(
                    role="user", content=[TextContent(text="Hello world")]
                ),
            ),
            MessageEvent(
                id="event2",
                source="agent",
                llm_message=Message(
                    role="assistant", content=[TextContent(text="Hello there")]
                ),
            ),
            MessageEvent(
                id="event3",
                source="user",
                llm_message=Message(
                    role="user", content=[TextContent(text="Create a Python script")]
                ),
            ),
        ]

        state.events = events
        state.__enter__ = MagicMock(return_value=state)
        state.__exit__ = MagicMock(return_value=None)
        conversation._state = state

        event_service._conversation = conversation

        # Test counting by "hello" (should match 2 events)
        result = await event_service.count_events(body="hello")
        assert result == 2

        # Test counting by "python" (should match 1 event)
        result = await event_service.count_events(body="python")
        assert result == 1

        # Test counting by non-matching text
        result = await event_service.count_events(body="nonexistent")
        assert result == 0


class TestEventServiceRun:
    """Test cases for EventService.run method."""

    @pytest.mark.asyncio
    async def test_wait_for_run_completion_waits_for_task_finalization(
        self, event_service
    ):
        release_run = asyncio.Event()
        event_service._get_execution_status = AsyncMock(
            return_value=ConversationExecutionStatus.FINISHED
        )
        event_service._run_task = asyncio.create_task(release_run.wait())

        waiter = asyncio.create_task(event_service.wait_for_run_completion(timeout=1))
        await asyncio.sleep(0)

        assert not waiter.done()
        release_run.set()
        assert await waiter == ConversationExecutionStatus.FINISHED

    @pytest.mark.asyncio
    async def test_wait_for_run_completion_timeout_does_not_cancel_run(
        self, event_service
    ):
        release_run = asyncio.Event()
        run_task = asyncio.create_task(release_run.wait())
        event_service._run_task = run_task

        with pytest.raises(TimeoutError, match="Conversation run timed out"):
            await event_service.wait_for_run_completion(timeout=0.01)

        assert not run_task.done()
        release_run.set()
        await run_task

    @pytest.mark.asyncio
    async def test_run_inactive_service(self, event_service):
        """Test that run raises ValueError when conversation is not active."""
        event_service._conversation = None

        with pytest.raises(ServiceInactive):
            await event_service.run()

    @pytest.mark.asyncio
    async def test_run_already_running_by_status(self, event_service):
        """Test that run raises ValueError when conversation is already running."""
        conversation = MagicMock(spec=Conversation)
        state = MagicMock(spec=ConversationState)
        state.execution_status = ConversationExecutionStatus.RUNNING
        state.__enter__ = MagicMock(return_value=state)
        state.__exit__ = MagicMock(return_value=None)
        conversation._state = state

        event_service._conversation = conversation

        with pytest.raises(ValueError, match="conversation_already_running"):
            await event_service.run()

    @pytest.mark.asyncio
    async def test_run_already_running_by_task(self, event_service):
        """Test that run raises ValueError when there's an active run task."""
        conversation = MagicMock(spec=Conversation)
        state = MagicMock(spec=ConversationState)
        state.execution_status = ConversationExecutionStatus.IDLE
        state.__enter__ = MagicMock(return_value=state)
        state.__exit__ = MagicMock(return_value=None)
        conversation._state = state

        event_service._conversation = conversation

        # Create a mock task that is not done
        mock_task = MagicMock()
        mock_task.done.return_value = False
        event_service._run_task = mock_task

        with pytest.raises(ValueError, match="conversation_already_running"):
            await event_service.run()

    @pytest.mark.asyncio
    async def test_run_already_running_does_not_wait_for_state_lock(
        self, event_service
    ):
        """A live run holds the state lock for its whole step (e.g. a long tool
        call); run() must refuse at once instead of blocking behind it."""
        lock_released = threading.Event()
        state = MagicMock(spec=ConversationState)
        state.execution_status = ConversationExecutionStatus.RUNNING
        state.__enter__ = MagicMock(
            side_effect=lambda: (lock_released.wait(10), state)[1]
        )
        state.__exit__ = MagicMock(return_value=None)
        conversation = MagicMock(spec=Conversation)
        conversation._state = state
        event_service._conversation = conversation

        run_task = asyncio.create_task(asyncio.Event().wait())
        event_service._run_task = run_task
        try:
            with pytest.raises(ValueError, match="conversation_already_running"):
                await asyncio.wait_for(event_service.run(), timeout=2)
            state.__enter__.assert_not_called()
        finally:
            lock_released.set()
            run_task.cancel()

    @pytest.mark.asyncio
    async def test_run_starts_background_task(self, event_service):
        """Test that run starts a background task and returns immediately."""
        conversation = MagicMock(spec=Conversation)
        state = MagicMock(spec=ConversationState)
        state.execution_status = ConversationExecutionStatus.IDLE
        state.__enter__ = MagicMock(return_value=state)
        state.__exit__ = MagicMock(return_value=None)
        conversation._state = state
        conversation.run = MagicMock()

        event_service._conversation = conversation
        event_service._publish_state_update = AsyncMock()

        # Call run - should return immediately
        await event_service.run()

        # Verify a task was created
        assert event_service._run_task is not None

        # Wait for the background task to complete
        await event_service._run_task

        # Verify conversation.run was called
        conversation.run.assert_called_once()

        # Verify state update was published after run completed
        event_service._publish_state_update.assert_called()

    @pytest.mark.asyncio
    async def test_run_publishes_state_update_on_completion(self, event_service):
        """Test that run publishes state update after completion."""
        conversation = MagicMock(spec=Conversation)
        state = MagicMock(spec=ConversationState)
        state.execution_status = ConversationExecutionStatus.IDLE
        state.__enter__ = MagicMock(return_value=state)
        state.__exit__ = MagicMock(return_value=None)
        conversation._state = state
        conversation.run = MagicMock()

        event_service._conversation = conversation
        event_service._publish_state_update = AsyncMock()

        await event_service.run()
        await event_service._run_task  # Wait for completion

        # State update should be published after run completes
        event_service._publish_state_update.assert_called()

    @pytest.mark.asyncio
    async def test_run_publishes_state_update_on_error(self, event_service):
        """Test that run publishes state update even if run raises an error."""
        conversation = MagicMock(spec=Conversation)
        state = MagicMock(spec=ConversationState)
        state.execution_status = ConversationExecutionStatus.IDLE
        state.__enter__ = MagicMock(return_value=state)
        state.__exit__ = MagicMock(return_value=None)
        conversation._state = state
        conversation.run = MagicMock(side_effect=RuntimeError("Test error"))

        event_service._conversation = conversation
        event_service._publish_state_update = AsyncMock()

        await event_service.run()

        # Wait for the background task to complete (it will raise but be caught)
        try:
            await event_service._run_task
        except RuntimeError:
            pass  # Expected

        # State update should still be published (in finally block)
        event_service._publish_state_update.assert_called()

    @pytest.mark.asyncio
    async def test_run_heartbeat_survives_cancellation_of_legacy_thread_pool_worker(
        self, event_service, monkeypatch
    ):
        """EventService.run()'s legacy (non-native-async) thread-pool path
        (#5384 / #7105 follow-up, PR review comment
        https://github.com/OpenHands/software-agent-sdk/pull/7105#pullrequestreview-6042227819):

        A ``has_native_arun=False`` conversation runs its blocking ``run()``
        in a real ``ThreadPoolExecutor`` thread, awaited via
        ``asyncio.shield``. Cancelling the ``_run_task`` (the asyncio waiter)
        raises ``CancelledError`` inside ``_run_and_publish()`` while that
        real thread keeps executing -- ``asyncio.shield`` only protects the
        inner future from the cancellation, not the other way around.

        This reproduces, at the ``EventService.run()`` level (this file's
        existing sync-only ``event_service``/``sample_agent`` fixtures, no
        real LLM or ConversationService), the two specific gaps a leaked or
        premature heartbeat stop would reintroduce:
          1. the heartbeat must keep pulsing *through* that cancellation,
             because the real worker thread is still doing real work; and
          2. once the worker genuinely finishes, the heartbeat must actually
             stop so idle_time resumes climbing (no leaked background task).
        """
        monkeypatch.setattr(event_service_module, "ACTIVITY_SIGNAL_INTERVAL", 0.05)
        last_event_time_before_test = sdr._last_event_time

        entered = threading.Event()
        gate = threading.Event()

        def blocking_run() -> None:
            entered.set()
            gate.wait(timeout=10.0)

        conversation = MagicMock(spec=Conversation)
        state = MagicMock(spec=ConversationState)
        state.execution_status = ConversationExecutionStatus.IDLE
        state.__enter__ = MagicMock(return_value=state)
        state.__exit__ = MagicMock(return_value=None)
        conversation._state = state
        conversation.run = blocking_run

        event_service._conversation = conversation
        event_service._publish_state_update = AsyncMock()

        try:
            await event_service.run()
            run_task = event_service._run_task
            assert run_task is not None

            started = await asyncio.to_thread(entered.wait, 5.0)
            assert started, "thread-pool worker never started"

            # Cancel the asyncio waiter while the real worker thread is still
            # blocked on the gate -- this is the scenario the thread-pool
            # done-callback (not the coroutine's own cancellation) must cover.
            run_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await run_task

            # The worker is still genuinely running: confirm the heartbeat
            # kept refreshing idle_time past the 1-second truncation boundary
            # instead of stopping the moment the asyncio side gave up. One
            # reset here, then a single sleep past that boundary: if nothing
            # pulses in between, idle_time reads >= 1; if the heartbeat is
            # still pulsing every 0.05s, it never leaves 0. (A second manual
            # reset mid-window would mask a heartbeat that already stopped,
            # since idle_time truncates to whole seconds.)
            sdr.update_last_execution_time()
            await asyncio.sleep(1.5)
            still_pulsing_idle_time = sdr.build_server_info().idle_time
            assert still_pulsing_idle_time == 0, (
                f"idle_time={still_pulsing_idle_time}s grew after the run's "
                f"asyncio waiter was cancelled while its real thread-pool "
                f"worker was still executing -- the heartbeat stopped too "
                f"early instead of pulsing until the worker actually finished."
            )

            # Release the real worker thread and wait on the heartbeat task
            # itself (bounded) rather than a fixed scheduling sleep, so the
            # done-callback chain it depends on has actually run. Plain
            # asyncio.wait(), not wait_for(): wait_for() cancels the task on
            # timeout, which would quietly "fix" a leaked heartbeat here
            # instead of letting the assertion below catch it.
            gate.set()
            heartbeat_task = event_service._run_heartbeat_task
            if heartbeat_task is not None:
                await asyncio.wait({heartbeat_task}, timeout=2.0)

            # With nothing left running, idle_time must resume climbing: a
            # leaked heartbeat task would keep idle_time pinned below the
            # budget here, which is exactly what would make this fail.
            sdr.update_last_execution_time()
            await asyncio.sleep(1.2)
            recovered_idle_time = sdr.build_server_info().idle_time
            assert recovered_idle_time >= 1, (
                f"idle_time={recovered_idle_time}s stayed at 0 a full second "
                f"after the thread-pool worker genuinely finished -- the "
                f"run-level heartbeat task leaked past completion instead of "
                f"stopping."
            )
        finally:
            # Always unblock the real worker thread and settle/cancel a
            # still-pending run or heartbeat task, even on an early
            # assertion failure above -- without letting cleanup itself
            # raise and mask that original failure.
            gate.set()
            run_task = event_service._run_task
            if run_task is not None and not run_task.done():
                run_task.cancel()
            with contextlib.suppress(Exception, asyncio.CancelledError):
                if run_task is not None:
                    await asyncio.wait_for(run_task, timeout=2.0)
            heartbeat_task = event_service._run_heartbeat_task
            if heartbeat_task is not None and not heartbeat_task.done():
                heartbeat_task.cancel()
            with contextlib.suppress(Exception, asyncio.CancelledError):
                if heartbeat_task is not None:
                    await asyncio.wait_for(heartbeat_task, timeout=2.0)
            sdr._last_event_time = last_event_time_before_test


class _PausingWriter:
    """Text file handle that runs ``pause`` halfway through each write.

    The first half is flushed to disk before ``pause`` runs, so ``pause`` sees
    the file as a concurrent reader would in the middle of the write.
    """

    def __init__(self, handle, pause):
        self._handle = handle
        self._pause = pause

    def __enter__(self):
        self._handle.__enter__()
        return self

    def __exit__(self, *exc_info):
        return self._handle.__exit__(*exc_info)

    def write(self, data):
        half = len(data) // 2
        written = self._handle.write(data[:half])
        self._handle.flush()
        self._pause()
        return written + self._handle.write(data[half:])

    def __getattr__(self, name):
        return getattr(self._handle, name)


def _pause_text_writes_halfway(monkeypatch, pause) -> None:
    """Run ``pause`` halfway through every text-mode write (``mode="w"``)."""
    original_open = io.open

    def open_(file, mode="r", *args, **kwargs):
        handle = original_open(file, mode, *args, **kwargs)
        return _PausingWriter(handle, pause) if mode == "w" else handle

    monkeypatch.setattr(io, "open", open_)


class TestEventServiceSaveMeta:
    """Test cases for EventService.save_meta method."""

    @pytest.mark.asyncio
    async def test_save_meta_preserves_updated_at(self, event_service, tmp_path):
        """Test that save_meta does not modify updated_at.

        On server restart every conversation's save_meta is called.  Before the
        fix, save_meta stamped updated_at = utc_now(), so all conversations
        appeared to have been updated at restart time.
        """
        original_updated_at = datetime(2025, 1, 1, 12, 30, 0, tzinfo=UTC)
        event_service.stored.updated_at = original_updated_at
        event_service.conversations_dir = tmp_path
        conv_dir = tmp_path / event_service.stored.id.hex
        conv_dir.mkdir(parents=True, exist_ok=True)

        await event_service.save_meta()

        # In-memory value must be unchanged
        assert event_service.stored.updated_at == original_updated_at

        # Persisted value must also match
        meta_file = conv_dir / "meta.json"
        loaded = StoredConversation.model_validate_json(meta_file.read_text())
        assert loaded.updated_at == original_updated_at

    @pytest.mark.asyncio
    async def test_save_meta_round_trips_title_prompt(self, event_service, tmp_path):
        event_service.stored.prompt = (
            "Create a concise title for {conversation_content}."
        )
        event_service.conversations_dir = tmp_path
        conv_dir = tmp_path / event_service.stored.id.hex
        conv_dir.mkdir(parents=True, exist_ok=True)

        await event_service.save_meta()

        meta_file = conv_dir / "meta.json"
        loaded = StoredConversation.model_validate_json(meta_file.read_text())
        assert loaded.prompt == ("Create a concise title for {conversation_content}.")

    @pytest.mark.asyncio
    async def test_save_meta_round_trips_agent_definition_mcp_secrets(
        self, sample_stored_conversation, tmp_path
    ):
        cipher = Cipher("stored-conversation-mcp-secret")
        sample_stored_conversation.agent_definitions = [
            AgentDefinition(
                name="web-researcher",
                mcp_config=coerce_mcp_config(
                    {
                        "tavily": {
                            "command": "npx",
                            "args": ["-y", "tavily-mcp@0.2.1"],
                            "env": {"TAVILY_API_KEY": "${TAVILY_API_KEY}"},
                        }
                    }
                ),
            )
        ]
        service = EventService(
            stored=sample_stored_conversation,
            conversations_dir=tmp_path,
            cipher=cipher,
        )
        service.conversation_dir.mkdir(parents=True)

        await service.save_meta()

        payload = (service.conversation_dir / "meta.json").read_text()
        assert "${TAVILY_API_KEY}" not in payload
        loaded = StoredConversation.model_validate_json(
            payload,
            context={"cipher": cipher},
        )
        assert loaded.agent_definitions[0].mcp_config is not None
        env = loaded.agent_definitions[0].mcp_config["tavily"].env
        assert env is not None
        assert env["TAVILY_API_KEY"].get_secret_value() == "${TAVILY_API_KEY}"

    @pytest.mark.asyncio
    async def test_save_meta_never_exposes_a_partial_meta_json(
        self, event_service, tmp_path, monkeypatch
    ):
        """A reader of meta.json during a save sees the previous complete file."""
        event_service.conversations_dir = tmp_path
        event_service.conversation_dir.mkdir()
        meta_file = event_service.conversation_dir / "meta.json"
        await event_service.save_meta()
        previous = meta_file.read_bytes()
        seen_mid_save: list[bytes] = []
        _pause_text_writes_halfway(
            monkeypatch, lambda: seen_mid_save.append(meta_file.read_bytes())
        )

        event_service.stored.title = "renamed"
        await event_service.save_meta()

        assert seen_mid_save == [previous]
        saved = StoredConversation.model_validate_json(meta_file.read_text())
        assert saved.title == "renamed"

    @pytest.mark.asyncio
    async def test_trajectory_zip_built_during_save_meta_has_no_partial_meta_json(
        self, sample_stored_conversation, tmp_path, monkeypatch
    ):
        """A trajectory zip built mid-save holds a complete, redacted meta.json.

        Partial JSON does not parse, so the zip cannot redact it, and the
        encrypted secrets in it would be archived as they are.
        """
        sample_stored_conversation.secrets = {
            "GITHUB_TOKEN": StaticSecret(value=SecretStr("ghp_zip_during_save"))
        }
        service = EventService(
            stored=sample_stored_conversation,
            conversations_dir=tmp_path,
            cipher=Cipher("trajectory-zip-during-save-meta"),
        )
        service.conversation_dir.mkdir()
        await service.save_meta()
        meta_file = service.conversation_dir / "meta.json"
        assert FERNET_TOKEN_PREFIX in meta_file.read_text()
        archive_path = tmp_path / "trajectory.zip"
        _pause_text_writes_halfway(
            monkeypatch,
            lambda: _create_zip_from_directory(service.conversation_dir, archive_path),
        )

        service.stored.title = "renamed"
        await service.save_meta()

        with zipfile.ZipFile(archive_path) as archive:
            members = {name: archive.read(name) for name in archive.namelist()}
        assert not [
            name
            for name, data in members.items()
            if FERNET_TOKEN_PREFIX.encode() in data
        ]
        meta = json.loads(members[f"{service.stored.id.hex}/meta.json"])
        assert meta["secrets"]["GITHUB_TOKEN"]["value"] == REDACTED_SECRET_VALUE

    @pytest.mark.asyncio
    async def test_switch_acp_model_persists_via_conversation(self, tmp_path):
        """switch_acp_model delegates to the SDK conversation, which persists the
        new model to base_state.json (the single source of truth).

        meta.json no longer carries the agent, so the event service must NOT
        mirror the switch there. The SDK ``LocalConversation.switch_acp_model``
        sets ``state.agent`` to an agent carrying the new ``acp_model``, which the
        autosave path writes to base_state.json; on resume the agent is rebuilt
        from base_state.
        """
        stored = StoredConversation(
            id=uuid4(),
            workspace=LocalWorkspace(working_dir=str(tmp_path)),
            confirmation_policy=NeverConfirm(),
            initial_message=None,
            metrics=None,
        )
        service = EventService(stored=stored, conversations_dir=tmp_path)
        conv_dir = tmp_path / stored.id.hex
        conv_dir.mkdir(parents=True, exist_ok=True)

        # Write a meta.json up front so the assertion below proves the switch
        # does not overwrite an *existing* meta.json with an agent mirror, rather
        # than trivially passing because meta.json was never created.
        await service.save_meta()
        meta_file = conv_dir / "meta.json"
        assert meta_file.exists()
        assert "agent" not in json.loads(meta_file.read_text())

        # Stand in for a live conversation; the protocol-level switch and the
        # base_state persistence are covered by the SDK's own tests — here we
        # only assert delegation and that meta.json is not written with an agent.
        service._conversation = MagicMock()

        await service.switch_acp_model("new-model")

        # Live switch is delegated to the SDK conversation (which persists to
        # base_state.json).
        service._conversation.switch_acp_model.assert_called_once_with("new-model")
        # StoredConversation no longer carries the agent at all.
        assert not hasattr(service.stored, "agent")
        # meta.json still exists and was never given an agent mirror.
        assert meta_file.exists()
        assert "agent" not in json.loads(meta_file.read_text())

    @pytest.mark.asyncio
    async def test_switch_acp_model_inactive_service_raises_service_inactive(
        self, tmp_path
    ):
        """An inactive service (no live conversation) raises ServiceInactive,
        like the other event-service methods, which the router maps to 400.
        It is no longer a RuntimeError: the SDK now defers (rather than
        rejects) a switch before the first run(), so the only failure mode
        here is a closed/never-started service.
        """

        stored = StoredConversation(
            id=uuid4(),
            workspace=LocalWorkspace(working_dir=str(tmp_path)),
            confirmation_policy=NeverConfirm(),
            initial_message=None,
            metrics=None,
        )
        service = EventService(stored=stored, conversations_dir=tmp_path)
        # _conversation defaults to None (service not started).
        assert service._conversation is None

        with pytest.raises(ServiceInactive):
            await service.switch_acp_model("new-model")


class TestEventServiceStartWithRunningStatus:
    """Test cases for EventService.start handling of RUNNING execution status."""

    @pytest.mark.asyncio
    async def test_start_sets_error_status_when_running_from_disk(
        self, event_service, tmp_path
    ):
        """Test that start() sets ERROR status and adds AgentErrorEvent.

        When a conversation is loaded from disk with RUNNING status, it indicates
        the process crashed or was terminated unexpectedly. The EventService should:
        1. Set execution_status to ERROR
        2. Add an AgentErrorEvent for each interrupted action
        """
        from openhands.sdk.event import AgentErrorEvent
        from openhands.sdk.event.llm_convertible import ActionEvent
        from openhands.sdk.llm import MessageToolCall, TextContent
        from openhands.tools.terminal import TerminalAction

        # Setup paths
        event_service.conversations_dir = tmp_path
        conv_dir = tmp_path / event_service.stored.id.hex
        conv_dir.mkdir(parents=True, exist_ok=True)

        # Update workspace to use a valid temp directory
        event_service.stored.workspace = LocalWorkspace(working_dir=str(tmp_path))

        with patch(
            "openhands.agent_server.event_service.LocalConversation"
        ) as MockConversation:
            mock_conv = MagicMock()
            mock_state = _status_tracking_mock()
            mock_agent = MagicMock()

            # Create an unmatched action event (action without observation)
            unmatched_action = ActionEvent(
                source="agent",
                thought=[TextContent(text="I need to run ls command")],
                action=TerminalAction(command="ls"),
                tool_name="terminal",
                tool_call_id="call_1",
                tool_call=MessageToolCall(
                    id="call_1",
                    name="terminal",
                    arguments='{"command": "ls"}',
                    origin="completion",
                ),
                llm_response_id="response_1",
            )

            # Set up mock state with RUNNING status and the unmatched action
            mock_state.execution_status = ConversationExecutionStatus.RUNNING
            mock_state.events = EventLog(InMemoryFileStore())
            mock_state.events.append(unmatched_action)
            mock_state.stats = MagicMock()

            # Setup mock agent
            mock_agent.get_all_llms.return_value = []

            mock_conv._state = mock_state
            mock_conv.state = mock_state
            mock_conv.agent = mock_agent
            mock_conv._on_event = MagicMock()
            MockConversation.return_value = mock_conv

            # Call start
            await event_service.start()

            # Verify execution_status was changed to ERROR
            assert mock_state.execution_status == ConversationExecutionStatus.ERROR

            # Verify AgentErrorEvent was added via _on_event
            mock_conv._on_event.assert_called()
            call_args = mock_conv._on_event.call_args_list

            # Find the AgentErrorEvent call
            error_event_calls = [
                call for call in call_args if isinstance(call[0][0], AgentErrorEvent)
            ]
            assert len(error_event_calls) == 1

            error_event = error_event_calls[0][0][0]
            assert error_event.tool_name == "terminal"
            assert error_event.tool_call_id == "call_1"
            assert "restart occurred" in error_event.error
            assert "fatal memory error" in error_event.error

    @pytest.mark.asyncio
    async def test_start_does_not_add_error_event_when_no_unmatched_actions(
        self, event_service, tmp_path
    ):
        """Test that start() doesn't add AgentErrorEvent without unmatched actions.

        Even if execution_status is RUNNING, if there are no unmatched actions,
        no AgentErrorEvent should be added.
        """
        from openhands.sdk.event import AgentErrorEvent

        # Setup paths
        event_service.conversations_dir = tmp_path
        conv_dir = tmp_path / event_service.stored.id.hex
        conv_dir.mkdir(parents=True, exist_ok=True)

        # Update workspace to use a valid temp directory
        event_service.stored.workspace = LocalWorkspace(working_dir=str(tmp_path))

        with patch(
            "openhands.agent_server.event_service.LocalConversation"
        ) as MockConversation:
            mock_conv = MagicMock()
            mock_state = _status_tracking_mock()
            mock_agent = MagicMock()

            # Set up mock state with RUNNING status but no events (no unmatched actions)
            mock_state.execution_status = ConversationExecutionStatus.RUNNING
            mock_state.events = []
            mock_state.stats = MagicMock()

            # Setup mock agent
            mock_agent.get_all_llms.return_value = []

            mock_conv._state = mock_state
            mock_conv.state = mock_state
            mock_conv.agent = mock_agent
            mock_conv._on_event = MagicMock()
            MockConversation.return_value = mock_conv

            # Call start
            await event_service.start()

            # Verify execution_status was changed to ERROR
            assert mock_state.execution_status == ConversationExecutionStatus.ERROR

            # Verify _on_event was NOT called with AgentErrorEvent
            error_event_calls = [
                call
                for call in mock_conv._on_event.call_args_list
                if isinstance(call[0][0], AgentErrorEvent)
            ]
            assert len(error_event_calls) == 0

    @pytest.mark.asyncio
    async def test_start_does_nothing_when_status_not_running(
        self, event_service, tmp_path
    ):
        """Test that start() doesn't modify execution_status when it's not RUNNING."""
        from openhands.sdk.event import AgentErrorEvent

        # Setup paths
        event_service.conversations_dir = tmp_path
        conv_dir = tmp_path / event_service.stored.id.hex
        conv_dir.mkdir(parents=True, exist_ok=True)

        # Update workspace to use a valid temp directory
        event_service.stored.workspace = LocalWorkspace(working_dir=str(tmp_path))

        with patch(
            "openhands.agent_server.event_service.LocalConversation"
        ) as MockConversation:
            mock_conv = MagicMock()
            mock_state = MagicMock()
            mock_agent = MagicMock()

            # Set up mock state with IDLE status
            mock_state.execution_status = ConversationExecutionStatus.IDLE
            mock_state.events = []
            mock_state.stats = MagicMock()

            # Setup mock agent
            mock_agent.get_all_llms.return_value = []

            mock_conv._state = mock_state
            mock_conv.state = mock_state
            mock_conv.agent = mock_agent
            mock_conv._on_event = MagicMock()
            MockConversation.return_value = mock_conv

            # Call start
            await event_service.start()

            # Verify execution_status remains IDLE
            assert mock_state.execution_status == ConversationExecutionStatus.IDLE

            # Verify _on_event was NOT called with AgentErrorEvent
            error_event_calls = [
                call
                for call in mock_conv._on_event.call_args_list
                if isinstance(call[0][0], AgentErrorEvent)
            ]
            assert len(error_event_calls) == 0

    @pytest.mark.asyncio
    async def test_start_skips_error_event_when_observation_already_exists(
        self, event_service, tmp_path
    ):
        """Don't synthesize AgentErrorEvent if the loaded state already carries an
        ObservationBaseEvent for the unmatched action's tool_call_id.

        Reproduces the gap get_unmatched_actions misses: an ObservationEvent that
        matches by tool_call_id but not by action_id (e.g. action_id rewritten on
        replay) — without this guard we'd emit a duplicate observation-like event.
        """
        event_service.conversations_dir = tmp_path
        conv_dir = tmp_path / event_service.stored.id.hex
        conv_dir.mkdir(parents=True, exist_ok=True)
        event_service.stored.workspace = LocalWorkspace(working_dir=str(tmp_path))

        with patch(
            "openhands.agent_server.event_service.LocalConversation"
        ) as MockConversation:
            mock_conv = MagicMock()
            mock_state = _status_tracking_mock()
            mock_agent = MagicMock()

            unmatched_action = ActionEvent(
                source="agent",
                thought=[TextContent(text="run ls")],
                action=TerminalAction(command="ls"),
                tool_name="terminal",
                tool_call_id="call_1",
                tool_call=MessageToolCall(
                    id="call_1",
                    name="terminal",
                    arguments='{"command": "ls"}',
                    origin="completion",
                ),
                llm_response_id="response_1",
            )
            # Observation matches by tool_call_id but with a different action_id,
            # so get_unmatched_actions still reports the action as unmatched.
            stale_observation = ObservationEvent(
                observation=TerminalObservation.from_text(
                    "done", command="ls", exit_code=0
                ),
                action_id="some_other_action_id",
                tool_name="terminal",
                tool_call_id="call_1",
            )

            mock_state.execution_status = ConversationExecutionStatus.RUNNING
            mock_state.events = EventLog(InMemoryFileStore())
            mock_state.events.append(unmatched_action)
            mock_state.events.append(stale_observation)
            mock_state.stats = MagicMock()

            mock_agent.get_all_llms.return_value = []
            mock_conv._state = mock_state
            mock_conv.state = mock_state
            mock_conv.agent = mock_agent
            mock_conv._on_event = MagicMock()
            MockConversation.return_value = mock_conv

            await event_service.start()

            assert mock_state.execution_status == ConversationExecutionStatus.ERROR
            error_event_calls = [
                call
                for call in mock_conv._on_event.call_args_list
                if isinstance(call[0][0], AgentErrorEvent)
            ]
            assert len(error_event_calls) == 0

    @pytest.mark.skipif(not shutil.which("git"), reason="git executable not found")
    @pytest.mark.asyncio
    async def test_start_initializes_workspace_as_git_repo(
        self, event_service, tmp_path
    ):
        """A fresh workspace dir should be `git init`-ed during start().

        Without this, /api/git/changes 500s on non-repo workspaces and
        agent-created files never appear in the Changes tab.
        """
        # Arrange
        event_service.conversations_dir = tmp_path
        conv_dir = tmp_path / event_service.stored.id.hex
        conv_dir.mkdir(parents=True, exist_ok=True)
        workspace_dir = tmp_path / "fresh_workspace"
        event_service.stored.workspace = LocalWorkspace(working_dir=str(workspace_dir))

        with patch(
            "openhands.agent_server.event_service.LocalConversation"
        ) as MockConversation:
            mock_conv = MagicMock()
            mock_state = MagicMock()
            mock_agent = MagicMock()
            mock_state.execution_status = ConversationExecutionStatus.IDLE
            mock_state.events = []
            mock_state.stats = MagicMock()
            mock_agent.get_all_llms.return_value = []
            mock_conv._state = mock_state
            mock_conv.state = mock_state
            mock_conv.agent = mock_agent
            mock_conv._on_event = MagicMock()
            MockConversation.return_value = mock_conv

            # Act
            await event_service.start()

        # Assert
        assert (workspace_dir / ".git").exists()

    @pytest.mark.skipif(not shutil.which("git"), reason="git executable not found")
    @pytest.mark.asyncio
    async def test_start_is_idempotent_for_already_initialized_repo(
        self, event_service, tmp_path
    ):
        """Resuming a conversation on an existing repo must not re-init it.

        Guards against accidental double-init that could clobber refs/HEAD
        on a workspace the user already has commits in.
        """
        # Arrange — pre-initialize the workspace dir as a git repo and
        # capture the .git directory's identity so we can detect re-init.
        event_service.conversations_dir = tmp_path
        conv_dir = tmp_path / event_service.stored.id.hex
        conv_dir.mkdir(parents=True, exist_ok=True)
        workspace_dir = tmp_path / "existing_repo"
        workspace_dir.mkdir(parents=True, exist_ok=True)
        from openhands.sdk.git.utils import run_git_command

        run_git_command(["git", "init"], workspace_dir)
        marker = workspace_dir / ".git" / "_idempotency_marker"
        marker.write_text("preexisting")

        event_service.stored.workspace = LocalWorkspace(working_dir=str(workspace_dir))

        with patch(
            "openhands.agent_server.event_service.LocalConversation"
        ) as MockConversation:
            mock_conv = MagicMock()
            mock_state = MagicMock()
            mock_agent = MagicMock()
            mock_state.execution_status = ConversationExecutionStatus.IDLE
            mock_state.events = []
            mock_state.stats = MagicMock()
            mock_agent.get_all_llms.return_value = []
            mock_conv._state = mock_state
            mock_conv.state = mock_state
            mock_conv.agent = mock_agent
            mock_conv._on_event = MagicMock()
            MockConversation.return_value = mock_conv

            # Act
            await event_service.start()

        # Assert — repo still present and our marker survived (no re-init).
        assert (workspace_dir / ".git").exists()
        assert marker.exists()
        assert marker.read_text() == "preexisting"


class TestEventServiceConcurrentSubscriptions:
    """Test cases for concurrent subscription handling without deadlocks.

    These tests verify that the fix for moving async operations outside the
    FIFOLock context prevents deadlocks when multiple subscribers are active
    or when subscribers are slow.
    """

    @pytest.fixture
    def mock_conversation_with_real_lock(self):
        """Create a mock conversation with a real FIFOLock for testing concurrency."""
        conversation = MagicMock(spec=Conversation)
        state = MagicMock(spec=ConversationState)

        # Use a real FIFOLock to test actual locking behavior
        real_lock = FIFOLock()
        state._lock = real_lock
        state.__enter__ = lambda self: (real_lock.acquire(), self)[1]
        state.__exit__ = lambda self, *args: real_lock.release()

        # Set up minimal state attributes needed for ConversationStateUpdateEvent
        state.events = []
        state.execution_status = ConversationExecutionStatus.IDLE
        state.model_dump = MagicMock(
            return_value={
                "execution_status": "idle",
                "events": [],
            }
        )

        conversation._state = state
        return conversation

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "wait_on_state_lock",
        [
            pytest.param(
                lambda service: service._get_execution_status(), id="execution-status"
            ),
            pytest.param(
                lambda service: service.subscribe_to_events(AsyncMock()),
                id="websocket-subscribe",
            ),
        ],
    )
    async def test_state_lock_waiters_leave_default_executor_free(
        self, event_service, mock_conversation_with_real_lock, wait_on_state_lock
    ):
        """A run holds the state lock across whole tool steps. Requests waiting
        on it must not park default-executor threads: lock-free work (event
        reads of every conversation, tool calls) needs that pool."""
        loop = asyncio.get_running_loop()
        loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
        event_service._conversation = mock_conversation_with_real_lock
        event_service._state_executor = ThreadPoolExecutor(max_workers=2)
        lock = mock_conversation_with_real_lock._state._lock
        held, release = threading.Event(), threading.Event()

        def hold_lock():
            with lock:
                held.set()
                release.wait()

        holder = threading.Thread(target=hold_lock)
        holder.start()
        held.wait()
        waiter = asyncio.create_task(wait_on_state_lock(event_service))
        try:
            await asyncio.sleep(0.05)
            free = await asyncio.wait_for(
                loop.run_in_executor(None, lambda: "free"), timeout=2
            )
            assert free == "free"
        finally:
            release.set()
            holder.join()
        await asyncio.wait_for(waiter, timeout=2)
        event_service._state_executor.shutdown()

    @pytest.mark.asyncio
    async def test_initial_state_leaves_out_skill_bodies(
        self, event_service, mock_conversation_with_real_lock
    ):
        state = mock_conversation_with_real_lock._state
        state.model_dump.return_value = {
            "execution_status": "idle",
            "agent": {
                "llm": {"model": "gpt-4o-mini"},
                "agent_context": {
                    "skills": [{"name": "big", "content": "x" * 100_000}],
                    "system_message_suffix": "kept",
                },
            },
        }
        event_service._conversation = mock_conversation_with_real_lock
        received: list[Event] = []

        class Recorder(Subscriber[Event]):
            async def __call__(self, event: Event):
                received.append(event)

        await event_service.subscribe_to_events(Recorder())

        snapshot = cast(ConversationStateUpdateEvent, received[0])
        assert snapshot.key == "full_state"
        assert snapshot.value["agent"]["agent_context"] == {
            "skills": [],
            "system_message_suffix": "kept",
        }
        assert snapshot.value["agent"]["llm"] == {"model": "gpt-4o-mini"}
        assert snapshot.value["execution_status"] == "idle"

    @pytest.mark.asyncio
    async def test_agent_update_leaves_out_skill_bodies(self, event_service):
        agent = _sample_agent().model_copy(
            update={
                "agent_context": AgentContext(
                    skills=[Skill(name="big", content="x" * 100_000)],
                    system_message_suffix="kept",
                )
            }
        )
        received: list[Event] = []

        class Recorder(Subscriber[Event]):
            async def __call__(self, event: Event):
                received.append(event)

        event_service._pub_sub.subscribe(Recorder())
        update = ConversationStateUpdateEvent(key="agent", value=agent)
        await event_service._publish_to_subscribers(update)

        sent = cast(ConversationStateUpdateEvent, received[0])
        assert sent.value["agent_context"]["skills"] == []
        assert sent.value["agent_context"]["system_message_suffix"] == "kept"
        assert len(update.value.agent_context.skills) == 1

    @pytest.mark.asyncio
    async def test_concurrent_subscriptions_no_deadlock(
        self, event_service, mock_conversation_with_real_lock
    ):
        """Test that multiple concurrent subscriptions don't cause deadlocks.

        This test creates multiple subscribers that are subscribed concurrently
        and verifies that all subscriptions complete without hanging.
        """
        event_service._conversation = mock_conversation_with_real_lock
        received_events: list[list[Event]] = [[] for _ in range(3)]

        class TestSubscriber(Subscriber[Event]):
            def __init__(self, index: int):
                self.index = index

            async def __call__(self, event: Event):
                received_events[self.index].append(event)

        # Subscribe multiple subscribers concurrently
        subscribers = [TestSubscriber(i) for i in range(3)]

        # Use asyncio.wait_for to detect deadlocks with a timeout
        async def subscribe_all():
            tasks = [event_service.subscribe_to_events(sub) for sub in subscribers]
            return await asyncio.gather(*tasks)

        # This should complete within 2 seconds if there's no deadlock
        subscriber_ids = await asyncio.wait_for(subscribe_all(), timeout=2.0)

        # Verify all subscriptions succeeded
        assert len(subscriber_ids) == 3
        for sub_id in subscriber_ids:
            assert sub_id is not None

        # Verify all subscribers received the initial state event
        for i, events in enumerate(received_events):
            assert len(events) == 1, f"Subscriber {i} should have received 1 event"
            assert isinstance(events[0], ConversationStateUpdateEvent)

    @pytest.mark.asyncio
    async def test_subscription_receives_state_when_conversation_not_open(
        self, event_service
    ):
        """Inactive services still need an initial state event for WS readiness."""
        received_events: list[Event] = []

        class TestSubscriber(Subscriber[Event]):
            async def __call__(self, event: Event):
                received_events.append(event)

        await event_service.subscribe_to_events(TestSubscriber())

        assert len(received_events) == 1
        event = received_events[0]
        assert isinstance(event, ConversationStateUpdateEvent)
        assert event.key == "execution_status"
        assert event.value == ConversationExecutionStatus.IDLE

    @pytest.mark.asyncio
    async def test_slow_subscriber_does_not_block_lock(
        self, event_service, mock_conversation_with_real_lock
    ):
        """Test that a slow subscriber doesn't hold the lock during I/O.

        This test verifies that the lock is released before the async send
        operation, allowing other operations to proceed even if a subscriber
        is slow.
        """
        event_service._conversation = mock_conversation_with_real_lock
        state = mock_conversation_with_real_lock._state
        lock_held_during_sleep = False

        class SlowSubscriber(Subscriber[Event]):
            async def __call__(self, event: Event):
                nonlocal lock_held_during_sleep
                # Check if lock is held during the async operation
                # If the fix is correct, the lock should NOT be held here
                lock_held_during_sleep = state._lock.locked()
                await asyncio.sleep(0.1)  # Simulate slow I/O

        slow_subscriber = SlowSubscriber()

        # Subscribe with the slow subscriber
        await asyncio.wait_for(
            event_service.subscribe_to_events(slow_subscriber),
            timeout=2.0,
        )

        # The lock should NOT be held during the async sleep
        # (it's released before the await subscriber() call)
        assert not lock_held_during_sleep, (
            "Lock should not be held during async subscriber call"
        )

    @pytest.mark.asyncio
    async def test_subscription_snapshot_wait_does_not_block_event_loop(
        self, event_service, mock_conversation_with_real_lock
    ):
        """Creating the initial state snapshot must not stall the async loop.

        A reconnecting WebSocket subscriber takes an initial state snapshot before
        the subscription starts streaming events. If snapshot creation waits on the
        conversation's synchronous FIFOLock, it must do so in a worker thread; if
        it blocks in the async task, the whole server loop stops answering liveness
        probes.
        """
        event_service._conversation = mock_conversation_with_real_lock

        original_snapshot = event_service._create_state_update_event_sync
        release_snapshot = threading.Event()
        timings: dict[str, float] = {}

        def blocking_snapshot() -> ConversationStateUpdateEvent:
            timings["snapshot_start"] = time.monotonic()
            release_snapshot.wait(timeout=1.0)
            timings["snapshot_end"] = time.monotonic()
            return original_snapshot()

        event_service._create_state_update_event_sync = blocking_snapshot

        def release_after_delay() -> None:
            time.sleep(0.2)
            release_snapshot.set()

        threading.Thread(target=release_after_delay, daemon=True).start()

        class TestSubscriber(Subscriber[Event]):
            async def __call__(self, event: Event):
                return None

        async def heartbeat() -> None:
            await asyncio.sleep(0.05)
            timings["heartbeat"] = time.monotonic()

        await asyncio.wait_for(
            asyncio.gather(
                event_service.subscribe_to_events(TestSubscriber()),
                heartbeat(),
            ),
            timeout=1.0,
        )

        assert "snapshot_end" in timings
        assert "heartbeat" in timings
        assert timings["heartbeat"] < timings["snapshot_end"], (
            "subscribe_to_events blocked the async loop while waiting for the "
            "state snapshot lock"
        )

    @pytest.mark.asyncio
    async def test_subscription_during_state_update(
        self, event_service, mock_conversation_with_real_lock
    ):
        """Test that subscriptions and state updates can interleave without deadlock.

        This test simulates a scenario where a subscription happens while
        a state update is being published, verifying no deadlock occurs.
        """
        event_service._conversation = mock_conversation_with_real_lock
        events_received: list[Event] = []

        class CollectorSubscriber(Subscriber[Event]):
            async def __call__(self, event: Event):
                events_received.append(event)
                # Simulate some async work
                await asyncio.sleep(0.01)

        # First, subscribe a collector
        collector = CollectorSubscriber()
        await event_service.subscribe_to_events(collector)

        # Now trigger a state update while potentially another subscription happens
        async def subscribe_new():
            new_subscriber = CollectorSubscriber()
            return await event_service.subscribe_to_events(new_subscriber)

        async def publish_update():
            await event_service._publish_state_update()

        # Run both concurrently - this should not deadlock
        results = await asyncio.wait_for(
            asyncio.gather(subscribe_new(), publish_update(), return_exceptions=True),
            timeout=2.0,
        )

        # Verify no exceptions occurred
        for result in results:
            if isinstance(result, Exception):
                pytest.fail(f"Unexpected exception: {result}")

    @pytest.mark.asyncio
    async def test_multiple_state_updates_with_slow_subscribers(
        self, event_service, mock_conversation_with_real_lock
    ):
        """Test multiple rapid state updates with slow subscribers don't deadlock.

        This test verifies that even with slow subscribers, multiple state
        updates can be processed without the lock causing contention issues.
        """
        event_service._conversation = mock_conversation_with_real_lock
        events_received: list[Event] = []

        class SlowCollectorSubscriber(Subscriber[Event]):
            async def __call__(self, event: Event):
                events_received.append(event)
                await asyncio.sleep(0.05)  # Simulate slow processing

        # Subscribe a slow collector
        slow_collector = SlowCollectorSubscriber()
        await event_service.subscribe_to_events(slow_collector)

        # Clear the initial state event
        events_received.clear()

        # Trigger multiple state updates rapidly
        async def rapid_updates():
            for _ in range(5):
                await event_service._publish_state_update()

        # This should complete without deadlock
        await asyncio.wait_for(rapid_updates(), timeout=5.0)

        # Verify all updates were received
        assert len(events_received) == 5, (
            f"Expected 5 events, got {len(events_received)}"
        )


class TestSearchEventsBlockedByRunLoop:
    """Reproduce: search_events blocks for the entire duration of agent.step().

    The run loop in LocalConversation.run() holds the FIFOLock on
    ConversationState for each iteration (including the LLM call and tool
    execution).  EventService._search_events_sync() acquires the *same* lock
    to iterate events, so it blocks until the step finishes.

    See HANG_REPRO.md for the full write-up.
    """

    @pytest.mark.asyncio
    async def test_search_events_not_blocked_by_state_lock(
        self, sample_stored_conversation
    ):
        """search_events must return promptly even while the run loop holds the lock.

        This simulates the real scenario: LocalConversation.run() holds
        ``_state`` (FIFOLock) for the entire agent step, while
        ``_search_events_sync`` tries to acquire the same lock in a
        thread-pool executor.

        The expected (fixed) behaviour is that the read path does NOT
        contend on the write lock, so search_events returns in well
        under a second regardless of how long the step takes.
        """
        service = EventService(
            stored=sample_stored_conversation,
            conversations_dir=Path("test_conversation_dir"),
        )

        conversation = MagicMock(spec=Conversation)
        state = MagicMock(spec=ConversationState)

        real_lock = FIFOLock()
        state._lock = real_lock
        state.__enter__ = lambda self: (real_lock.acquire(), self)[1]
        state.__exit__ = lambda self, *args: real_lock.release()
        state.events = [
            MessageEvent(id=f"evt-{i}", source="user", llm_message=Message(role="user"))
            for i in range(3)
        ]
        state.execution_status = ConversationExecutionStatus.RUNNING
        conversation._state = state
        service._conversation = conversation

        hold_seconds = 2.0
        lock_acquired = threading.Event()

        def hold_lock_like_run_loop():
            """Simulate LocalConversation.run() holding the lock during step."""
            with state:
                lock_acquired.set()
                time.sleep(hold_seconds)

        # Start the "run loop" thread that holds the lock
        run_thread = threading.Thread(target=hold_lock_like_run_loop, daemon=True)
        run_thread.start()
        lock_acquired.wait(timeout=5.0)

        # search_events should return quickly even though the lock is held
        t0 = time.monotonic()
        result = await service.search_events()
        elapsed = time.monotonic() - t0

        run_thread.join(timeout=5.0)

        # search_events returned correct data
        assert len(result.items) == 3

        # The critical assertion: search_events must NOT be blocked by the
        # run-loop's lock.  If it takes anywhere near hold_seconds, the read
        # path is still contending on the write lock (the bug in HANG_REPRO.md).
        max_acceptable = 0.5
        assert elapsed < max_acceptable, (
            f"search_events took {elapsed:.3f}s, but should return in "
            f"<{max_acceptable}s even while the run loop holds the state lock "
            f"for {hold_seconds}s.  The read path is blocked by the write lock "
            f"(see HANG_REPRO.md)."
        )


class _SyncOnlyAgent(AgentBase):
    """Agent that only implements sync step() (no astep override).

    Defined at module level (not inside a test) because ``AgentBase`` is a
    discriminated-union member and local classes cannot be registered.
    """

    def step(self, conversation, on_event, on_token=None):
        pass


@pytest.mark.asyncio
async def test_close_drains_running_title_without_saving(event_service):
    conversation = MagicMock()
    event_service._conversation = conversation
    event_service.save_meta = AsyncMock()
    loop = asyncio.get_running_loop()
    title_started = asyncio.Event()
    release_title = threading.Event()

    def generate_title():
        loop.call_soon_threadsafe(title_started.set)
        assert release_title.wait(5)
        return "Generated Title"

    with TitleExecutor(max_workers=1) as executor:
        event_service._title_executor = executor
        event_service.schedule_auto_title(
            lambda: event_service._run_title(generate_title)
        )
        try:
            await asyncio.wait_for(title_started.wait(), timeout=2)
            close = asyncio.create_task(event_service.close())
            try:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(asyncio.shield(close), timeout=0.05)
                conversation.close.assert_not_called()
            finally:
                release_title.set()
                await close
        finally:
            release_title.set()

    conversation.close.assert_called_once()
    event_service.save_meta.assert_not_called()


class TestEventServiceClose:
    """Tests for EventService.close() awaiting conversation teardown."""

    @pytest.mark.asyncio
    async def test_close_awaits_conversation_close(self, event_service):
        """close() must await conversation.close(), not fire-and-forget."""
        conversation = MagicMock(spec=Conversation)
        event_service._conversation = conversation

        closed = asyncio.Event()

        def slow_close():
            # Simulate non-trivial teardown work
            time.sleep(0.05)
            closed.set()

        conversation.close = slow_close

        await event_service.close()

        assert closed.is_set(), (
            "EventService.close() returned before conversation.close() finished"
        )

    @pytest.mark.asyncio
    async def test_close_clears_conversation_reference(self, event_service):
        """close() must set _conversation to None after closing."""
        conversation = MagicMock()
        event_service._conversation = conversation

        await event_service.close()

        assert event_service._conversation is None

    @pytest.mark.asyncio
    async def test_close_is_idempotent(self, event_service):
        """Calling close() twice must not raise."""
        conversation = MagicMock()
        event_service._conversation = conversation

        await event_service.close()
        await event_service.close()  # second call — _conversation is already None

        conversation.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_exit_closes_after_meta_save_failure(self, event_service):
        event_service.save_meta = AsyncMock(side_effect=OSError("save failed"))
        event_service.close = AsyncMock()

        with pytest.raises(OSError, match="save failed"):
            await event_service.__aexit__(None, None, None)

        event_service.close.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_exit_prioritizes_credential_close_failure(self, event_service):
        event_service.save_meta = AsyncMock(side_effect=OSError("save failed"))
        event_service.close = AsyncMock(
            side_effect=CredentialSyncError("broker unavailable")
        )

        with pytest.raises(CredentialSyncError, match="broker unavailable"):
            await event_service.__aexit__(None, None, None)

    @pytest.mark.asyncio
    async def test_close_pauses_before_closing_conversation(self, event_service):
        """close() must pause an in-flight run before calling conversation.close().
        If close() ran first, the still-active run loop would race with executor
        teardown — closing MCP clients while a tool call is in flight."""
        conversation = MagicMock(spec=Conversation)
        call_order: list[str] = []

        def record_pause():
            call_order.append("pause")

        def record_close():
            call_order.append("close")

        conversation.pause = record_pause
        conversation.close = record_close
        event_service._conversation = conversation

        # Task is in-flight when close() inspects it, finishes during the await.
        async def fake_run():
            await asyncio.sleep(0.05)

        event_service._run_task = asyncio.create_task(fake_run())

        await event_service.close()

        assert call_order == ["pause", "close"], (
            f"Expected pause before close, got {call_order}"
        )
        assert event_service._run_task is None

    @pytest.mark.asyncio
    async def test_close_skips_pause_when_no_run_task(self, event_service):
        """close() must not call pause() when no run task is in flight."""
        conversation = MagicMock(spec=Conversation)
        conversation.pause = MagicMock()
        conversation.close = MagicMock()
        event_service._conversation = conversation
        event_service._run_task = None

        await event_service.close()

        conversation.pause.assert_not_called()
        conversation.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_close_proceeds_on_run_task_timeout(self, event_service, caplog):
        """If the run task does not finish within the timeout, close() logs
        and still proceeds. Server shutdown must not block on a hanging
        agent.step(): cancel-on-timeout only cancels the asyncio wrapper, not
        the underlying worker thread, so we accept that case as best-effort.
        Pause must still be attempted so the common case (step finishes
        promptly) stays clean."""
        conversation = MagicMock(spec=Conversation)
        conversation.pause = MagicMock()
        conversation.close = MagicMock()
        event_service._conversation = conversation

        async def hanging_run():
            await asyncio.sleep(60)

        hanging_task = asyncio.create_task(hanging_run())
        event_service._run_task = hanging_task

        try:
            with (
                caplog.at_level("WARNING"),
                patch(
                    "openhands.agent_server.event_service.asyncio.wait_for",
                    AsyncMock(side_effect=asyncio.TimeoutError),
                ),
            ):
                await event_service.close()
        finally:
            hanging_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, BaseException):
                await hanging_task

        conversation.pause.assert_called_once()
        assert "did not exit cleanly" in caplog.text
        assert event_service._run_task is None
        conversation.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_run_uses_executor_for_sync_only_conversation(self, event_service):
        """EventService.run() must use the thread-pool executor when the
        conversation only inherits the default BaseConversation.arun()
        (which delegates to sync run()).  This prevents sync-only
        subclasses from accidentally blocking the event loop."""
        from openhands.sdk.conversation.base import BaseConversation

        run_thread_id: int | None = None
        mock = MagicMock()

        # Concrete subclass that never overrides arun(); all abstract
        # methods are filled by a MagicMock delegate so we only test
        # the dispatch logic.
        class SyncOnlyConversation(BaseConversation):
            """Minimal subclass that only implements sync run()."""

            @property
            def id(self):
                return mock.id

            @property
            def state(self):
                return mock.state

            @property
            def conversation_stats(self):
                return mock.conversation_stats

            def send_message(self, message, sender=None, message_id=None):
                pass

            def run(self):
                nonlocal run_thread_id
                run_thread_id = threading.current_thread().ident

            def pause(self):
                pass

            def close(self):
                pass

            def set_confirmation_policy(self, policy):
                pass

            def set_security_analyzer(self, analyzer):
                pass

            def update_secrets(self, secrets):
                pass

            def reject_pending_actions(self, reason=""):
                pass

            def interrupt(self):
                pass

            def generate_title(self, llm=None, max_length=50):
                return ""

            def ask_agent(self, question):
                return ""

            def condense(self):
                pass

            def execute_tool(self, tool_name, action):
                return mock.execute_tool(tool_name, action)

            def fork(self, **kwargs):
                return mock.fork(**kwargs)

            def navigate_to(self, event_id):
                return mock.navigate_to(event_id)

        conv = SyncOnlyConversation()
        event_service._conversation = conv  # type: ignore[assignment]

        # Sanity: this conversation does NOT override arun()
        assert type(conv).arun is BaseConversation.arun

        # Bypass guards that access internal _state (not part of the
        # abstract interface) so we only test the dispatch logic.
        with (
            patch.object(
                type(event_service),
                "_get_execution_status",
                new_callable=AsyncMock,
                return_value=ConversationExecutionStatus.PAUSED,
            ),
            patch.object(
                type(event_service),
                "_publish_state_update",
                new_callable=AsyncMock,
            ),
        ):
            await event_service.run()
            # Give the background task a moment to execute
            await asyncio.sleep(0.3)

        event_loop_thread = threading.current_thread().ident
        assert run_thread_id is not None, "run() was never called"
        assert run_thread_id != event_loop_thread, (
            "run() executed on the event loop thread — expected thread-pool"
        )

    async def test_run_uses_executor_for_sync_only_agent(self, event_service):
        """EventService.run() must use the thread-pool executor when the
        agent only implements sync step() (no astep() override), even if the
        conversation overrides arun().  ``LocalConversation`` always overrides
        arun(), so the conversation-level guard alone would route sync-only
        custom agents through the native async path, running their sync
        step() in a worker thread while arun() holds the state lock on the
        event-loop thread (B5)."""
        from openhands.sdk.conversation.base import BaseConversation

        run_called = False
        arun_called = False
        agent = _SyncOnlyAgent(llm=LLM(model="gpt-4o", usage_id="sync-only"))

        # Stand-in conversation that overrides arun() (like LocalConversation)
        # but wraps a sync-only agent.  Only the dispatch-relevant members are
        # implemented.
        class AsyncConvSyncAgent:
            def __init__(self):
                self.agent = agent

            async def arun(self):
                nonlocal arun_called
                arun_called = True

            def run(self):
                nonlocal run_called
                run_called = True

        conv = AsyncConvSyncAgent()
        event_service._conversation = conv  # type: ignore[assignment]

        # Sanity: conversation overrides arun() but the agent inherits the
        # default astep(), so the native async path must NOT be taken.
        assert type(conv).arun is not BaseConversation.arun
        assert type(conv.agent).astep is AgentBase.astep

        with (
            patch.object(
                type(event_service),
                "_get_execution_status",
                new_callable=AsyncMock,
                return_value=ConversationExecutionStatus.PAUSED,
            ),
            patch.object(
                type(event_service),
                "_publish_state_update",
                new_callable=AsyncMock,
            ),
        ):
            await event_service.run()
            # Give the background task a moment to execute
            await asyncio.sleep(0.3)

        assert run_called, "sync run() was never called"
        assert not arun_called, (
            "arun() was used for a sync-only agent — expected sync run()"
        )


@pytest_asyncio.fixture
async def real_conversation_service(tmp_path):
    persist = tmp_path / "persist"
    persist.mkdir()
    service = ConversationService(conversations_dir=persist)
    async with service:
        yield service


class _WedgedSubscriber:
    """Models a WS client whose TCP send buffer is full."""

    def __init__(self) -> None:
        self.unblock = asyncio.Event()

    async def __call__(self, event):
        await self.unblock.wait()

    async def close(self) -> None:
        self.unblock.set()  # let PubSub.close() finish


@pytest.mark.timeout(15)
async def test_subscribe_to_events_does_not_deadlock_on_wedged_subscriber(
    real_conversation_service, tmp_path
):
    (tmp_path / "ws").mkdir()
    info = await start_conversation_with_test_llm(
        real_conversation_service,
        parent_llm=SlowTestLLM.from_messages([text_message("ok")], latency_s=0.0),
        workspace_dir=str(tmp_path / "ws"),
        usage_id="wedged-sub",
        initial_text=None,
    )
    es = await real_conversation_service.get_event_service(info.id)
    assert es is not None

    wedged = _WedgedSubscriber()
    try:
        await asyncio.wait_for(es.subscribe_to_events(wedged), timeout=1.0)
    except TimeoutError:
        pytest.fail("subscribe_to_events blocked > 1 s on a wedged subscriber.")
    finally:
        wedged.unblock.set()


@pytest.mark.timeout(45)
async def test_close_blocks_until_executor_thread_finishes(
    real_conversation_service, tmp_path, monkeypatch
):
    # close() cancels the _run_task then waits for it to settle.  With the
    # native arun() path the task handles CancelledError and transitions to
    # PAUSED quickly.  We verify close() returns promptly (the cancellation
    # machinery works) and that the task is properly cleaned up.
    (tmp_path / "ws").mkdir()
    parent_llm = SlowTestLLM.from_messages(
        [text_message("done")],
        latency_s=12.0,  # > the 10 s wait_for in close()
    )
    info = await start_conversation_with_test_llm(
        real_conversation_service,
        parent_llm=parent_llm,
        workspace_dir=str(tmp_path / "ws"),
        usage_id="close-race",
        initial_text=None,
    )
    es = await real_conversation_service.get_event_service(info.id)
    assert es is not None

    await es.send_message(
        Message(role="user", content=[TextContent(text="long step")]),
        run=False,
    )
    await es.run()
    await asyncio.sleep(0.5)

    def _broken():
        raise RuntimeError("pause/close unavailable")

    conv = es.get_conversation()
    monkeypatch.setattr(conv, "pause", _broken)
    monkeypatch.setattr(conv, "close", _broken)

    close_start = time.monotonic()
    with contextlib.suppress(Exception):
        await es.close()
    close_elapsed = time.monotonic() - close_start

    # close() should return well before the 12 s LLM latency because
    # it cancels the arun() task, which handles CancelledError and
    # transitions to PAUSED.  Allow a generous margin for CI but ensure
    # it did not block the full 12 s.
    assert close_elapsed < 11.0, (
        f"close() took {close_elapsed:.1f}s — expected fast cancellation"
    )

    monkeypatch.undo()


class TestStatsCallbackNoDeadlock:
    """Regression: stats_callback must not re-acquire the state lock.

    ``Telemetry._stats_update_callback`` is invoked synchronously from
    inside the LLM completion / ACP turn pipeline while another thread
    (``LocalConversation.run()``) holds the conversation state's
    ``FIFOLock`` via ``with self._state:``.

    Empirically the deadlock is **cross-thread**: the FIFOLock's
    same-thread reentry works fine (verified in
    ``test_same_thread_reentry_works_on_fifolock``), but when the
    callback fires on a different thread than the lock owner, the
    extra ``with state:`` inside the callback waits forever.  That is
    what hung every short-text ACP conversation before this fix.

    These tests pin the contract: the callback returns promptly and
    the stats event is queued for emission regardless of which thread
    owns the lock.
    """

    def _make_service_with_callback(self):
        stored = StoredConversation(
            id=uuid4(),
            workspace=LocalWorkspace(working_dir="workspace/project"),
            confirmation_policy=NeverConfirm(),
            initial_message=None,
            metrics=None,
            created_at=datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC),
            updated_at=datetime(2025, 1, 1, 12, 30, 0, tzinfo=UTC),
        )
        service = EventService(
            stored=stored,
            agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-stats"), tools=[]),
            conversations_dir=Path("test_conversation_dir"),
        )
        # A real FIFOLock on a Mock-ish state so the callback contends on
        # the actual production lock primitive, but we don't have to spin
        # up the LocalConversation event loop / persistence stack to
        # exercise the deadlock.
        state = MagicMock()
        state._lock = FIFOLock()
        state.__enter__ = MagicMock(side_effect=lambda: state._lock.acquire())
        state.__exit__ = MagicMock(side_effect=lambda *a: state._lock.release())
        state.stats = MagicMock(name="stats")

        conversation = MagicMock()
        conversation._state = state
        service._conversation = conversation
        # Stub the executor-thread emission path so the test stays
        # synchronous + deterministic.  The under-test behaviour is just
        # ``stats_callback returns promptly``; the locked_on_event side of
        # _emit_event_from_thread is covered elsewhere.
        service._emit_event_from_thread = MagicMock(name="_emit_event_from_thread")

        callbacks: list = []
        conversation.llm_registry.set_stats_update_callback = callbacks.append
        service._setup_stats_streaming(conversation)
        assert len(callbacks) == 1, "stats_callback must be registered exactly once"
        return service, state, callbacks[0]

    def test_same_thread_reentry_works_on_fifolock(self):
        """Sanity: FIFOLock's reentrancy contract holds for same-thread re-acquire.

        Documents why the fix is **not** about masking a broken reentrant
        lock — even with the buggy ``with state:`` re-entry, the same
        thread can re-acquire FIFOLock without deadlock.  This isolates
        the deadlock as a cross-thread phenomenon (see the next test).
        """
        lock = FIFOLock()
        finished = threading.Event()

        def run():
            with lock:
                with lock:  # same-thread re-entry
                    pass
            finished.set()

        threading.Thread(target=run, daemon=True).start()
        assert finished.wait(timeout=2.0), "FIFOLock should support same-thread reentry"

    @pytest.mark.timeout(10)
    def test_returns_promptly_when_another_thread_holds_state_lock(self):
        """The deadlock case: another thread owns the lock when the callback fires.

        Mirrors production: ``LocalConversation.run()`` on thread A holds
        ``state``'s FIFOLock via ``with self._state:``; the stats callback
        fires on a different thread (executor / portal / bridge) and would
        re-acquire the lock with ``with state:`` — blocking forever because
        FIFOLock's reentrancy gates on ``threading.get_ident()`` and thread
        B's ident is not the owner.

        Pre-fix this test hangs forever and the pytest timeout cap fires.
        Post-fix the callback no longer re-acquires the lock and returns
        immediately, with the stats event handed to ``_emit_event_from_thread``
        for serialization once thread A eventually releases the lock.
        """
        service, state, stats_callback = self._make_service_with_callback()
        lock_acquired = threading.Event()
        callback_completed = threading.Event()
        release_lock = threading.Event()

        def thread_a_holds_lock():
            with state:
                lock_acquired.set()
                # Hold the lock until the callback thread has done its work
                # (or until the test times out, whichever comes first).
                release_lock.wait(timeout=5.0)

        def thread_b_invokes_callback():
            assert lock_acquired.wait(timeout=2.0), "thread A never took the lock"
            stats_callback()
            callback_completed.set()

        a = threading.Thread(target=thread_a_holds_lock, daemon=True)
        b = threading.Thread(target=thread_b_invokes_callback, daemon=True)
        a.start()
        b.start()
        try:
            assert callback_completed.wait(timeout=2.0), (
                "stats_callback hung — thread A still holds the FIFOLock "
                "and the callback's `with state:` is blocking on it. "
                "Restore the fix that removes the redundant lock acquire."
            )
            emit_mock = cast(MagicMock, service._emit_event_from_thread)
            emit_mock.assert_called_once()
        finally:
            release_lock.set()
            a.join(timeout=2.0)
            b.join(timeout=2.0)

    def test_returns_promptly_with_no_lock_contention(self):
        """Baseline: callback returns and emit is scheduled when nothing is held."""
        service, _state, stats_callback = self._make_service_with_callback()
        finished = threading.Event()

        def run():
            stats_callback()
            finished.set()

        threading.Thread(target=run, daemon=True).start()
        assert finished.wait(timeout=2.0), (
            "stats_callback did not return within 2s with no lock contention"
        )
        emit_mock = cast(MagicMock, service._emit_event_from_thread)
        emit_mock.assert_called_once()


@pytest.mark.timeout(30)
async def test_message_in_run_cleanup_tail_is_not_stranded(
    real_conversation_service, tmp_path, monkeypatch
):
    """A message that lands while a *finished* run is still in its
    ``wait_for_pending()`` cleanup tail must still be processed.

    Regression test for a stranded-message race: ``send_message(run=True)``
    suppresses run()'s ``conversation_already_running`` while ``_run_task`` is
    wrapping up, and without the re-arm in ``_run_and_publish`` nothing re-runs
    once the tail clears — so the message sits unprocessed until the next send.

    Not the in-flight case: ``LocalConversation.run`` deliberately keeps looping
    on FINISHED so a message arriving *during* a step is absorbed. The unguarded
    gap is strictly the post-run executor tail owned by ``_run_and_publish``.
    """
    (tmp_path / "ws").mkdir()
    # One scripted reply per user message; each is plain text (no tool calls)
    # so the agent finishes the turn immediately. ``_call_count`` tells us how
    # many turns actually ran.
    parent_llm = SlowTestLLM.from_messages(
        [text_message("reply one"), text_message("reply two")],
        latency_s=0.0,
    )
    info = await start_conversation_with_test_llm(
        real_conversation_service,
        parent_llm=parent_llm,
        workspace_dir=str(tmp_path / "ws"),
        usage_id="tail-strand",
        initial_text=None,
    )
    es = await real_conversation_service.get_event_service(info.id)
    assert es is not None and es._callback_wrapper is not None

    # Park every run in its wait_for_pending() tail until released. It runs in
    # a thread-pool worker, so block on a threading.Event there and signal
    # entry back to the test.
    entered_tail = threading.Event()
    release_tail = threading.Event()

    def _blocking_wait(timeout: float) -> None:
        entered_tail.set()
        release_tail.wait(timeout)

    monkeypatch.setattr(es._callback_wrapper, "wait_for_pending", _blocking_wait)

    # Turn 1: the agent answers "first", finishes (FINISHED), then the run
    # task parks in our blocking wait_for_pending().
    await es.send_message(
        Message(role="user", content=[TextContent(text="first")]), run=True
    )
    assert await asyncio.to_thread(entered_tail.wait, 10.0), (
        "first run never reached its wait_for_pending tail"
    )
    first_run_task = es._run_task
    assert first_run_task is not None
    assert parent_llm._call_count == 1
    assert await es._get_execution_status() == ConversationExecutionStatus.FINISHED

    # Turn 2 arrives DURING the tail: send_message appends it and resets the
    # terminal status to IDLE, then run() is rejected (task not done) and
    # suppressed. Nothing runs yet.
    await es.send_message(
        Message(role="user", content=[TextContent(text="second")]), run=True
    )
    assert parent_llm._call_count == 1, "second turn ran before the tail cleared?!"
    assert es._run_task is first_run_task, "a second run started concurrently"

    # Release the tail; the first run task finishes and clears _run_task.
    release_tail.set()
    await first_run_task

    # The second message must now get processed. Without the _run_and_publish
    # re-arm it is stranded (call_count stays 1, status stuck IDLE).
    deadline = time.monotonic() + 5.0
    while parent_llm._call_count < 2 and time.monotonic() < deadline:
        await asyncio.sleep(0.05)

    assert parent_llm._call_count == 2, (
        "second message was stranded — the agent never ran for it after the "
        f"first run's cleanup tail cleared (call_count={parent_llm._call_count}, "
        f"status={await es._get_execution_status()})"
    )


@pytest.mark.timeout(30)
async def test_run_false_message_in_cleanup_tail_is_not_run(
    real_conversation_service, tmp_path, monkeypatch
):
    """A run=False append landing in the cleanup tail must NOT be auto-run.

    Guards the explicit-intent contract behind the re-arm: send_message(
    run=False) appends without running, and _run_and_publish must not
    resurrect it just because send_message reset the terminal status to IDLE.
    """
    (tmp_path / "ws").mkdir()
    # Two scripted replies, but only the first turn should ever run.
    parent_llm = SlowTestLLM.from_messages(
        [text_message("reply one"), text_message("must not run")],
        latency_s=0.0,
    )
    info = await start_conversation_with_test_llm(
        real_conversation_service,
        parent_llm=parent_llm,
        workspace_dir=str(tmp_path / "ws"),
        usage_id="tail-run-false",
        initial_text=None,
    )
    es = await real_conversation_service.get_event_service(info.id)
    assert es is not None and es._callback_wrapper is not None

    entered_tail = threading.Event()
    release_tail = threading.Event()

    def _blocking_wait(timeout: float) -> None:
        entered_tail.set()
        release_tail.wait(timeout)

    monkeypatch.setattr(es._callback_wrapper, "wait_for_pending", _blocking_wait)

    # Turn 1 runs and parks in the wait_for_pending tail.
    await es.send_message(
        Message(role="user", content=[TextContent(text="first")]), run=True
    )
    assert await asyncio.to_thread(entered_tail.wait, 10.0), (
        "first run never reached its wait_for_pending tail"
    )
    first_run_task = es._run_task
    assert first_run_task is not None
    assert parent_llm._call_count == 1

    # Append a message with run=False during the tail: the caller explicitly
    # does NOT want a run. It resets the terminal status to IDLE but must not
    # set the re-run flag.
    await es.send_message(
        Message(role="user", content=[TextContent(text="just append")]), run=False
    )
    assert es._rerun_requested is False
    during_cleanup = await real_conversation_service.get_conversation(info.id)
    assert during_cleanup is not None and during_cleanup.run_active is True

    # Release the tail and let the run task settle; nothing should re-run.
    release_tail.set()
    await first_run_task
    after_cleanup = await real_conversation_service.get_conversation(info.id)
    assert after_cleanup is not None and after_cleanup.run_active is False
    await asyncio.sleep(0.3)  # give any erroneous re-arm a chance to fire

    assert parent_llm._call_count == 1, (
        "run=False append in the cleanup tail was unexpectedly run "
        f"(call_count={parent_llm._call_count})"
    )
    assert es._run_task is None


def test_emit_event_from_thread_uses_captured_loop(event_service: EventService) -> None:
    """_emit_event_from_thread must use the captured main_loop, not self._main_loop.

    Before this fix, the method captured _main_loop into a local variable for
    the if-check but then called self._main_loop.run_in_executor(...) in the
    body. A concurrent close() setting self._main_loop = None between the
    check and the call would cause AttributeError. The fix uses main_loop.
    """
    captured_calls: list = []

    mock_loop = MagicMock()
    mock_loop.is_running.return_value = True

    def record_and_null(*args, **kwargs):
        # Simulate concurrent close() nulling self._main_loop mid-call
        object.__setattr__(event_service, "_main_loop", None)
        captured_calls.append(args)
        # run_in_executor always returns a Future; the caller attaches a
        # done-callback to surface executor failures.
        return MagicMock()

    mock_loop.run_in_executor.side_effect = record_and_null

    event_service._main_loop = mock_loop  # type: ignore[assignment]
    event_service._conversation = MagicMock()  # type: ignore[assignment]

    event = MagicMock()

    # Should not raise AttributeError even though self._main_loop is cleared
    event_service._emit_event_from_thread(event)
    assert len(captured_calls) == 1, "run_in_executor should have been called once"


async def test_emit_event_from_thread_stamps_event_when_persisted(
    event_service: EventService,
) -> None:
    """An event emitted from a callback is timestamped when it is appended.

    The stats update is built when the model answers, but it is appended only
    once the step that holds the state lock has appended its action and
    observation. Keeping the build-time timestamp put it out of timestamp
    order, so ``timestamp__gte`` and ``resend_mode=since`` skipped it.
    """
    state_lock = FIFOLock()
    appended: list[Event] = []
    conversation = MagicMock()
    conversation._state = state_lock
    conversation._on_event.side_effect = appended.append
    event_service._main_loop = asyncio.get_running_loop()
    event_service._conversation = conversation  # type: ignore[assignment]

    event = ConversationStateUpdateEvent(key="stats", value={})
    with state_lock:
        event_service._emit_event_from_thread(event)
        await asyncio.sleep(0.01)
        # Stands in for the step's action/observation appended under the lock.
        step_end = datetime.now(UTC).isoformat()
        await asyncio.sleep(0.01)

    for _ in range(200):
        if appended:
            break
        await asyncio.sleep(0.01)
    assert len(appended) == 1
    persisted = appended[0]
    assert persisted.id == event.id
    assert persisted.timestamp > step_end > event.timestamp


def test_llm_log_callback_swallows_emit_failures(
    event_service: EventService, caplog
) -> None:
    callbacks = []
    conversation = MagicMock()
    conversation.llm_registry.set_log_completions_callback = callbacks.append

    object.__setattr__(
        event_service,
        "_emit_event_from_thread",
        MagicMock(side_effect=RuntimeError("emit failed")),
    )

    with caplog.at_level("ERROR"):
        event_service._setup_llm_log_streaming(conversation)
        callbacks[0]("completion.json", "{}", "test-usage", "gpt-4o")

    emit_mock = cast(MagicMock, event_service._emit_event_from_thread)
    emit_mock.assert_called_once()
    assert "Failed to emit LLM completion log event" in caplog.text


@pytest.mark.parametrize("option", ["log_completions", "log_completions_to_file"])
@pytest.mark.parametrize("enabled", [False, True])
def test_llm_log_streaming_accepts_both_logging_names(event_service, option, enabled):
    """Both the canonical and legacy keys wire the same session.

    ``_setup_llm_log_streaming`` registers its callback on the registry
    unconditionally (every session of the conversation, including those a
    later ``switch_llm`` opens); whether a completion is actually logged is
    gated by ``Telemetry.completion_logging_enabled`` at log time, not by
    registration. So the legacy key must set that flag the same way regardless of
    which key was used to construct the ``LLM``.
    """
    llm = LLM.model_validate(
        {"model": "openai/gpt-4o-mini", "usage_id": "test-usage", option: enabled}
    )
    registry = LLMRegistry()
    registry.add(llm)
    conversation = MagicMock(llm_registry=registry)
    with patch.object(
        type(llm.session.telemetry), "set_log_completions_callback"
    ) as register:
        event_service._setup_llm_log_streaming(conversation)
    register.assert_called_once()
    assert llm.session.telemetry.completion_logging_enabled is enabled


def _make_stored(tmp_path: Path) -> StoredConversation:
    return StoredConversation(
        id=uuid4(),
        workspace=LocalWorkspace(working_dir=str(tmp_path)),
        confirmation_policy=NeverConfirm(),
        initial_message=None,
        metrics=None,
    )


def _make_mock_conv() -> MagicMock:
    mock_conv = MagicMock()
    mock_state = MagicMock()
    mock_state.execution_status = ConversationExecutionStatus.IDLE
    mock_state.events = []
    mock_state.stats = MagicMock()
    mock_conv.agent.get_all_llms.return_value = []
    mock_conv._state = mock_state
    mock_conv.state = mock_state
    mock_conv._on_event = MagicMock()
    return mock_conv


@pytest.mark.asyncio
async def test_event_service_skips_lease_when_ttl_is_zero(tmp_path: Path) -> None:
    stored = _make_stored(tmp_path)
    service = EventService(
        stored=stored,
        agent=_sample_agent(),
        conversations_dir=tmp_path,
        lease_ttl_seconds=0,
    )
    with patch(
        "openhands.agent_server.event_service.LocalConversation",
        return_value=_make_mock_conv(),
    ):
        await service.start()

    assert service._lease is None
    assert not (tmp_path / stored.id.hex / LEASE_FILE_NAME).exists()


@pytest.mark.asyncio
async def test_event_service_start_failure_releases_startup_resources(
    tmp_path: Path,
) -> None:
    """A failed start must not leave its executor or conversation lease alive."""
    stored = _make_stored(tmp_path)
    service = EventService(
        stored=stored,
        agent=None,
        conversations_dir=tmp_path,
        lease_ttl_seconds=30.0,
    )
    lease_path = tmp_path / stored.id.hex / LEASE_FILE_NAME
    executor = None

    async def capture_startup_resources():
        nonlocal executor
        executor = service._state_executor
        assert lease_path.exists()

    with patch.object(
        service, "_scrub_persisted_credentials", capture_startup_resources
    ):
        try:
            with pytest.raises(ValueError, match="without an agent"):
                await service.start()

            assert executor is not None
            with pytest.raises(RuntimeError, match="after shutdown"):
                executor.submit(lambda: None)
            assert not lease_path.exists()
            assert service._state_executor is None
            assert service._lease is None
            assert service._lease_generation is None
        finally:
            # Keep the regression test itself from leaking resources on the
            # unfixed implementation, so the failure remains isolated.
            await service.close()


@pytest.mark.asyncio
async def test_event_service_start_cancellation_releases_startup_resources(
    tmp_path: Path,
) -> None:
    stored = _make_stored(tmp_path)
    service = EventService(
        stored=stored, conversations_dir=tmp_path, lease_ttl_seconds=30.0
    )
    lease_path = tmp_path / stored.id.hex / LEASE_FILE_NAME
    entered = asyncio.Event()
    release = asyncio.Event()

    async def blocked_scrub():
        entered.set()
        await release.wait()

    with patch.object(service, "_scrub_persisted_credentials", blocked_scrub):
        task = asyncio.create_task(service.start())
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            executor = service._state_executor
            assert executor is not None
            assert lease_path.exists()

            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

            with pytest.raises(RuntimeError, match="after shutdown"):
                executor.submit(lambda: None)
            assert not lease_path.exists()
            assert service._state_executor is None
            assert service._lease is None
            assert service._lease_generation is None
        finally:
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task
            await service.close()


@pytest.mark.asyncio
async def test_event_service_start_cancelled_during_conversation_construction(
    tmp_path: Path,
) -> None:
    stored = _make_stored(tmp_path)
    service = EventService(
        stored=stored,
        agent=_sample_agent(),
        conversations_dir=tmp_path,
        lease_ttl_seconds=30.0,
    )
    lease_path = service.conversation_dir / LEASE_FILE_NAME
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = threading.Event()
    conversation = _make_mock_conv()

    def construct(**kwargs):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(timeout=10)
        assert lease_path.exists()
        return conversation

    def close_conversation():
        assert lease_path.exists()

    conversation.close.side_effect = close_conversation
    with (
        patch.object(event_service_module, "LocalConversation", side_effect=construct),
        patch.object(service, "_prepare_workspace_dir"),
    ):
        task = asyncio.create_task(service.start())
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert lease_path.exists()
            task.cancel()
            # Let start() handle cancellation while the constructor is blocked.
            await asyncio.sleep(0)
            assert not task.done()
            assert lease_path.exists()

            release.set()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, timeout=5)

            conversation.close.assert_called_once()
            assert not lease_path.exists()
        finally:
            release.set()
            if not task.done():
                with suppress(asyncio.CancelledError):
                    await task
            await service.close()


@pytest.mark.asyncio
async def test_event_service_creates_lease_with_custom_ttl(tmp_path: Path) -> None:
    stored = _make_stored(tmp_path)
    service = EventService(
        stored=stored,
        agent=_sample_agent(),
        conversations_dir=tmp_path,
        lease_ttl_seconds=10.0,
    )
    with patch(
        "openhands.agent_server.event_service.LocalConversation",
        return_value=_make_mock_conv(),
    ):
        await service.start()

    assert service._lease is not None
    assert service._lease._ttl_seconds == 10.0
    assert (tmp_path / stored.id.hex / LEASE_FILE_NAME).exists()


@pytest.mark.asyncio
async def test_event_service_checks_the_workspace_repo_off_the_event_loop(
    tmp_path: Path,
) -> None:
    stored = _make_stored(tmp_path)
    service = EventService(
        stored=stored, agent=_sample_agent(), conversations_dir=tmp_path
    )
    loop_thread = threading.get_ident()
    threads: list[int] = []
    real_check = EventService._prepare_workspace_dir

    def recording_check(working_dir: Path) -> None:
        threads.append(threading.get_ident())
        real_check(working_dir)

    with (
        patch(
            "openhands.agent_server.event_service.LocalConversation",
            return_value=_make_mock_conv(),
        ),
        patch.object(
            EventService,
            "_prepare_workspace_dir",
            staticmethod(recording_check),
        ),
    ):
        await service.start()

    assert len(threads) == 1
    assert threads[0] != loop_thread


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "wait_on_state_lock",
    [
        pytest.param(
            lambda service: service.subscribe_to_events(AsyncMock()),
            id="websocket-subscribe",
        ),
        pytest.param(
            lambda service: service.send_message(
                Message(role="user", content=[TextContent(text="hi")])
            ),
            id="send-message",
        ),
        pytest.param(lambda service: service.pause(), id="pause"),
    ],
)
async def test_state_lock_waiters_leave_the_default_executor_free(
    tmp_path: Path, wait_on_state_lock
) -> None:
    """A run holds the state lock for a whole tool step. Requests waiting on it
    must not take default-executor threads: lock-free work, such as the event
    reads of every conversation, needs that pool (#6553)."""
    loop = asyncio.get_running_loop()
    loop.set_default_executor(ThreadPoolExecutor(max_workers=1))
    service = EventService(
        stored=_make_stored(tmp_path), agent=_sample_agent(), conversations_dir=tmp_path
    )
    await service.start()
    state = service.get_conversation()._state
    held, release = threading.Event(), threading.Event()

    def hold_state_lock() -> None:  # stands in for a run inside a tool step
        with state:
            held.set()
            release.wait()

    holder = threading.Thread(target=hold_state_lock)
    holder.start()
    held.wait()
    waiter = asyncio.create_task(wait_on_state_lock(service))
    try:
        await asyncio.sleep(0.1)  # let the request reach the lock
        probe = loop.run_in_executor(None, lambda: "free")
        assert await asyncio.wait_for(probe, timeout=2) == "free"
    finally:
        release.set()
        holder.join()
        await asyncio.wait_for(waiter, timeout=5)
        await service.close()


def test_concurrent_repo_checks_on_a_new_directory_all_succeed(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    directories = [tmp_path / f"workspace-{i}" for i in range(10)]
    for directory in directories:
        directory.mkdir()

    def check_all(barrier: threading.Barrier) -> None:
        barrier.wait()
        for directory in directories:
            EventService._prepare_workspace_dir(directory)

    barrier = threading.Barrier(8)
    workers = [threading.Thread(target=check_all, args=(barrier,)) for _ in range(8)]
    with caplog.at_level(logging.WARNING):
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join()

    assert "Failed to initialize git repository" not in caplog.text
    assert all((directory / ".git").is_dir() for directory in directories)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("condenser", "message"),
    [
        (None, "No condenser configured"),
        (NoOpCondenser(), "NoOpCondenser does not handle condensation requests"),
    ],
)
async def test_condense_without_request_handling_condenser_is_refused(
    event_service: EventService, condenser, message: str
) -> None:
    """A condenser that cannot serve a request is the caller's configuration,
    so condense raises CondensationUnavailable (mapped to 409) instead of
    letting LocalConversation's ValueError become a 500."""
    conversation = MagicMock()
    conversation.agent.condenser = condenser
    event_service._conversation = conversation

    with pytest.raises(CondensationUnavailable, match=message):
        await event_service.condense()

    conversation.condense.assert_not_called()


class TestEmitEventFromThreadFailures:
    """Executor failures must surface instead of dying with the future (#4386)."""

    @pytest.mark.asyncio
    async def test_emit_failure_is_logged(
        self, sample_stored_conversation, tmp_path, caplog
    ):
        service = EventService(
            stored=sample_stored_conversation, conversations_dir=tmp_path
        )
        conversation = MagicMock()
        conversation._state = MagicMock()
        conversation._state.__enter__ = MagicMock(return_value=None)
        conversation._state.__exit__ = MagicMock(return_value=False)
        conversation._on_event.side_effect = RuntimeError("disk full")

        service._conversation = conversation
        service._main_loop = asyncio.get_running_loop()

        event = MessageEvent(
            id="emit-failure", source="agent", llm_message=Message(role="assistant")
        )

        with caplog.at_level(logging.ERROR):
            service._emit_event_from_thread(event)
            # Let the executor run and the done-callback fire.
            for _ in range(20):
                await asyncio.sleep(0)

        messages = [record.getMessage() for record in caplog.records]
        assert any("Failed to emit MessageEvent from thread" in m for m in messages), (
            f"emission failure was not surfaced; captured={messages}"
        )
        assert any("disk full" in m for m in messages)

    @pytest.mark.asyncio
    async def test_cancelled_future_is_not_reported(self, caplog):
        """A cancelled emission is not a failure and must not log or raise."""
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        future.cancel()
        # Let the cancellation settle so `cancelled()` is True.
        with suppress(asyncio.CancelledError):
            await future

        with caplog.at_level(logging.ERROR):
            _log_emit_failure("MessageEvent", future)

        assert [record.getMessage() for record in caplog.records] == []

    @pytest.mark.asyncio
    async def test_callback_is_attached_from_the_loop_thread(
        self, sample_stored_conversation, tmp_path
    ):
        """`add_done_callback` must be scheduled with call_soon_threadsafe.

        This helper runs on foreign threads, and attaching directly to an
        already-done future would use plain `call_soon`, which does not wake an
        idle loop.
        """
        service = EventService(
            stored=sample_stored_conversation, conversations_dir=tmp_path
        )
        conversation = MagicMock()
        conversation._state = MagicMock()
        conversation._state.__enter__ = MagicMock(return_value=None)
        conversation._state.__exit__ = MagicMock(return_value=False)
        service._conversation = conversation

        real_loop = asyncio.get_running_loop()
        mock_loop = MagicMock()
        mock_loop.is_running.return_value = True
        finished: asyncio.Future[None] = real_loop.create_future()
        finished.set_result(None)
        mock_loop.run_in_executor.return_value = finished
        service._main_loop = mock_loop

        event = MessageEvent(
            id="thread-safety", source="agent", llm_message=Message(role="assistant")
        )
        service._emit_event_from_thread(event)

        assert mock_loop.call_soon_threadsafe.called, (
            "done-callback must be attached via call_soon_threadsafe"
        )
        scheduled = mock_loop.call_soon_threadsafe.call_args.args
        assert scheduled[0] == finished.add_done_callback


@pytest.mark.asyncio
async def test_confirmation_accept_records_an_approval_only_for_an_admitted_run(
    event_service, tmp_path
):
    conversation = LocalConversation(
        agent=make_agent(), workspace=str(tmp_path), visualizer=None
    )
    [call] = park_batch(conversation, finish_call("call_a"))
    event_service._conversation = conversation
    accept = ConfirmationResponseRequest(accept=True)

    # A click while a run is active is a no-op success, not another approval.
    event_service._run_task = asyncio.create_task(asyncio.Event().wait())
    await event_service.respond_to_confirmation(accept)
    event_service._run_task.cancel()
    with suppress(asyncio.CancelledError):
        await event_service._run_task
    event_service._run_task = None
    # A click refused for capacity (429) is not an approval either.
    event_service._run_semaphore = asyncio.Semaphore(1)
    held = await RunSlot.acquire(event_service._run_semaphore)
    with pytest.raises(ConversationRunLimitExceeded):
        await event_service.respond_to_confirmation(accept)
    assert decisions(conversation) == []
    held.release()

    await event_service.respond_to_confirmation(accept)
    assert event_service._run_task is not None
    await asyncio.wait_for(event_service._run_task, timeout=30)

    assert [(d.decision, d.action_ids) for d in decisions(conversation)] == [
        ("approved", [call.id])
    ]
    assert [
        e.action_id
        for e in conversation.state.events
        if isinstance(e, ObservationEvent)
    ] == [call.id]


@pytest.mark.asyncio
@pytest.mark.timeout(30)
async def test_run_activity_during_approval_and_catalog_read(
    real_conversation_service, tmp_path, monkeypatch
):
    service = real_conversation_service
    (tmp_path / "ws").mkdir()
    info = await start_conversation_with_test_llm(
        service,
        parent_llm=SlowTestLLM.from_messages([text_message("done")], latency_s=0.0),
        workspace_dir=str(tmp_path / "ws"),
        usage_id="approval-admission",
        initial_text=None,
    )
    es = await service.get_event_service(info.id)
    assert es is not None
    conversation = es.get_conversation()
    await es.run_state_op(park_batch, conversation, finish_call("pending"))
    initial = await service.get_conversation(info.id)
    assert initial is not None and initial.run_active is False
    assert (
        initial.execution_status == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
    )

    recording = asyncio.Event()
    release_recording = asyncio.Event()
    reading = asyncio.Event()
    release_reading = asyncio.Event()
    original_state_op = es.run_state_op
    original_catalog = service._catalog_item

    async def hold_approval(fn, *args):
        if fn == conversation.decide_pending_actions:
            recording.set()
            await release_recording.wait()
        return await original_state_op(fn, *args)

    async def hold_catalog(*args):
        item = await original_catalog(*args)
        reading.set()
        await release_reading.wait()
        return item

    monkeypatch.setattr(es, "run_state_op", hold_approval)
    monkeypatch.setattr(service, "_catalog_item", hold_catalog)
    tasks = []
    try:
        first_read = asyncio.create_task(service.get_conversation(info.id))
        tasks.append(first_read)
        await asyncio.wait_for(reading.wait(), timeout=5)
        approval = asyncio.create_task(
            es.respond_to_confirmation(ConfirmationResponseRequest(accept=True))
        )
        tasks.append(approval)
        await asyncio.wait_for(recording.wait(), timeout=5)
        assert es._run_task is None
        release_reading.set()
        during_admission = await first_read
        assert during_admission is not None and during_admission.run_active is True
        assert (
            during_admission.execution_status
            == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        )

        reading.clear()
        release_reading.clear()
        second_read = asyncio.create_task(service.get_conversation(info.id))
        tasks.append(second_read)
        await asyncio.wait_for(reading.wait(), timeout=5)
        release_recording.set()
        await approval
        await es.wait_for_run_completion(timeout=10)
        release_reading.set()
        during_completion = await second_read
        assert during_completion is not None and during_completion.run_active is True
        assert (
            during_completion.execution_status
            == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        )
        settled = await service.get_conversation(info.id)
        assert settled is not None and settled.run_active is False
        [batch] = await service.batch_get_conversations([info.id])
        assert batch is not None and batch.run_active is False
        cached = service._conversation_records[info.id].cached_info
        assert cached is not None and cached.run_active is None
    finally:
        release_recording.set()
        release_reading.set()
        await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_confirmation_reject_records_the_rejection_with_its_reason(
    event_service, tmp_path
):
    conversation = LocalConversation(
        agent=make_agent(), workspace=str(tmp_path), visualizer=None
    )
    [call] = park_batch(conversation, think_call("call_a"))
    event_service._conversation = conversation

    await event_service.respond_to_confirmation(
        ConfirmationResponseRequest(accept=False, reason="Not safe")
    )

    assert [(d.decision, d.action_ids) for d in decisions(conversation)] == [
        ("rejected", [call.id])
    ]
    assert [
        (e.action_id, e.rejection_reason)
        for e in conversation.state.events
        if isinstance(e, UserRejectObservation)
    ] == [(call.id, "Not safe")]


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["pause", "close"])
@pytest.mark.parametrize(
    ("when", "recorded"), [("acquiring", False), ("recording", True)]
)
async def test_confirmation_accept_stopped_before_its_run_runs_nothing(
    event_service, tmp_path, monkeypatch, stop, when, recorded
):
    conversation = LocalConversation(
        agent=make_agent(), workspace=str(tmp_path), visualizer=None
    )
    [call] = park_batch(conversation, finish_call("call_a"))
    event_service._conversation = conversation
    event_service._run_semaphore = asyncio.Semaphore(1)

    def stop_service():
        if stop == "pause":
            event_service._explicit_interrupt_generation += 1
        else:
            event_service._closing = True

    if when == "acquiring":
        acquire = RunSlot.acquire

        async def acquire_then_stop(cls, *args, **kwargs):
            slot = await acquire(*args, **kwargs)
            stop_service()
            return slot

        monkeypatch.setattr(RunSlot, "acquire", classmethod(acquire_then_stop))
    else:
        record = conversation.decide_pending_actions

        def record_then_stop(*args, **kwargs):
            decision = record(*args, **kwargs)
            stop_service()
            return decision

        monkeypatch.setattr(conversation, "decide_pending_actions", record_then_stop)

    await event_service.respond_to_confirmation(
        ConfirmationResponseRequest(accept=True)
    )

    assert event_service._run_task is None
    assert event_service._run_session_slot is None
    assert not event_service._run_semaphore.locked()
    assert [(d.decision, d.action_ids) for d in decisions(conversation)] == (
        [("approved", [call.id])] if recorded else []
    )
    assert not any(isinstance(e, ObservationEvent) for e in conversation.state.events)
    assert (
        conversation.state.execution_status
        == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
    )


@pytest.mark.asyncio
async def test_confirmation_accept_runs_when_the_session_permit_ends_while_recording(
    event_service, tmp_path, monkeypatch
):
    conversation = LocalConversation(
        agent=make_agent(), workspace=str(tmp_path), visualizer=None
    )
    [call] = park_batch(conversation, finish_call("call_a"))
    event_service._conversation = conversation
    event_service._run_semaphore = asyncio.Semaphore(1)
    # A session permit held only by a pin, as a /goal loop holds it between
    # rounds.
    event_service._run_session_slot = await RunSlot.acquire(
        event_service._run_semaphore
    )
    event_service._pin_run_session()
    run_state_op = event_service.run_state_op

    async def record_then_end_session(fn, *args):
        result = await run_state_op(fn, *args)
        if fn == conversation.decide_pending_actions:
            # The session's owner lets go while the approval is recorded.
            event_service._unpin_run_session()
            assert event_service._run_session_slot is None
        return result

    monkeypatch.setattr(event_service, "run_state_op", record_then_end_session)

    await event_service.respond_to_confirmation(
        ConfirmationResponseRequest(accept=True)
    )

    # The run was scheduled under a fresh session handle to the same permit.
    assert event_service._run_task is not None
    assert event_service._run_session_slot is not None
    assert event_service._run_semaphore.locked()
    await asyncio.wait_for(event_service._run_task, timeout=30)

    assert [(d.decision, d.action_ids) for d in decisions(conversation)] == [
        ("approved", [call.id])
    ]
    assert [
        e.action_id
        for e in conversation.state.events
        if isinstance(e, ObservationEvent)
    ] == [call.id]
    assert event_service._run_session_slot is None
    assert not event_service._run_semaphore.locked()
