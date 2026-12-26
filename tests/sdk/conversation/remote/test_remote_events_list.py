"""Tests for RemoteEventsList."""

from datetime import datetime
from unittest.mock import Mock

import httpx
import pytest

from openhands.sdk.conversation.impl.remote_conversation import RemoteEventsList
from openhands.sdk.event.acp_tool_call import ACPToolCallEvent
from openhands.sdk.event.base import Event
from openhands.sdk.event.llm_convertible import MessageEvent
from openhands.sdk.event.streaming_delta import StreamingDeltaEvent
from openhands.sdk.llm import Message, TextContent


@pytest.fixture
def mock_client():
    """Create mock HTTP client."""
    return Mock(spec=httpx.Client)


@pytest.fixture
def conversation_id():
    """Test conversation ID."""
    return "test-conv-id"


def create_mock_event(event_id: str) -> Event:
    """Create a test event."""
    return MessageEvent(
        id=event_id,
        timestamp=datetime.now().isoformat(),
        source="agent",
        llm_message=Message(
            role="assistant", content=[TextContent(text=f"Message {event_id}")]
        ),
    )


def create_mock_api_response(events: list[Event], next_page_id: str | None = None):
    """Create a mock API response."""
    mock_response = Mock()
    mock_response.raise_for_status.return_value = None
    mock_response.json.return_value = {
        "items": [event.model_dump() for event in events],
        "next_page_id": next_page_id,
    }
    return mock_response


def test_remote_events_list_single_page(mock_client, conversation_id):
    """Test loading events from a single page."""
    events = [
        create_mock_event("event-1"),
        create_mock_event("event-2"),
        create_mock_event("event-3"),
    ]

    mock_response = create_mock_api_response(events)
    mock_client.request.return_value = mock_response

    events_list = RemoteEventsList(mock_client, conversation_id)

    assert isinstance(events_list, RemoteEventsList)
    assert len(events_list) == 3
    assert events_list[0].id == "event-1"
    assert events_list[2].id == "event-3"


def test_remote_events_list_pagination(mock_client, conversation_id):
    """Test loading events across multiple pages."""
    page1_events = [create_mock_event("event-1"), create_mock_event("event-2")]
    page2_events = [create_mock_event("event-3"), create_mock_event("event-4")]

    page1_response = create_mock_api_response(page1_events, "page-2")
    page2_response = create_mock_api_response(page2_events)

    mock_client.request.side_effect = [page1_response, page2_response]

    events_list = RemoteEventsList(mock_client, conversation_id)

    assert len(events_list) == 4
    assert events_list[0].id == "event-1"
    assert events_list[3].id == "event-4"
    assert mock_client.request.call_count == 2


def test_remote_events_list_indexing_and_slicing(mock_client, conversation_id):
    """Test list-like indexing and slicing operations."""
    events = [
        create_mock_event("event-1"),
        create_mock_event("event-2"),
        create_mock_event("event-3"),
    ]

    mock_response = create_mock_api_response(events)
    mock_client.request.return_value = mock_response

    events_list = RemoteEventsList(mock_client, conversation_id)

    # Positive and negative indexing
    assert events_list[0].id == "event-1"
    assert events_list[-1].id == "event-3"

    # Slicing
    slice_result = events_list[1:3]
    assert len(slice_result) == 2
    assert slice_result[0].id == "event-2"

    # Iteration
    assert [e.id for e in events_list] == ["event-1", "event-2", "event-3"]


def test_remote_events_list_add_event_deduplication(mock_client, conversation_id):
    """Test adding events with automatic deduplication."""
    mock_response = create_mock_api_response([])
    mock_client.request.return_value = mock_response

    events_list = RemoteEventsList(mock_client, conversation_id)

    event = create_mock_event("new-event")
    events_list.add_event(event)
    assert len(events_list) == 1

    # Adding duplicate should be ignored
    events_list.add_event(event)
    assert len(events_list) == 1

    # Adding event with same ID should be ignored
    duplicate = create_mock_event("new-event")
    events_list.add_event(duplicate)
    assert len(events_list) == 1
    assert events_list[0] != duplicate
    assert events_list[0] == event


def test_remote_events_list_callback_integration(mock_client, conversation_id):
    """Test callback integration for event streaming."""
    mock_response = create_mock_api_response([])
    mock_client.request.return_value = mock_response

    events_list = RemoteEventsList(mock_client, conversation_id)
    callback = events_list.create_default_callback()

    test_event = create_mock_event("callback-event")
    callback(test_event)

    # Default callback should add event to the list
    assert len(events_list) == 1
    assert events_list[0].id == "callback-event"


