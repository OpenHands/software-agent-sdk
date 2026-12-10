"""Tests for ToolCallMatchingProperty.

This module tests that actions and observations are properly paired by tool_call_id.
The property ensures unmatched actions and observations are filtered out.
"""

from unittest.mock import create_autospec

from openhands.sdk.context.view import View
from openhands.sdk.context.view.manipulation_indices import ManipulationIndices
from openhands.sdk.context.view.properties.tool_call_matching import (
    ToolCallMatchingProperty,
)
from openhands.sdk.event.base import LLMConvertibleEvent
from openhands.sdk.event.llm_convertible import (
    ActionEvent,
    AgentErrorEvent,
    ObservationEvent,
    UserRejectObservation,
)
from tests.sdk.context.view.conftest import (
    create_action_event,
    create_observation_event,
)
from tests.sdk.context.view.properties.conftest import (
    create_action_event_with_none_action,
    message_event,
)


class TestToolCallMatchingBase:
    """Base class for ToolCallMatchingProperty test suites."""

    def setup_method(self) -> None:
        """Set up test fixtures."""
        self.property = ToolCallMatchingProperty()


class TestToolCallMatchingPropertyEnforcement(TestToolCallMatchingBase):
    """Tests for the enforce method of ToolCallMatchingProperty."""

    def test_empty_list(self) -> None:
        """Test enforce with empty event list."""
        result = self.property.enforce([], [])
        assert result == set()

    def test_no_tool_events(self) -> None:
        """Test enforce with no tool events."""
        message1 = message_event("First message")
        message2 = message_event("Second message")

        events: list[LLMConvertibleEvent] = [message1, message2]
        result = self.property.enforce(events, events)

        # No tool events, nothing to remove
        assert result == set()

    def test_matched_pairs(self) -> None:
        """Test enforce with matched tool call pairs."""
        message = message_event("Test message")

        # Matched pair 1
        action_event_1 = create_autospec(ActionEvent, instance=True)
        action_event_1.tool_call_id = "call_1"
        action_event_1.id = "action_1"
        action_event_1.llm_response_id = "response_1"

        observation_event_1 = create_autospec(ObservationEvent, instance=True)
        observation_event_1.tool_call_id = "call_1"
        observation_event_1.id = "obs_1"
        observation_event_1.action_id = action_event_1.id

        # Matched pair 2
        action_event_2 = create_autospec(ActionEvent, instance=True)
        action_event_2.tool_call_id = "call_2"
        action_event_2.id = "action_2"
        action_event_2.llm_response_id = "response_2"

        observation_event_2 = create_autospec(ObservationEvent, instance=True)
        observation_event_2.tool_call_id = "call_2"
        observation_event_2.id = "obs_2"
        observation_event_2.action_id = action_event_2.id

        events: list[LLMConvertibleEvent] = [
            message,
            action_event_1,
            observation_event_1,
            action_event_2,
            observation_event_2,
        ]

        result = self.property.enforce(events, events)

        # All events should be kept (all tool calls are matched)
        assert result == set()
        assert action_event_1.id not in result
        assert observation_event_1.id not in result

    def test_unmatched_action(self) -> None:
        """Test enforce with unmatched ActionEvent."""
        message = message_event("Test message")

        # Matched pair
        action_event_matched = create_autospec(ActionEvent, instance=True)
        action_event_matched.tool_call_id = "call_1"
        action_event_matched.id = "action_1"
        action_event_matched.llm_response_id = "response_1"

        observation_event_matched = create_autospec(ObservationEvent, instance=True)
        observation_event_matched.tool_call_id = "call_1"
        observation_event_matched.id = "obs_1"
        observation_event_matched.action_id = action_event_matched.id

        # Unmatched ActionEvent
        action_event_unmatched = create_autospec(ActionEvent, instance=True)
        action_event_unmatched.tool_call_id = "call_2"
        action_event_unmatched.id = "action_2"
        action_event_unmatched.llm_response_id = "response_2"

        events: list[LLMConvertibleEvent] = [
            message,
            action_event_matched,
            observation_event_matched,
            action_event_unmatched,
        ]

        result = self.property.enforce(events, events)

        # Should keep: message, matched pair
        # Should remove: unmatched ActionEvent
        assert result == {action_event_unmatched.id}

    def test_unmatched_observation(self) -> None:
        """Test enforce with unmatched ObservationEvent."""
        message = message_event("Test message")

        # Matched pair
        action_event_matched = create_autospec(ActionEvent, instance=True)
        action_event_matched.tool_call_id = "call_1"
        action_event_matched.id = "action_1"
        action_event_matched.llm_response_id = "response_1"

        observation_event_matched = create_autospec(ObservationEvent, instance=True)
        observation_event_matched.tool_call_id = "call_1"
        observation_event_matched.id = "obs_1"
        observation_event_matched.action_id = action_event_matched.id

        # Unmatched ObservationEvent
        observation_event_unmatched = create_autospec(ObservationEvent, instance=True)
        observation_event_unmatched.tool_call_id = "call_2"
        observation_event_unmatched.id = "obs_2"
        observation_event_unmatched.action_id = "missing_action"

        events: list[LLMConvertibleEvent] = [
            message,
            action_event_matched,
            observation_event_matched,
            observation_event_unmatched,
        ]

        result = self.property.enforce(events, events)

        # Should keep: message, matched pair
        # Should remove: unmatched ObservationEvent
        assert result == {observation_event_unmatched.id}

    def test_mixed_scenario(self) -> None:
        """Test enforce with complex mixed scenario."""
        message_event_1 = message_event("Message 1")
        message_event_2 = message_event("Message 2")

        # Matched pair 1
        action_event_1 = create_autospec(ActionEvent, instance=True)
        action_event_1.tool_call_id = "call_1"
        action_event_1.id = "action_1"
        action_event_1.llm_response_id = "response_1"

        observation_event_1 = create_autospec(ObservationEvent, instance=True)
        observation_event_1.tool_call_id = "call_1"
        observation_event_1.id = "obs_1"
        observation_event_1.action_id = action_event_1.id

        # Unmatched ActionEvent
        action_event_unmatched = create_autospec(ActionEvent, instance=True)
        action_event_unmatched.tool_call_id = "call_2"
        action_event_unmatched.id = "action_unmatched"
        action_event_unmatched.llm_response_id = "response_2"

        # Unmatched ObservationEvent
        observation_event_unmatched = create_autospec(ObservationEvent, instance=True)
        observation_event_unmatched.tool_call_id = "call_3"
        observation_event_unmatched.id = "obs_unmatched"
        observation_event_unmatched.action_id = "missing_action"

        # Matched pair 2
        action_event_2 = create_autospec(ActionEvent, instance=True)
        action_event_2.tool_call_id = "call_4"
        action_event_2.id = "action_2"
        action_event_2.llm_response_id = "response_3"

        observation_event_2 = create_autospec(ObservationEvent, instance=True)
        observation_event_2.tool_call_id = "call_4"
        observation_event_2.id = "obs_2"
        observation_event_2.action_id = action_event_2.id

        events: list[LLMConvertibleEvent] = [
            message_event_1,
            action_event_1,
            observation_event_1,
            action_event_unmatched,
            observation_event_unmatched,
            message_event_2,
            action_event_2,
            observation_event_2,
        ]

        result = self.property.enforce(events, events)

        # Should remove: unmatched action and observation events
        assert action_event_unmatched.id in result
        assert observation_event_unmatched.id in result
        assert action_event_1.id not in result
        assert observation_event_1.id not in result
        assert action_event_2.id not in result
        assert observation_event_2.id not in result

    def test_with_user_reject_observation(self) -> None:
        """Test that ActionEvent with UserRejectObservation is not filtered out."""
        action_event = create_autospec(ActionEvent, instance=True)
        action_event.tool_call_id = "call_1"
        action_event.id = "action_1"
        action_event.llm_response_id = "response_1"

        user_reject_obs = UserRejectObservation(
            action_id="action_1",
            tool_name="TerminalTool",
            tool_call_id="call_1",
            rejection_reason="User rejected the action",
        )

        message1 = message_event("First message")
        message2 = message_event("Second message")

        events: list[LLMConvertibleEvent] = [
            message1,
            action_event,
            user_reject_obs,
            message2,
        ]

        result = self.property.enforce(events, events)

        # Both the ActionEvent and UserRejectObservation should be kept
        assert len(result) == 0

    def test_with_agent_error_event(self) -> None:
        """Test that ActionEvent paired with AgentErrorEvent is not filtered out."""
        action_event = create_action_event("response_1", "call_1", "TerminalTool")

        agent_error = AgentErrorEvent(
            error="Tool execution failed",
            tool_name="TerminalTool",
            tool_call_id="call_1",
        )

        message1 = message_event("First message")
        message2 = message_event("Second message")

        events: list[LLMConvertibleEvent] = [
            message1,
            action_event,
            agent_error,
            message2,
        ]

        result = self.property.enforce(events, events)

        # Both the ActionEvent and AgentErrorEvent should be kept
        assert len(result) == 0

    def test_mixed_observation_types(self) -> None:
        """Test filtering with mixed observation types."""
        # ActionEvents
        action_event_1 = create_autospec(ActionEvent, instance=True)
        action_event_1.tool_call_id = "call_1"
        action_event_1.id = "action_1"
        action_event_1.llm_response_id = "response_1"

        action_event_2 = create_autospec(ActionEvent, instance=True)
        action_event_2.tool_call_id = "call_2"
        action_event_2.id = "action_2"
        action_event_2.llm_response_id = "response_2"

        action_event_3 = create_action_event("response_3", "call_3", "TerminalTool")

        # Normal observation
        observation_event = create_autospec(ObservationEvent, instance=True)
        observation_event.tool_call_id = "call_1"
        observation_event.id = "obs_1"
        observation_event.action_id = action_event_1.id

        # User rejection
        user_reject_obs = UserRejectObservation(
            action_id="action_2",
            tool_name="TerminalTool",
            tool_call_id="call_2",
            rejection_reason="User rejected the action",
        )

        # Agent error
        agent_error = AgentErrorEvent(
            error="Tool execution failed",
            tool_name="TerminalTool",
            tool_call_id="call_3",
        )

        events: list[LLMConvertibleEvent] = [
            message_event("Start"),
            action_event_1,
            observation_event,
            action_event_2,
            user_reject_obs,
            action_event_3,
            agent_error,
            message_event("End"),
        ]

        result = self.property.enforce(events, events)

        # All matched pairs should be kept
        assert len(result) == 0

    def test_action_with_none_action_matched_by_agent_error(self) -> None:
        """Test that ActionEvent with action=None is kept when matched by
        AgentErrorEvent.

        This tests the case where an action was not executed (e.g., tool was
        missing) but still has a matching AgentErrorEvent - both should be
        retained.
        """
        # ActionEvent with action=None (action was not executed)
        action_event = create_action_event_with_none_action(
            "action_1", "resp_1", "call_keep_me"
        )

        # Matching AgentErrorEvent (observation path)
        agent_error = AgentErrorEvent(
            source="agent",
            error="not found",
            tool_name="missing_tool",
            tool_call_id="call_keep_me",
        )

        # Noise message events
        m1 = message_event("hi")
        m2 = message_event("bye")

        events: list[LLMConvertibleEvent] = [m1, action_event, agent_error, m2]

        result = self.property.enforce(events, events)

        # Both ActionEvent(action=None) and matching AgentErrorEvent must be kept
        assert len(result) == 0
        assert action_event.id not in result
        assert agent_error.id not in result


