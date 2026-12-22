from __future__ import annotations

from collections.abc import Callable, Iterable
from typing import overload

from openhands.sdk.conversation.base import BaseConversation
from openhands.sdk.conversation.conversation_stats import ConversationStats
from openhands.sdk.conversation.goal._confirmation import (
    _require_confirmation_off,
    _require_no_pending_actions,
)
from openhands.sdk.conversation.goal.controller import (
    GoalAsked,
    GoalController,
    GoalDone,
    GoalOutcome,
    GoalPromptBlocked,
    _judge_decision,
)
from openhands.sdk.conversation.goal.judge import GoalVerdict
from openhands.sdk.conversation.goal.policy import (
    Continue,
    GoalContext,
    GoalResult,
    _Decision,
    _resolve,
    _StopReason,
)
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.impl.remote_conversation import RemoteConversation
from openhands.sdk.conversation.state import (
    ConversationExecutionStatus as Execution,
    ConversationState,
)
from openhands.sdk.conversation.types import GOAL_LOOP_SENDER
from openhands.sdk.event import (
    Event,
    HookExecutionEvent,
    MessageEvent,
    ReactionEvent,
)
from openhands.sdk.event.ask_user import find_pending_ask_back
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.event.conversation_state import ConversationStateUpdateEvent
from openhands.sdk.event.llm_completion_log import LLMCompletionLogEvent
from openhands.sdk.event.types import ROOT_PARENT_ID
from openhands.sdk.llm import LLM
from openhands.sdk.trajectory.capture import bind_capture


type _Evaluate = Callable[[GoalContext], _Decision]


def _material_events(events: Iterable[Event]) -> Iterable[Event]:
    for event in events:
        if not isinstance(
            event,
            (
                ReactionEvent,
                HookExecutionEvent,
                LLMCompletionLogEvent,
                ConversationStateUpdateEvent,
                ConversationErrorEvent,
            ),
        ):
            yield event


def _revision(events: Iterable[Event]) -> str | None:
    return next((e.id for e in _material_events(events)), None)


def _only_new_messages(events: Iterable[Event], checked: str | None) -> bool:
    appended = False
    for event in _material_events(events):
        if event.id == checked:
            return appended
        if not isinstance(event, MessageEvent) or event.source != "user":
            return False
        appended = True
    return False


def _ask(events: Iterable[Event]) -> GoalAsked | None:
    pending = find_pending_ask_back(events)
    if pending is None:
        return None
    return GoalAsked(ask_id=pending.ask_id, question=pending.question)


def _settled_reason(state: ConversationState, start: int) -> _StopReason | None:
    status = state.execution_status
    if status == Execution.FINISHED:
        return "finished"
    if status == Execution.STUCK:
        return "stuck"
    if status == Execution.ERROR:
        error = next(
            (
                e
                for e in reversed(state.events[start:])
                if isinstance(e, ConversationErrorEvent)
            ),
            None,
        )
        if error is not None and error.code == "MaxIterationsReached":
            return "iteration_limit"
    return None