def test_remote_events_list_callback_skips_streaming_deltas(
    mock_client, conversation_id
):
    """Streamed deltas are transient: the server never stores them, so the
    default callback must keep them out of the cached events."""
    mock_client.request.return_value = create_mock_api_response([])

    events_list = RemoteEventsList(mock_client, conversation_id)
    callback = events_list.create_default_callback()

    callback(StreamingDeltaEvent(content="Hel"))
    callback(StreamingDeltaEvent(content="lo"))
    callback(create_mock_event("message-event"))

    assert [e.id for e in events_list] == ["message-event"]


def test_remote_events_list_api_error(mock_client, conversation_id):
    """Test error propagation when API calls fail."""
    mock_request = Mock()
    mock_error_response = Mock()
    mock_error_response.status_code = 500

    mock_response = Mock()
    mock_response.raise_for_status.side_effect = httpx.HTTPStatusError(
        "API Error", request=mock_request, response=mock_error_response
    )
    mock_client.request.return_value = mock_response

    with pytest.raises(httpx.HTTPStatusError):
        RemoteEventsList(mock_client, conversation_id)


def test_remote_events_list_empty(mock_client, conversation_id):
    """Test handling of empty event lists."""
    mock_response = create_mock_api_response([])
    mock_client.request.return_value = mock_response

    events_list = RemoteEventsList(mock_client, conversation_id)

    assert len(events_list) == 0
    assert list(events_list) == []

    with pytest.raises(IndexError):
        _ = events_list[0]


def test_remote_events_list_maintains_timestamp_order(mock_client, conversation_id):
    """Test that events are inserted in sorted order by timestamp.

    This tests the fix for the race condition where WebSocket might deliver
    events out of order (e.g., ActionEvent arriving before MessageEvent).
    """
    mock_response = create_mock_api_response([])
    mock_client.request.return_value = mock_response

    events_list = RemoteEventsList(mock_client, conversation_id)

    # Create events with specific timestamps (out of order)
    event1 = MessageEvent(
        id="event-1",
        timestamp="2024-01-01T10:00:00",  # First chronologically
        source="user",
        llm_message=Message(role="user", content=[TextContent(text="Hello")]),
    )
    event2 = MessageEvent(
        id="event-2",
        timestamp="2024-01-01T10:00:02",  # Third chronologically
        source="agent",
        llm_message=Message(role="assistant", content=[TextContent(text="Response")]),
    )
    event3 = MessageEvent(
        id="event-3",
        timestamp="2024-01-01T10:00:01",  # Second chronologically
        source="agent",
        llm_message=Message(role="assistant", content=[TextContent(text="Action")]),
    )

    # Add events in wrong order (simulating WebSocket out-of-order delivery)
    events_list.add_event(event2)  # Add third event first
    events_list.add_event(event1)  # Add first event second
    events_list.add_event(event3)  # Add second event last

    # Events should be sorted by timestamp regardless of insertion order
    assert len(events_list) == 3
    assert events_list[0].id == "event-1"  # 10:00:00
    assert events_list[1].id == "event-3"  # 10:00:01
    assert events_list[2].id == "event-2"  # 10:00:02


def test_remote_events_list_timestamp_order_with_existing_events(
    mock_client, conversation_id
):
    """Test that new events are inserted in correct position among existing events."""
    # Start with some events already loaded
    initial_events: list[Event] = [
        MessageEvent(
            id="initial-1",
            timestamp="2024-01-01T10:00:00",
            source="user",
            llm_message=Message(role="user", content=[TextContent(text="First")]),
        ),
        MessageEvent(
            id="initial-2",
            timestamp="2024-01-01T10:00:02",
            source="agent",
            llm_message=Message(role="assistant", content=[TextContent(text="Third")]),
        ),
    ]

    mock_response = create_mock_api_response(initial_events)
    mock_client.request.return_value = mock_response

    events_list = RemoteEventsList(mock_client, conversation_id)
    assert len(events_list) == 2

    # Add an event that should be inserted in the middle
    middle_event = MessageEvent(
        id="middle",
        timestamp="2024-01-01T10:00:01",  # Between initial-1 and initial-2
        source="agent",
        llm_message=Message(role="assistant", content=[TextContent(text="Middle")]),
    )
    events_list.add_event(middle_event)

    assert len(events_list) == 3
    assert events_list[0].id == "initial-1"
    assert events_list[1].id == "middle"
    assert events_list[2].id == "initial-2"


