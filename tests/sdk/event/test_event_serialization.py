"""Comprehensive tests for event serialization and deserialization."""

import json
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import ValidationError

from openhands.sdk.conversation.event_store import EventLog
from openhands.sdk.event import (
    ActionEvent,
    AgentErrorEvent,
    Condensation,
    CondensationRequest,
    Event,
    MessageEvent,
    ObservationEvent,
    SystemPromptEvent,
)
from openhands.sdk.event.error_classification import FailureKind
from openhands.sdk.io.local import LocalFileStore
from openhands.sdk.llm import (
    Message,
    MessageToolCall,
    TextContent,
)
from openhands.sdk.tool import Action, Observation


class EventSerializationMockEvent(Event):
    test_field: str = "test_value"


class EventsSerializationMockAction(Action):
    """Mock action for testing."""

    def execute(self) -> "EventsSerializationMockObservation":
        return EventsSerializationMockObservation(
            content=[TextContent(text="mock result")]
        )


class EventsSerializationMockObservation(Observation):
    """Mock observation for testing."""

    pass


def test_event_base_serialization() -> None:
    """Test basic Event serialization/deserialization."""
    event = EventSerializationMockEvent(source="agent", test_field="custom_value")

    json_data = event.model_dump_json()
    deserialized = EventSerializationMockEvent.model_validate_json(json_data)
    assert deserialized == event


def test_system_prompt_event_serialization() -> None:
    """Test SystemPromptEvent serialization/deserialization."""
    event = SystemPromptEvent(
        system_prompt=TextContent(text="You are a helpful assistant"), tools=[]
    )

    json_data = event.model_dump_json()
    deserialized = SystemPromptEvent.model_validate_json(json_data)
    assert deserialized == event


def test_action_event_serialization() -> None:
    """Test ActionEvent serialization/deserialization."""
    action = EventsSerializationMockAction()
    tool_call = MessageToolCall(
        id="call_123",
        name="mock_tool",
        arguments="{}",
        origin="completion",
    )
    event = ActionEvent(
        thought=[TextContent(text="I need to do something")],
        action=action,
        tool_name="mock_tool",
        tool_call_id="call_123",
        tool_call=tool_call,
        llm_response_id="response_456",
    )

    json_data = event.model_dump_json()
    deserialized = ActionEvent.model_validate_json(json_data)

    # Check that the core fields are preserved
    assert deserialized.id == event.id
    assert deserialized.timestamp == event.timestamp
    assert deserialized.source == event.source
    assert deserialized.thought == event.thought
    assert deserialized.tool_name == event.tool_name
    assert deserialized.tool_call_id == event.tool_call_id
    assert deserialized.tool_call == event.tool_call
    assert deserialized.llm_response_id == event.llm_response_id
    # Action is deserialized as Action, so we can't check exact equality


def test_observation_event_serialization() -> None:
    """Test ObservationEvent serialization/deserialization."""
    observation = EventsSerializationMockObservation(
        content=[TextContent(text="test result")]
    )
    event = ObservationEvent(
        observation=observation,
        action_id="action_123",
        tool_name="mock_tool",
        tool_call_id="call_123",
    )

    json_data = event.model_dump_json()
    deserialized = ObservationEvent.model_validate_json(json_data)

    # Check that the core fields are preserved
    assert deserialized.id == event.id
    assert deserialized.timestamp == event.timestamp
    assert deserialized.source == event.source
    assert deserialized.action_id == event.action_id
    assert deserialized.tool_name == event.tool_name
    assert deserialized.tool_call_id == event.tool_call_id
    # Observation is deserialized as Observation, so we can't check exact equality


def test_message_event_serialization() -> None:
    """Test MessageEvent serialization/deserialization."""
    from openhands.sdk.llm import Message

    llm_message = Message(
        role="user",
        content=[TextContent(text="Hello, world!")],
    )
    event = MessageEvent(source="user", llm_message=llm_message)

    json_data = event.model_dump_json()
    deserialized = MessageEvent.model_validate_json(json_data)
    assert deserialized == event


def test_agent_error_event_serialization() -> None:
    """Test AgentErrorEvent serialization/deserialization."""
    event = AgentErrorEvent(
        error="Something went wrong", tool_call_id="call_001", tool_name="test_tool"
    )

    json_data = event.model_dump_json()
    assert {"action_id", "cancelled"}.isdisjoint(json.loads(json_data))
    deserialized = AgentErrorEvent.model_validate_json(json_data)
    assert deserialized == event
    assert "cancelled" not in event.model_dump()
    with pytest.raises(ValidationError, match="valid boolean"):
        AgentErrorEvent.model_validate({**event.model_dump(), "cancelled": 1})


def test_agent_error_cancellation_survives_reload_without_changing_llm_text(
    tmp_path: Path,
) -> None:
    event = AgentErrorEvent(
        error="Tool call cancelled by interrupt.",
        tool_call_id="call_001",
        tool_name="test_tool",
        action_id="native_action",
    )
    cancelled = event.model_copy(update={"id": str(uuid4()), "cancelled": True})
    store = LocalFileStore(str(tmp_path))
    log = EventLog(store)
    log.append(event)
    log.append(cancelled)

    ordinary, interrupted = EventLog(store)
    assert isinstance(ordinary, AgentErrorEvent)
    assert isinstance(interrupted, AgentErrorEvent)
    assert not ordinary.cancelled
    assert interrupted.cancelled
    assert interrupted.model_dump()["cancelled"] is True
    assert ordinary.to_llm_message() == interrupted.to_llm_message()