def _run_local_goal(
    conversation: LocalConversation,
    objective: str,
    evaluate: _Evaluate,
    max_followups: int,
) -> GoalResult:
    state = conversation.state
    message = objective
    revision: tuple[str | None, int, Execution] | None = None
    iterations = 0
    for round in range(1, max_followups + 2):
        with state:
            _require_confirmation_off(state)
            _require_no_pending_actions(state.active_branch())
            if revision is not None and revision[1] != conversation._pause_requests:
                return GoalResult("interrupted", iterations, "paused")
            if revision is not None and revision != (
                _revision(state.walk_back()),
                conversation._pause_requests,
                state.execution_status,
            ):
                return GoalResult("interrupted", iterations, "new_input")
            if ask := _ask(state.walk_back()):
                return GoalResult("interrupted", iterations, "needs_answer", ask=ask)
            if state.execution_status in (Execution.RUNNING, Execution.DELETING):
                return GoalResult("interrupted", iterations, "busy")
            if conversation._budget_exceeded_detail():
                return GoalResult("capped", iterations, "budget")
            pauses = conversation._pause_requests
            navigation = conversation._navigation_count
            conversation._ensure_agent_ready()
            conversation.send_message(message, sender=GOAL_LOOP_SENDER)
            if state.last_user_message_id in state.blocked_messages:
                return GoalResult("interrupted", iterations, "blocked")
            start = len(state.events)
        conversation._run_goal_attempt((pauses, navigation))
        with state:
            _require_confirmation_off(state)
            if conversation._navigation_count != navigation:
                return GoalResult("interrupted", iterations, "new_input")
            if (
                conversation._pause_requests != pauses
                or state.execution_status == Execution.PAUSED
            ):
                return GoalResult("interrupted", iterations, "paused")
            if ask := _ask(state.walk_back()):
                return GoalResult("interrupted", iterations, "needs_answer", ask=ask)
            if reason := _settled_reason(state, start):
                _require_no_pending_actions(state.active_branch())
                revision = (
                    _revision(state.walk_back()),
                    pauses,
                    state.execution_status,
                )
            elif conversation._budget_exceeded_detail():
                return GoalResult("capped", iterations, "budget")
            else:
                interruption = (
                    "new_input" if state.execution_status == Execution.IDLE else "error"
                )
                return GoalResult("interrupted", iterations, interruption)
        remaining = max_followups - round + 1
        with bind_capture(conversation):
            decision = evaluate(GoalContext(conversation, reason, round, remaining))
        iterations += 1
        result = _resolve(decision, round, remaining)
        with state:
            _require_confirmation_off(state)
            if conversation._pause_requests != pauses:
                return GoalResult("interrupted", iterations, "paused")
            if revision != (
                _revision(state.walk_back()),
                pauses,
                state.execution_status,
            ):
                if (
                    result is not None
                    and result.status == "complete"
                    and navigation == conversation._navigation_count
                    and _only_new_messages(state.walk_back(), revision[0])
                ):
                    return result
                return GoalResult("interrupted", iterations, "new_input")
            if result is not None:
                return result
        assert isinstance(decision, Continue)
        message = decision.feedback
    raise AssertionError("Goal exhausted its attempts without a decision")


def _remote_branch(conversation: BaseConversation, info: dict | None) -> list[Event]:
    if not isinstance(conversation, RemoteConversation):
        return list(conversation.state.events)
    events = conversation.state.events._fetch_events()
    if info is None or "leaf_event_id" not in info:
        return events
    leaf = info["leaf_event_id"]
    if leaf is None:
        # Unstamped legacy histories may still have an implicit linear HEAD.
        return [] if any(event.parent_id is not None for event in events) else events
    indices = {event.id: index for index, event in enumerate(events)}
    branch: list[Event] = []
    seen: set[str] = set()
    while leaf is not None and leaf != ROOT_PARENT_ID:
        if leaf not in indices or leaf in seen:
            raise RuntimeError("Goal interrupted: incomplete remote branch")
        seen.add(leaf)
        index = indices[leaf]
        event = events[index]
        branch.append(event)
        leaf = event.parent_id
        if leaf is None and index:
            leaf = events[index - 1].id
    return list(reversed(branch))


def _settled_remote_branch(
    conversation: BaseConversation, info: dict | None
) -> list[Event]:
    events = _remote_branch(conversation, info)
    _require_no_pending_actions(events)
    return events


def _remote_budget_exhausted(info: dict | None) -> bool:
    if info is None or info.get("max_budget_per_run") is None:
        return False
    stats = ConversationStats.model_validate(info.get("stats", {}))
    return stats.get_combined_metrics().accumulated_cost >= info["max_budget_per_run"]


