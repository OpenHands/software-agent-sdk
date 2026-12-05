import pytest

from openhands.sdk.context.view import (
    ObservationDisposition,
    View,
    get_observation_dispositions,
)
from openhands.sdk.conversation.state import ConversationState
from openhands.sdk.event import (
    AgentErrorEvent,
    Event,
    ObservationBaseEvent,
    PauseEvent,
    UserRejectObservation,
)
from openhands.sdk.event.error_classification import ErrorClassification, FailureKind
from tests.sdk.context.view.conftest import (
    create_action_event,
    create_observation_event,
    message_event,
)


@pytest.mark.parametrize("recovery_first", [True, False])
def test_disposition_agrees_with_view_without_mutating_events(recovery_first):
    action = create_action_event("response_1", "call_1")
    recovery = AgentErrorEvent(
        error="Interrupted tool execution",
        tool_name=action.tool_name,
        tool_call_id=action.tool_call_id,
        recovery_reason="server_restart",
        classification=ErrorClassification(kind=FailureKind.INTERNAL, retryable=False),
    )
    observation = create_observation_event(action.tool_call_id).model_copy(
        update={"action_id": action.id}
    )
    first, second = (
        (recovery, observation) if recovery_first else (observation, recovery)
    )
    third = create_observation_event(
        action.tool_call_id, "Another late result"
    ).model_copy(update={"action_id": action.id})
    events: list[Event] = [
        message_event("Run the tool"),
        action,
        first,
        PauseEvent(),
        second,
        third,
    ]
    original = [event.model_dump_json() for event in events]
    view = View.from_events(events)
    original_view = list(view.events)

    dispositions = get_observation_dispositions(iter(events))

    assert dispositions == (
        ObservationDisposition(action.tool_call_id, first.id, (second.id, third.id)),
    )
    assert [
        event.id for event in view.events if isinstance(event, ObservationBaseEvent)
    ] == [dispositions[0].canonical_event_id]
    assert view.events == original_view
    assert [event.model_dump_json() for event in events] == original


def test_disposition_keeps_single_observations_rejections_and_internal_errors():
    actions = [create_action_event(f"response_{i}", f"call_{i}") for i in range(3)]
    observation = create_observation_event(actions[0].tool_call_id).model_copy(
        update={"action_id": actions[0].id}
    )
    rejection = UserRejectObservation(
        tool_name=actions[1].tool_name,
        tool_call_id=actions[1].tool_call_id,
        action_id=actions[1].id,
    )
    error = AgentErrorEvent(
        error="A restart occurred while this tool was in progress.",
        tool_name=actions[2].tool_name,
        tool_call_id=actions[2].tool_call_id,
        classification=ErrorClassification(kind=FailureKind.INTERNAL, retryable=False),
    )
    outcomes = [observation, rejection, error]
    events = [event for pair in zip(actions, outcomes, strict=True) for event in pair]

    dispositions = get_observation_dispositions(events)

    assert error.recovery_reason is None
    assert dispositions == tuple(
        ObservationDisposition(outcome.tool_call_id, outcome.id, ())
        for outcome in outcomes
    )
    assert [
        event.id
        for event in View.from_events(events).events
        if isinstance(event, ObservationBaseEvent)
    ] == [disposition.canonical_event_id for disposition in dispositions]
    assert get_observation_dispositions(actions) == ()


def test_same_provider_id_does_not_open_a_cut_between_native_outcomes():
    first = create_action_event("response", "shared_call")
    second = create_action_event("response", "shared_call")
    error = AgentErrorEvent(
        action_id=first.id,
        parent_id=second.id,
        tool_name=first.tool_name,
        tool_call_id=first.tool_call_id,
        error="failed",
    )
    observation = create_observation_event(second)
    events = [first, second, error, observation]

    assert ConversationState.get_unmatched_actions(events[:-1]) == [second]
    view = View.from_events(events)
    assert view.events == events
    assert view.manipulation_indices == {0, 4}


@pytest.mark.parametrize("legacy_parent_is_recovery", [False, True])
def test_legacy_parent_is_only_action_evidence_for_restart_recovery(
    legacy_parent_is_recovery: bool,
):
    first = create_action_event("response", "shared_call")
    second = create_action_event("response", "shared_call")
    error = AgentErrorEvent(
        parent_id=second.id,
        tool_name=first.tool_name,
        tool_call_id=first.tool_call_id,
        error="failed",
        recovery_reason="server_restart" if legacy_parent_is_recovery else None,
    )
    observation = create_observation_event(second)
    events = [first, second, error, observation]

    dispositions = get_observation_dispositions(events)
    if legacy_parent_is_recovery:
        assert dispositions == (
            ObservationDisposition(error.tool_call_id, error.id, (observation.id,)),
        )
        assert ConversationState.get_unmatched_actions(events) == [first]
    else:
        assert dispositions == (
            ObservationDisposition(error.tool_call_id, error.id, ()),
            ObservationDisposition(observation.tool_call_id, observation.id, ()),
        )
        assert ConversationState.get_unmatched_actions(events) == []


def test_error_with_missing_explicit_target_does_not_pair_by_provider_id():
    action = create_action_event("response", "shared_call")
    error = AgentErrorEvent(
        action_id="missing",
        tool_name=action.tool_name,
        tool_call_id=action.tool_call_id,
        error="failed",
    )
    observation = create_observation_event(action)
    events = [action, error, observation]

    assert ConversationState.get_unmatched_actions(events[:-1]) == [action]
    assert View.from_events(events).events == [action, observation]


@pytest.mark.parametrize("prior_completed", [False, True])
def test_legacy_error_with_reused_id_across_responses(prior_completed: bool):
    first = create_action_event("response_1", "shared_call")
    second = create_action_event("response_2", "shared_call")
    error = AgentErrorEvent(
        tool_name=second.tool_name,
        tool_call_id=second.tool_call_id,
        error="failed",
    )
    events: list[Event] = [first]
    if prior_completed:
        events.append(create_observation_event(first))
    observation = create_observation_event(second)
    events.extend((second, error, observation))

    dispositions = get_observation_dispositions(events)
    if prior_completed:
        assert dispositions[-1] == ObservationDisposition(
            error.tool_call_id, error.id, (observation.id,)
        )
    else:
        assert dispositions == (
            ObservationDisposition(error.tool_call_id, error.id, ()),
            ObservationDisposition(observation.tool_call_id, observation.id, ()),
        )
        assert ConversationState.get_unmatched_actions(events) == []