class TestToolCallMatchingPropertyManipulationIndices(TestToolCallMatchingBase):
    """Tests for the manipulation_indices method of ToolCallMatchingProperty."""

    def test_single_event_complete_indices(self) -> None:
        """Test manipulation indices for a single unpairable event are complete."""
        message = message_event("Test")
        events: list[LLMConvertibleEvent] = [message]

        result = self.property.manipulation_indices(events)

        assert result == ManipulationIndices.complete(events)

    def test_matched_pair_no_index_between(self) -> None:
        """Test no manipulation index between matched action and observation."""
        action = create_autospec(ActionEvent, instance=True)
        action.tool_call_id = "call_1"
        action.id = "action_1"
        action.llm_response_id = "response_1"

        observation = create_autospec(ObservationEvent, instance=True)
        observation.tool_call_id = "call_1"
        observation.id = "obs_1"
        observation.action_id = action.id

        events: list[LLMConvertibleEvent] = [action, observation]

        result = self.property.manipulation_indices(events)

        # Index 1 (between action and observation) should not be allowed
        assert 1 not in result

    def test_allow_index_between_pairs(self) -> None:
        """Test that manipulation is allowed between separate matched pairs."""
        # First pair
        action1 = create_autospec(ActionEvent, instance=True)
        action1.tool_call_id = "call_1"
        action1.id = "action_1"
        action1.llm_response_id = "response_1"

        observation1 = create_autospec(ObservationEvent, instance=True)
        observation1.tool_call_id = "call_1"
        observation1.id = "obs_1"
        observation1.action_id = action1.id

        # Second pair
        action2 = create_autospec(ActionEvent, instance=True)
        action2.tool_call_id = "call_2"
        action2.id = "action_2"
        action2.llm_response_id = "response_2"

        observation2 = create_autospec(ObservationEvent, instance=True)
        observation2.tool_call_id = "call_2"
        observation2.id = "obs_2"
        observation2.action_id = action2.id

        events: list[LLMConvertibleEvent] = [
            action1,
            observation1,
            action2,
            observation2,
        ]

        result = self.property.manipulation_indices(events)

        # Index 2 (between the two pairs) should be allowed
        assert 2 in result
        # Index 1 (between action1 and observation1) should not be allowed
        assert 1 not in result

    def test_empty_events(self) -> None:
        """Test manipulation indices for empty events are complete."""
        events: list[LLMConvertibleEvent] = []

        result = self.property.manipulation_indices(events)
        assert result == ManipulationIndices.complete(events)

    def test_view_tolerates_orphaned_agent_error(self) -> None:
        """A recovery error without its action cannot brick View consumers."""
        orphan = AgentErrorEvent(
            error="Tool execution was interrupted by a restart",
            tool_name="TerminalTool",
            tool_call_id="orphaned_call",
        )
        message = message_event("Continue")
        events: list[LLMConvertibleEvent] = [orphan, message]

        assert View(events=events).manipulation_indices == ManipulationIndices.complete(
            events
        )

    def test_orphan_does_not_resolve_another_pending_action(self) -> None:
        """An unrelated orphan leaves a valid action interval protected."""
        action = create_action_event("response", "pending_call")
        orphan = AgentErrorEvent(
            error="Tool execution was interrupted by a restart",
            tool_name="TerminalTool",
            tool_call_id="orphaned_call",
        )
        observation = create_observation_event(action)
        events: list[LLMConvertibleEvent] = [action, orphan, observation]

        result = View(events=events).manipulation_indices

        assert result == {0, 3}

    def test_duplicate_observation_does_not_crash_manipulation_indices(self) -> None:
        """Duplicate cleanup belongs to property enforcement, not boundary lookup."""
        action = create_action_event("response", "call")
        first = create_observation_event(action)
        duplicate = create_observation_event(action)
        events: list[LLMConvertibleEvent] = [action, first, duplicate]

        assert View(events=events).manipulation_indices == {0, 2, 3}
        assert [event.id for event in View.from_events(events).events] == [
            action.id,
            first.id,
        ]


def test_matching_provider_id_does_not_override_observation_owner() -> None:
    action = create_action_event("response", "shared_call")
    observation = create_observation_event(action).model_copy(
        update={"action_id": "missing_action"}
    )

    assert View.from_events([action, observation]).events == []