def _run_remote_judge(
    conversation: BaseConversation, controller: GoalController
) -> GoalOutcome | GoalAsked:
    info = _require_confirmation_off(conversation.state)
    if pending := _ask(reversed(_settled_remote_branch(conversation, info))):
        return pending
    if info and info["execution_status"] in (Execution.RUNNING, Execution.DELETING):
        raise RuntimeError("Goal interrupted: busy")
    if _remote_budget_exhausted(info):
        raise RuntimeError("Goal interrupted: budget")
    message = controller.start()
    while True:
        conversation.send_message(message, sender=GOAL_LOOP_SENDER)
        info = _require_confirmation_off(conversation.state)
        if info and info.get("last_user_message_id") in info.get(
            "blocked_messages", {}
        ):
            raise GoalPromptBlocked("UserPromptSubmit blocked the goal message")
        conversation.run()
        info = _require_confirmation_off(conversation.state)
        events = _settled_remote_branch(conversation, info)
        status = (
            Execution(info["execution_status"])
            if info
            else conversation.state.execution_status
        )
        if status not in (Execution.FINISHED, Execution.STUCK):
            raise RuntimeError(f"Goal interrupted: {status.value}")
        with bind_capture(conversation):
            step = controller.on_run_finished(events)
        current = _require_confirmation_off(conversation.state)
        if current and (
            current["execution_status"] != status.value
            or current.get("leaf_event_id") != (info or {}).get("leaf_event_id")
        ):
            updated = _settled_remote_branch(conversation, current)
            checked = _revision(reversed(events))
            if (
                isinstance(step, GoalDone)
                and step.outcome.status == "complete"
                and current["execution_status"] in (Execution.IDLE, status)
                and _only_new_messages(reversed(updated), checked)
            ):
                return step.outcome
            if (
                current["execution_status"] != status.value
                or _revision(reversed(updated)) != checked
            ):
                raise RuntimeError("Goal interrupted: new_input")
        if isinstance(step, GoalDone):
            return step.outcome
        if isinstance(step, GoalAsked):
            return step
        if _remote_budget_exhausted(current):
            return GoalOutcome(
                status="capped", iterations=controller.iteration, verdict=step.verdict
            )
        message = step.followup


@overload
def run_goal(
    conversation: BaseConversation,
    objective: str,
    judge_llm: LLM,
    *,
    max_iterations: int = 10,
) -> GoalOutcome | GoalAsked: ...


@overload
def run_goal(
    conversation: LocalConversation,
    objective: str,
    *,
    evaluate: _Evaluate,
    max_followups: int = 9,
) -> GoalResult: ...


def run_goal(
    conversation: BaseConversation,
    objective: str,
    judge_llm: LLM | None = None,
    *,
    max_iterations: int = 10,
    evaluate: _Evaluate | None = None,
    max_followups: int | None = None,
) -> GoalResult | GoalOutcome | GoalAsked:
    """Run a bounded goal using an application check or the existing judge LLM."""
    if (judge_llm is None) == (evaluate is None):
        raise ValueError("Provide either an evaluator or a judge LLM.")
    if not objective.strip():
        raise ValueError("Goal objective must not be empty.")
    if evaluate is not None:
        if not isinstance(conversation, LocalConversation):
            raise TypeError("Goal evaluators require a LocalConversation.")
        if max_iterations != 10:
            raise ValueError("Use max_followups with an evaluator.")
        followups = 9 if max_followups is None else max_followups
        if type(followups) is not int or followups < 0:
            raise ValueError("max_followups must be an integer >= 0.")
        if not callable(evaluate):
            raise TypeError("Goal evaluator must be callable.")
        return _run_local_goal(conversation, objective, evaluate, followups)

    assert judge_llm is not None
    if max_followups is not None:
        raise ValueError("Use max_iterations with a judge LLM.")
    controller = GoalController(objective, judge_llm, max_iterations=max_iterations)
    if not isinstance(conversation, LocalConversation):
        return _run_remote_judge(conversation, controller)

    verdict: GoalVerdict | None = None

    def evaluate_judge(check: GoalContext) -> _Decision:
        nonlocal verdict
        with conversation.state:
            events = conversation.state.active_branch()
        verdict = controller._audit(events)
        return _judge_decision(verdict, check.round)

    result = _run_local_goal(
        conversation, objective, evaluate_judge, max_iterations - 1
    )
    if result.ask is not None:
        return result.ask
    if result.reason == "blocked":
        raise GoalPromptBlocked("UserPromptSubmit blocked the goal message")
    if result.status in ("complete", "capped") and verdict is not None:
        return GoalOutcome(
            status=result.status, iterations=result.iterations, verdict=verdict
        )
    raise RuntimeError(f"Goal interrupted: {result.reason}")
