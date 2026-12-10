from collections.abc import Sequence

from openhands.sdk.context.view.manipulation_indices import ManipulationIndices
from openhands.sdk.context.view.properties.base import ViewPropertyBase
from openhands.sdk.event import (
    ActionEvent,
    Event,
    EventID,
    LLMConvertibleEvent,
    ObservationBaseEvent,
)
from openhands.sdk.event.tool_outcomes import iter_tool_outcome_candidates


class ToolCallMatchingProperty(ViewPropertyBase):
    """Actions and observations must be paired.

    The view that eventually gets serialized for the LLM should contain exactly
    one observation-like event for each action. Some providers
    (for example Anthropic tool use) require every ``tool_use`` to have one
    corresponding ``tool_result`` in the immediately following user message, so
    duplicate observation-like events are not safe to silently tolerate.
    """

    def enforce(
        self,
        current_view_events: list[LLMConvertibleEvent],
        all_events: Sequence[Event],
    ) -> set[EventID]:
        """Enforce tool-call matching by removing actions without matching observations,
        and vice versa.
        """
        actions = {
            event.id: event.tool_call_id
            for event in current_view_events
            if isinstance(event, ActionEvent)
        }
        observations = {
            event.id
            for event in current_view_events
            if isinstance(event, ObservationBaseEvent)
        }
        paired: set[EventID] = set()
        for event, candidates in iter_tool_outcome_candidates(all_events):
            if (
                event.id in observations
                and len(candidates) == 1
                and actions.get(candidates[0]) == event.tool_call_id
            ):
                paired.update((event.id, candidates[0]))
        return (actions.keys() | observations) - paired

    def manipulation_indices(
        self,
        current_view_events: list[LLMConvertibleEvent],
    ) -> ManipulationIndices:
        """Calculate manipulation indices for tool call matching.

        Indices between an action and its matching observation are protected.
        Observation-like events without a pending action do not affect boundaries;
        property enforcement separately removes orphaned and duplicate observations.
        """
        # Start with a complete set of manipulation indices, then we'll remove those
        # between actions and their paired observations.
        manipulation_indices: ManipulationIndices = ManipulationIndices.complete(
            current_view_events
        )

        action_by_outcome = {
            outcome.id: candidates[0]
            for outcome, candidates in iter_tool_outcome_candidates(current_view_events)
            if len(candidates) == 1
        }
        pending: set[EventID] = set()

        for index, event in enumerate(current_view_events):
            match event:
                case ActionEvent():
                    pending.add(event.id)
                case ObservationBaseEvent() if event.id in action_by_outcome:
                    pending.discard(action_by_outcome[event.id])

            if pending:
                # The enumeration index corresponds to the position of the event, but we
                # want the index just after.
                manipulation_indices.remove(index + 1)

        return manipulation_indices
