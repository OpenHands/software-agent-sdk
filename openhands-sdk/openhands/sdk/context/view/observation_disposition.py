from collections.abc import Iterable
from dataclasses import dataclass

from openhands.sdk.event import (
    Event,
    EventID,
    ObservationBaseEvent,
    ToolCallID,
)
from openhands.sdk.event.tool_outcomes import iter_tool_outcome_candidates


@dataclass(frozen=True)
class ObservationDisposition:
    tool_call_id: ToolCallID
    canonical_event_id: EventID
    out_of_view_event_ids: tuple[EventID, ...]


def get_observation_dispositions(
    events: Iterable[Event],
) -> tuple[ObservationDisposition, ...]:
    """Select the first observation-like outcome per native action."""
    outcomes: dict[
        tuple[ToolCallID, EventID] | EventID, list[ObservationBaseEvent]
    ] = {}
    for event, candidates in iter_tool_outcome_candidates(events):
        key = (event.tool_call_id, candidates[0]) if len(candidates) == 1 else event.id
        outcomes.setdefault(key, []).append(event)

    return tuple(
        ObservationDisposition(
            tool_call_id=first.tool_call_id,
            canonical_event_id=first.id,
            out_of_view_event_ids=tuple(event.id for event in rest),
        )
        for first, *rest in outcomes.values()
    )