@pytest.mark.parametrize("recovery_reason", [None, "server_restart"])
@pytest.mark.parametrize("action_id", [None, "native_action"])
def test_agent_error_provenance_survives_event_log_round_trip(
    tmp_path: Path, recovery_reason: str | None, action_id: str | None
) -> None:
    payload = {
        "kind": "AgentErrorEvent",
        "source": "agent",
        "error": "Interrupted execution",
        "tool_call_id": "call_001",
        "tool_name": "test_tool",
        "classification": {"kind": "internal", "retryable": False},
    }
    if recovery_reason is not None:
        payload["recovery_reason"] = recovery_reason
    if action_id is not None:
        payload["action_id"] = action_id
    event = Event.model_validate_json(json.dumps(payload))
    assert isinstance(event, AgentErrorEvent)
    assert event.recovery_reason == recovery_reason
    assert event.action_id == action_id
    assert ("action_id" in event.model_dump()) == (action_id is not None)

    store = LocalFileStore(str(tmp_path))
    log = EventLog(store)
    log.append(event)
    del log
    restored = EventLog(store)[0]

    assert isinstance(restored, AgentErrorEvent)
    assert restored == event
    assert restored.recovery_reason == recovery_reason
    assert restored.action_id == action_id
    assert restored.classification is not None
    assert restored.classification.kind == FailureKind.INTERNAL
    assert restored.classification.retryable is False


@pytest.mark.parametrize("action_id", [None, "owned_action"])
@pytest.mark.parametrize("cancelled", [False, True])
def test_read_optional_tool_error_fields(
    action_id: str | None, cancelled: bool
) -> None:
    payload = {
        "kind": "AgentErrorEvent",
        "tool_name": "tool",
        "tool_call_id": "call",
        "error": "failed",
        "action_id": action_id,
        "cancelled": cancelled,
    }
    event = Event.model_validate_json(json.dumps(payload))
    assert isinstance(event, AgentErrorEvent)
    assert event.action_id == action_id
    assert event.cancelled is cancelled
    dumped = event.model_dump(mode="json")
    assert dumped.get("action_id") == action_id
    assert ("action_id" in dumped) == (action_id is not None)
    assert ("cancelled" in dumped) == cancelled


@pytest.mark.parametrize(
    "invalid_fields",
    [
        {"action_id": 1},
        {"action_id": True},
        {"action_id": b"owned_action"},
        {"cancelled": 1},
        {"cancelled": "true"},
        {"cancelled": None},
        {"unknown_field": True},
    ],
)
def test_reject_invalid_optional_tool_error_fields(invalid_fields: dict) -> None:
    with pytest.raises(ValidationError):
        Event.model_validate(
            {
                "kind": "AgentErrorEvent",
                "tool_name": "tool",
                "tool_call_id": "call",
                "error": "failed",
                **invalid_fields,
            }
        )


def test_condensation_serialization() -> None:
    """Test Condensation serialization/deserialization."""
    event = Condensation(
        summary="This is a summary",
        forgotten_event_ids={"event1", "event2", "event3", "event4", "event5"},
        llm_response_id="condensation_response_1",
    )

    # Serialize
    json_data = event.model_dump_json()
    deserialized = Condensation.model_validate_json(json_data)
    assert deserialized == event


def test_condensation_deserializes_from_list_format() -> None:
    """Backward compat: old persisted data stored forgotten_event_ids as a list."""
    event = Condensation(
        summary="summary",
        forgotten_event_ids={"id1", "id2"},
        llm_response_id="resp_1",
    )
    raw = json.loads(event.model_dump_json())

    # Simulate the old persisted format: a JSON array (list) of IDs
    raw["forgotten_event_ids"] = ["id1", "id2"]
    deserialized = Condensation.model_validate(raw)

    assert deserialized.forgotten_event_ids == {"id1", "id2"}
    assert isinstance(deserialized.forgotten_event_ids, set)


def test_condensation_request_serialization() -> None:
    """Test CondensationRequest serialization/deserialization."""
    event = CondensationRequest()

    json_data = event.model_dump_json()
    deserialized = CondensationRequest.model_validate_json(json_data)
    assert deserialized == event


def test_extra_fields_forbidden():
    """Test that extra fields are forbidden in events."""
    data_with_extra = {
        "type": "SystemPromptEvent",
        "source": "agent",
        "id": "test-id",
        "timestamp": "2023-01-01T00:00:00",
        "system_prompt": {"text": "Test"},
        "tools": [],
        "extra_field": "should_not_be_allowed",
    }

    with pytest.raises(ValidationError) as exc_info:
        SystemPromptEvent.model_validate(data_with_extra)

    assert "extra_forbidden" in str(exc_info.value)


def test_event_deserialize():
    original = MessageEvent(
        source="user",
        llm_message=Message(
            role="user",
            content=[TextContent(text="Hello There!")],
        ),
        activated_skills=[],
        extended_content=[],
    )
    dumped = original.model_dump_json()
    loaded = Event.model_validate_json(dumped)
    assert loaded == original
