from collections.abc import Iterable, Iterator

from openhands.sdk.event.base import Event
from openhands.sdk.event.llm_convertible import (
    ActionEvent,
    AgentErrorEvent,
    ObservationEvent,
    UserRejectObservation,
)
from openhands.sdk.event.types import EventID, ToolCallID


type ToolOutcome = AgentErrorEvent | ObservationEvent | UserRejectObservation


def iter_tool_outcome_candidates(
    events: Iterable[Event],
) -> Iterator[tuple[ToolOutcome, tuple[EventID, ...]]]:
    """Yield each outcome with its explicit or possible legacy action IDs."""
    actions: dict[EventID, ActionEvent] = {}
    calls: dict[ToolCallID, list[ActionEvent]] = {}
    resolved: set[EventID] = set()
    previous: Event | None = None
    for event in events:
        if isinstance(event, ActionEvent):
            actions[event.id] = event
            candidates = calls.setdefault(event.tool_call_id, [])
            if candidates and candidates[-1].llm_response_id != event.llm_response_id:
                candidates[:] = [a for a in candidates if a.id not in resolved]
            candidates.append(event)
        elif isinstance(
            event, (AgentErrorEvent, ObservationEvent, UserRejectObservation)
        ):
            if event.action_id is not None:
                action = actions.get(event.action_id)
                action_ids = (
                    (event.action_id,)
                    if action is None or action.tool_call_id == event.tool_call_id
                    else ()
                )
            else:
                assert isinstance(event, AgentErrorEvent)
                parent = actions.get(event.parent_id) if event.parent_id else None
                action_ids = _legacy_error_candidates(
                    event, parent, previous, calls.get(event.tool_call_id, []), resolved
                )
            if len(action_ids) == 1:
                resolved.add(action_ids[0])
            yield event, action_ids
        previous = event


def _legacy_error_candidates(
    event: AgentErrorEvent,
    parent: ActionEvent | None,
    previous: Event | None,
    candidates: list[ActionEvent],
    resolved: set[EventID],
) -> tuple[EventID, ...]:
    if (
        event.recovery_reason == "server_restart"
        and parent is not None
        and parent.tool_call_id == event.tool_call_id
    ):
        return (parent.id,)
    if (
        isinstance(previous, ActionEvent)
        and previous.action is None
        and previous.tool_call_id == event.tool_call_id
    ):
        return (previous.id,)
    if len(candidates) > 1:
        response_id = candidates[-1].llm_response_id
        candidates = [
            action
            for action in candidates
            if action.llm_response_id == response_id or action.id not in resolved
        ]
    if len(candidates) > 1:
        named = [action for action in candidates if action.tool_name == event.tool_name]
        candidates = named or candidates
    return tuple(action.id for action in candidates)
