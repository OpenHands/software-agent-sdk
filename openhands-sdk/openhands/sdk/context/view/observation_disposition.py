from collections.abc import Iterable
from dataclasses import dataclass

from openhands.sdk.event import Event, EventID, ToolCallID
from openhands.sdk.event.tool_outcomes import ToolOutcome, iter_tool_outcome_candidates


@dataclass(frozen=True)
class ObservationDisposition:
    tool_call_id: ToolCallID
    canonical_event_id: EventID
    out_of_view_event_ids: tuple[EventID, ...]


def get_observation_dispositions(
    events: Iterable[Event],
) -> tuple[ObservationDisposition, ...]:
    """Select the first observation-like outcome per native action."""
    outcomes: dict[tuple[ToolCallID, EventID], list[ToolOutcome]] = {}
    for event, candidates in iter_tool_outcome_candidates(events):
        owner = candidates[0] if len(candidates) == 1 else event.id
        outcomes.setdefault((event.tool_call_id, owner), []).append(event)

    return tuple(
        ObservationDisposition(
            tool_call_id=tool_call_id,
            canonical_event_id=events[0].id,
            out_of_view_event_ids=tuple(event.id for event in events[1:]),
        )
        for (tool_call_id, _), events in outcomes.items()
    )
