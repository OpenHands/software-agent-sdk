from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Literal, TypedDict

from openhands.sdk.event.base import Event
from openhands.sdk.event.llm_convertible import (
    ActionEvent,
    AgentErrorEvent,
    ObservationEvent,
    UserRejectObservation,
)
from openhands.sdk.event.types import EventID, ToolCallID


type ToolOutcome = AgentErrorEvent | ObservationEvent | UserRejectObservation
type ToolStatus = Literal["success", "error", "cancelled", "rejected"]


_TOOL_RESULT_EXECUTION: ContextVar[tuple[EventID, str] | None] = ContextVar(
    "tool_result_execution", default=None
)


@contextmanager
def bind_tool_result_execution(event_id: EventID, execution_id: str) -> Iterator[None]:
    token = _TOOL_RESULT_EXECUTION.set((event_id, execution_id))
    try:
        yield
    finally:
        _TOOL_RESULT_EXECUTION.reset(token)


class CommittedToolOutcome(TypedDict):
    status: ToolStatus
    execution_id: str | None


def tool_outcome_status(event: ToolOutcome) -> ToolStatus:
    if isinstance(event, ObservationEvent):
        return "error" if event.observation.is_error else "success"
    if isinstance(event, AgentErrorEvent):
        return "cancelled" if event.cancelled else "error"
    return "rejected"


def committed_tool_outcome(
    event: Event, *, copied: bool = False
) -> CommittedToolOutcome | None:
    if not isinstance(
        event, (ObservationEvent, AgentErrorEvent, UserRejectObservation)
    ):
        return None
    if isinstance(event, AgentErrorEvent) and (
        event.action_id is None or (copied and not event.cancelled)
    ):
        return None
    binding = _TOOL_RESULT_EXECUTION.get() if not copied else None
    execution_id = (
        binding[1] if binding is not None and binding[0] == event.id else None
    )
    return {"status": tool_outcome_status(event), "execution_id": execution_id}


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
