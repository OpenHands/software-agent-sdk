from openhands.sdk.context.view.manipulation_indices import ManipulationIndices
from openhands.sdk.context.view.properties.observation_uniqueness import (
    ObservationUniquenessProperty,
)
from openhands.sdk.event import AgentErrorEvent
from tests.sdk.context.view.conftest import (
    create_action_event,
    create_observation_event,
)


def test_enforce_drops_late_observation_after_agent_error() -> None:
    property = ObservationUniquenessProperty()
    action = create_action_event("response_1", "call_1", "terminal")
    error = AgentErrorEvent(
        error="A restart occurred while this tool was in progress.",
        tool_name=action.tool_name,
        tool_call_id=action.tool_call_id,
    )
    late_observation = create_observation_event(action)
    events = [action, error, late_observation]

    assert property.enforce(events, events) == {late_observation.id}


def test_enforce_no_duplicates_returns_empty() -> None:
    property = ObservationUniquenessProperty()
    action = create_action_event("response_1", "call_1")
    events = [action, create_observation_event(action)]

    assert property.enforce(events, events) == set()
    assert property.manipulation_indices(events) == ManipulationIndices.complete(events)


def test_manipulation_indices_warns_but_does_not_crash_on_duplicates(caplog) -> None:
    property = ObservationUniquenessProperty()
    action = create_action_event("response_1", "call_1")
    events = [
        action,
        create_observation_event(action),
        create_observation_event(action),
    ]

    with caplog.at_level("WARNING"):
        indices = property.manipulation_indices(events)

    assert indices == ManipulationIndices.complete(events)
    assert any("call_1" in rec.message for rec in caplog.records)
