from hashlib import sha256
from typing import Any

from openhands.sdk.conversation import LocalConversation, RemoteConversation
from openhands.sdk.conversation.base import BaseConversation
from openhands.sdk.conversation.goal.policy import (
    Boundary,
    Goal,
    GoalAsked,
    GoalContext,
    GoalResult,
)
from openhands.sdk.conversation.goal.remote import AdmitGoal, remote_boundary
from openhands.sdk.conversation.state import (
    ConversationExecutionStatus as Execution,
    ConversationState,
)
from openhands.sdk.event import ActionEvent, Event, MessageEvent
from openhands.sdk.event.ask_user import find_pending_ask
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.event.conversation_state import ConversationStateUpdateEvent


def prior_claim(conversation: LocalConversation, goal_id: str) -> str | None:
    key = sha256(goal_id.encode()).hexdigest()
    for event in reversed(conversation.state.events):
        if not isinstance(event, ConversationStateUpdateEvent):
            continue
        if (
            event.key == "goal_call_terminal"
            and isinstance(event.value, dict)
            and event.value.get("id") == key
        ):
            return "prior_terminal_result_unavailable"
        if event.key == "goal_call" and event.value == key:
            return "reconciliation_required"
    return None


def claim(conversation: LocalConversation, goal_id: str) -> bool:
    if prior_claim(conversation, goal_id):
        return False
    record_claim(conversation, goal_id)
    return True


def record_claim(conversation: LocalConversation, goal_id: str) -> None:
    key = sha256(goal_id.encode()).hexdigest()
    conversation._on_event(ConversationStateUpdateEvent(key="goal_call", value=key))


def record_terminal(
    conversation: LocalConversation, goal_id: str, result: GoalResult
) -> None:
    conversation._on_event(
        ConversationStateUpdateEvent(
            key="goal_call_terminal",
            value={
                "id": sha256(goal_id.encode()).hexdigest(),
                "status": result.status,
                "iterations": result.iterations,
            },
        )
    )


def made_progress(conversation: BaseConversation, start: int) -> bool:
    return any(
        event.source == "agent" and isinstance(event, (ActionEvent, MessageEvent))
        for event in conversation.state.events[start:]
    )


def at_iteration_limit(conversation: BaseConversation) -> bool:
    if conversation.state.execution_status != Execution.ERROR:
        return False
    if isinstance(conversation, LocalConversation):
        last = next(conversation.state.walk_back(), None)
    else:
        events = conversation.state.events
        last = events[-1] if events else None
    return (
        isinstance(last, ConversationErrorEvent) and last.code == "MaxIterationsReached"
    )


def _events(conversation: BaseConversation) -> tuple[Event, ...]:
    if isinstance(conversation, LocalConversation):
        return tuple(conversation.state.active_branch())
    return tuple(conversation.state.events)


def _revision(conversation: BaseConversation) -> object:
    if isinstance(conversation, LocalConversation):
        return conversation._goal_revision()
    if isinstance(conversation, RemoteConversation):
        return remote_boundary(conversation, AdmitGoal()).revision
    events = conversation.state.events
    return (
        conversation.state.execution_status,
        len(events),
        events[-1].id if events else None,
    )


def can_continue(conversation: BaseConversation) -> bool:
    if isinstance(conversation, RemoteConversation):
        return remote_boundary(conversation, AdmitGoal()).reason is None
    return (
        not isinstance(conversation, LocalConversation)
        or not conversation._goal_budget_exhausted()
    )


def _pending(
    conversation: BaseConversation, events: tuple[Event, ...]
) -> GoalAsked | str | None:
    pending = find_pending_ask(events)
    if pending is not None:
        return GoalAsked(ask_id=pending.ask_id, question=pending.question)
    status = conversation.state.execution_status
    if status == Execution.RUNNING:
        return "running"
    if (
        status == Execution.WAITING_FOR_CONFIRMATION
        or ConversationState.get_unmatched_actions(events)
    ):
        return "pending_approval"
    if status == Execution.DELETING or (
        isinstance(conversation, LocalConversation) and conversation._goal_interrupted()
    ):
        return "interrupted"
    return None


def goal_admission(conversation: BaseConversation) -> GoalAsked | str | None:
    if isinstance(conversation, RemoteConversation):
        return remote_boundary(conversation, AdmitGoal()).reason
    if reason := _pending(conversation, _events(conversation)):
        return reason
    return None if can_continue(conversation) else "budget_exhausted"


def settled_branch(
    conversation: BaseConversation,
    inspect_iteration_limit: bool,
    *,
    scheduled_pause: bool = False,
) -> tuple[tuple[Event, ...], Boundary] | GoalAsked | str:
    events = _events(conversation)
    if reason := _pending(conversation, events):
        return reason
    status = conversation.state.execution_status
    boundary: Boundary
    if status == Execution.FINISHED:
        checkpoint = (
            isinstance(conversation, LocalConversation)
            and conversation._goal_checkpoint
        )
        boundary = "checkpoint" if checkpoint else "finished"
    elif status == Execution.STUCK:
        boundary = "stuck"
    elif scheduled_pause and status == Execution.PAUSED:
        boundary = "checkpoint"
    elif inspect_iteration_limit and at_iteration_limit(conversation):
        boundary = "iteration_limit"
    else:
        return status.value
    return events, boundary


def snapshot(
    conversation: BaseConversation,
    goal: Goal,
    completed: int,
    *,
    inspect_iteration_limit: bool = False,
    scheduled_pause: bool = False,
    attempt: Any = None,
) -> GoalContext | GoalAsked | str:
    settled = settled_branch(
        conversation, inspect_iteration_limit, scheduled_pause=scheduled_pause
    )
    if not isinstance(settled, tuple):
        return settled
    events, boundary = settled
    return goal.context(
        completed,
        events=events,
        boundary=boundary,
        attempt=attempt,
        revision=_revision(conversation),
    )


def is_current(conversation: BaseConversation, ctx: GoalContext) -> bool:
    return _revision(conversation) == ctx._revision and not (
        isinstance(conversation, LocalConversation) and conversation._goal_interrupted()
    )