def test_remote_events_list_identical_timestamps_stable_order(
    mock_client, conversation_id
):
    """Test that events with identical timestamps maintain insertion order."""
    mock_response = create_mock_api_response([])
    mock_client.request.return_value = mock_response

    events_list = RemoteEventsList(mock_client, conversation_id)

    # Create events with identical timestamps
    same_timestamp = "2024-01-01T10:00:00"
    event1 = MessageEvent(
        id="event-1",
        timestamp=same_timestamp,
        source="user",
        llm_message=Message(role="user", content=[TextContent(text="First")]),
    )
    event2 = MessageEvent(
        id="event-2",
        timestamp=same_timestamp,
        source="agent",
        llm_message=Message(role="assistant", content=[TextContent(text="Second")]),
    )
    event3 = MessageEvent(
        id="event-3",
        timestamp=same_timestamp,
        source="agent",
        llm_message=Message(role="assistant", content=[TextContent(text="Third")]),
    )

    # Add events in order
    events_list.add_event(event1)
    events_list.add_event(event2)
    events_list.add_event(event3)

    # Events with identical timestamps should maintain insertion order.
    # bisect_right ensures new events are inserted after existing ones
    # with the same timestamp.
    assert len(events_list) == 3
    assert events_list[0].id == "event-1"
    assert events_list[1].id == "event-2"
    assert events_list[2].id == "event-3"


def create_acp_tool_call_event(
    tool_call_id: str,
    status: str | None,
    raw_output: str | None = None,
    *,
    is_error: bool = False,
) -> ACPToolCallEvent:
    """Create a test ACPToolCallEvent."""
    return ACPToolCallEvent(
        tool_call_id=tool_call_id,
        title="Calculate",
        status=status,
        raw_output=raw_output,
        is_error=is_error,
    )


def _acp_events_for_call(
    events_list: RemoteEventsList, tool_call_id: str
) -> list[ACPToolCallEvent]:
    return [
        event
        for event in events_list
        if isinstance(event, ACPToolCallEvent) and event.tool_call_id == tool_call_id
    ]


@pytest.mark.parametrize(
    ("terminal_status", "raw_output", "is_error"),
    [
        ("completed", "42", False),
        ("failed", "boom", True),
    ],
)
def test_reconcile_partial_pagination_preserves_terminal_acp_tool_call(
    terminal_status: str, raw_output: str, is_error: bool
):
    """Replaying a start event when a later reconcile page fails must keep
    the cached terminal ACP call and output intact."""
    history: list[Event] = [
        create_acp_tool_call_event(str(i), "completed") for i in range(99)
    ]
    start = create_acp_tool_call_event("calc", "in_progress")
    end = create_acp_tool_call_event(
        "calc", terminal_status, raw_output, is_error=is_error
    )

    def handle_search(request: httpx.Request) -> httpx.Response:
        if "page_id" in request.url.params:
            return httpx.Response(503)
        return httpx.Response(
            200,
            json={
                "items": [e.model_dump(mode="json") for e in history[:100]],
                "next_page_id": end.id if len(history) > 100 else None,
            },
        )

    with httpx.Client(
        base_url="https://example.invalid",
        transport=httpx.MockTransport(handle_search),
    ) as client:
        events_list = RemoteEventsList(client, "demo")
        for event in (start, end):
            history.append(event)
            events_list.add_event(event)

        added = events_list.reconcile()

        assert added == 0
        cached = _acp_events_for_call(events_list, "calc")
        assert [(e.status, e.raw_output) for e in cached] == [
            (terminal_status, raw_output)
        ]


