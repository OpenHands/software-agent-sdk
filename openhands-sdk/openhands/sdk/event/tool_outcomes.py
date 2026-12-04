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
    latest_calls: dict[ToolCallID, list[ActionEvent]] = {}
    previous: Event | None = None
    for event in events:
        if isinstance(event, ActionEvent):
            actions[event.id] = event
            batch = latest_calls.setdefault(event.tool_call_id, [])
            if batch and batch[-1].llm_response_id != event.llm_response_id:
                batch.clear()
            batch.append(event)
        elif isinstance(
            event, (AgentErrorEvent, ObservationEvent, UserRejectObservation)
        ):
            if event.action_id is not None:
                yield event, (event.action_id,)
            else:
                assert isinstance(event, AgentErrorEvent)
                parent = actions.get(event.parent_id) if event.parent_id else None
                if (
                    event.recovery_reason == "server_restart"
                    and parent is not None
                    and parent.tool_call_id == event.tool_call_id
                ):
                    yield event, (parent.id,)
                elif (
                    isinstance(previous, ActionEvent)
                    and previous.action is None
                    and previous.tool_call_id == event.tool_call_id
                ):
                    yield event, (previous.id,)
                else:
                    candidates = latest_calls.get(event.tool_call_id, [])
                    if len(candidates) > 1:
                        named = [
                            a for a in candidates if a.tool_name == event.tool_name
                        ]
                        candidates = named or candidates
                    yield event, tuple(action.id for action in candidates)
        previous = event
