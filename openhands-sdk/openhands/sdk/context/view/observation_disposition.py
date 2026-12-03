from collections.abc import Iterable
from dataclasses import dataclass

from openhands.sdk.event import (
    ActionEvent,
    AgentErrorEvent,
    Event,
    EventID,
    ObservationBaseEvent,
    ObservationEvent,
    ToolCallID,
    UserRejectObservation,
)


@dataclass(frozen=True)
class ObservationDisposition:
    tool_call_id: ToolCallID
    canonical_event_id: EventID
    out_of_view_event_ids: tuple[EventID, ...]


def get_observation_dispositions(
    events: Iterable[Event],
) -> tuple[ObservationDisposition, ...]:
    """Select the first observation-like outcome per tool call in input order."""
    outcomes: dict[
        EventID | tuple[ToolCallID, EventID | None], list[ObservationBaseEvent]
    ] = {}
    actions: dict[EventID, ToolCallID] = {}
    latest: dict[ToolCallID, EventID] = {}
    for event in events:
        match event:
            case ActionEvent():
                actions[event.id] = event.tool_call_id
                latest[event.tool_call_id] = event.id
                continue
            case AgentErrorEvent():
                parent = event.parent_id
                action_id = (
                    parent
                    if parent is not None and actions.get(parent) == event.tool_call_id
                    else latest.get(event.tool_call_id)
                )
            case ObservationEvent() | UserRejectObservation():
                action_id = event.action_id
            case _:
                continue
        key = (
            action_id
            if action_id is not None and action_id in actions
            else (event.tool_call_id, action_id)
        )
        outcomes.setdefault(key, []).append(event)

    return tuple(
        ObservationDisposition(
            tool_call_id=first.tool_call_id,
            canonical_event_id=first.id,
            out_of_view_event_ids=tuple(event.id for event in rest),
        )
        for first, *rest in outcomes.values()
    )