@pytest.mark.parametrize(
    ("terminal_status", "raw_output", "is_error"),
    [
        ("completed", "42", False),
        ("failed", "boom", True),
    ],
)
def test_reconcile_full_pagination_unchanged_acp_history_returns_zero(
    terminal_status: str, raw_output: str, is_error: bool
):
    """Reconciling unchanged paginated history with a merged ACP tool call
    must report zero new events when all pages succeed."""
    history: list[Event] = [
        create_acp_tool_call_event(str(i), "completed") for i in range(99)
    ]
    start = create_acp_tool_call_event("calc", "in_progress")
    end = create_acp_tool_call_event(
        "calc", terminal_status, raw_output, is_error=is_error
    )

    def handle_search(request: httpx.Request) -> httpx.Response:
        if "page_id" in request.url.params:
            return httpx.Response(
                200,
                json={
                    "items": [e.model_dump(mode="json") for e in history[100:]],
                    "next_page_id": None,
                },
            )
        return httpx.Response(
            200,
            json={
                "items": [e.model_dump(mode="json") for e in history[:100]],
                "next_page_id": end.id if len(history) > 100 else None,
            },
        )

    with httpx.Client(
        base_url="https://example.invalid",
        transport=httpx.MockTransport(handle_search),
    ) as client:
        events_list = RemoteEventsList(client, "demo")
        for event in (start, end):
            history.append(event)
            events_list.add_event(event)

        added = events_list.reconcile()

        assert added == 0
        cached = _acp_events_for_call(events_list, "calc")
        assert [(e.status, e.raw_output) for e in cached] == [
            (terminal_status, raw_output)
        ]


@pytest.mark.parametrize("delivery", ["add_event", "reconcile"])
@pytest.mark.parametrize("replay_same_id", [True, False])
@pytest.mark.parametrize(
    ("terminal_status", "raw_output", "is_error"),
    [
        ("completed", "42", False),
        ("failed", "boom", True),
    ],
)
def test_non_terminal_acp_event_does_not_overwrite_terminal_cached_call(
    delivery: str,
    replay_same_id: bool,
    terminal_status: str,
    raw_output: str,
    is_error: bool,
):
    """A non-terminal ACP event (replayed or unseen ID) must not overwrite an
    already-cached terminal event via either add_event() or reconcile()."""
    server_events: list[Event] = []

    def handle_search(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "items": [e.model_dump(mode="json") for e in server_events],
                "next_page_id": None,
            },
        )

    start = create_acp_tool_call_event("calc", "in_progress")
    end = create_acp_tool_call_event(
        "calc", terminal_status, raw_output, is_error=is_error
    )

    with httpx.Client(
        base_url="https://example.invalid",
        transport=httpx.MockTransport(handle_search),
    ) as client:
        events_list = RemoteEventsList(client, "demo")
        events_list.add_event(start)
        events_list.add_event(end)

        incoming = (
            start
            if replay_same_id
            else create_acp_tool_call_event("calc", "in_progress")
        )

        if delivery == "add_event":
            events_list.add_event(incoming)
        else:
            server_events.append(incoming)
            assert events_list.reconcile() == 0

        cached = _acp_events_for_call(events_list, "calc")
        assert [(e.status, e.raw_output) for e in cached] == [
            (terminal_status, raw_output)
        ]


def test_acp_tool_calls_progress_and_distinct_ids_stay_separate():
    """New ACP tool calls collapse start->terminal in place while distinct
    tool_call_ids remain separate entries."""
    server_events: list[Event] = []

    def handle_search(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "items": [e.model_dump(mode="json") for e in server_events],
                "next_page_id": None,
            },
        )

    with httpx.Client(
        base_url="https://example.invalid",
        transport=httpx.MockTransport(handle_search),
    ) as client:
        events_list = RemoteEventsList(client, "demo")

        # Call 1: pending -> in_progress -> completed via add_event
        events_list.add_event(create_acp_tool_call_event("call-1", "pending"))
        events_list.add_event(create_acp_tool_call_event("call-1", "in_progress"))
        events_list.add_event(create_acp_tool_call_event("call-1", "completed", "ok"))

        # Call 2: in_progress -> failed via add_event
        events_list.add_event(create_acp_tool_call_event("call-2", "in_progress"))
        events_list.add_event(
            create_acp_tool_call_event("call-2", "failed", "err", is_error=True)
        )

        # Call 3: starts via add_event, finishes via reconcile
        call3_start = create_acp_tool_call_event("call-3", "in_progress")
        call3_end = create_acp_tool_call_event("call-3", "completed", "done")
        events_list.add_event(call3_start)
        server_events.extend([call3_start, call3_end])

        assert events_list.reconcile() == 1
        assert events_list.reconcile() == 0

        assert len(events_list) == 3
        assert [
            (e.tool_call_id, e.status, e.raw_output)
            for e in events_list
            if isinstance(e, ACPToolCallEvent)
        ] == [
            ("call-1", "completed", "ok"),
            ("call-2", "failed", "err"),
            ("call-3", "completed", "done"),
        ]
