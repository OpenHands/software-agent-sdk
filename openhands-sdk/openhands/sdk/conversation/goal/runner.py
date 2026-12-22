from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, replace
from functools import partial
from types import MethodType
from typing import overload
from uuid import uuid4

from openhands.sdk.agent import Agent
from openhands.sdk.conversation import LocalConversation, RemoteConversation
from openhands.sdk.conversation.base import BaseConversation
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.conversation.goal.boundary import (
    GoalAsked,
    at_iteration_limit,
    can_continue,
    goal_admission,
    is_current,
    made_progress,
    prior_claim,
    record_claim,
    record_terminal,
    snapshot,
)
from openhands.sdk.conversation.goal.controller import GoalController, GoalOutcome
from openhands.sdk.conversation.goal.policy import (
    Complete,
    Continue,
    Delivery,
    Goal,
    GoalContext,
    GoalDecision,
    GoalRecord,
    GoalResult,
    Stop,
    resolve,
)
from openhands.sdk.conversation.goal.remote import (
    AdmitGoal,
    RemoteGoal,
    remote_boundary,
)
from openhands.sdk.conversation.impl.remote_conversation import RemoteGoalSuperseded
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.conversation.types import GOAL_LOOP_SENDER
from openhands.sdk.event import (
    Event,
    HookExecutionEvent,
    MessageEvent,
    SystemPromptEvent,
)
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.llm import LLM, TextContent
from openhands.sdk.llm.call_context import llm_call_context_scope
from openhands.sdk.llm.exceptions import (
    LLMNoResponseError,
    LLMRateLimitError,
    LLMServiceUnavailableError,
    LLMTimeoutError,
)
from openhands.sdk.trajectory.capture import bind_capture


type Evaluate = Callable[[GoalContext], GoalDecision]
type Deliver = Callable[[str], Delivery]


def _same_callable(left: Callable | None, right: Callable | None) -> bool:
    return left is right or (
        isinstance(left, MethodType)
        and isinstance(right, MethodType)
        and left.__self__ is right.__self__
        and left.__func__ is right.__func__
    )


@dataclass(frozen=True)
class _LocalGoalRequest:
    goal: Goal
    send_objective: bool
    inspect_iteration_limit: bool
    judge_policy_id: str | None
    evaluate: Evaluate | None
    run: Callable[[], object]
    deliver: Deliver | None
    can_run: Callable[[], bool] | None

    def matches(self, other: _LocalGoalRequest) -> bool:
        return (
            self.goal == other.goal
            and self.send_objective == other.send_objective
            and self.inspect_iteration_limit == other.inspect_iteration_limit
            and self.judge_policy_id == other.judge_policy_id
            and _same_callable(self.evaluate, other.evaluate)
            and _same_callable(self.run, other.run)
            and _same_callable(self.deliver, other.deliver)
            and _same_callable(self.can_run, other.can_run)
        )


@dataclass(frozen=True)
class _GoalRetry:
    records: tuple[GoalRecord, ...]
    start: int
    ctx: GoalContext | None = None
    progress: bool = True
    scheduled_pause: bool = False


@dataclass(frozen=True)
class _LocalGoalCall:
    request: _LocalGoalRequest
    revision: object
    outcome: GoalResult | _GoalRetry


def _previous_local_call(
    conversation: LocalConversation, request: _LocalGoalRequest
) -> _GoalRetry | GoalResult | None:
    call = conversation._goal_call
    goal_id = request.goal.goal_id
    if call is not None and call.revision != conversation._goal_revision():
        conversation._goal_call = None
        if call.request.goal.goal_id == goal_id:
            return _interrupted("reconciliation_required", [])
        call = None
    if call is not None and call.request.goal.goal_id == goal_id:
        if not call.request.matches(request) or conversation._active_goal is not None:
            return _interrupted("reconciliation_required", [])
        return call.outcome
    if reason := prior_claim(conversation, goal_id):
        return _interrupted(reason, [])
    return None


def _terminal_result(
    conversation: LocalConversation, request: _LocalGoalRequest, result: GoalResult
) -> GoalResult:
    if result.status not in ("complete", "stopped", "capped"):
        return result
    revision = conversation._goal_revision()
    record_terminal(conversation, request.goal.goal_id, result)
    if revision != conversation._goal_revision():
        return _interrupted("superseded", list(result.records))
    conversation._goal_call = _LocalGoalCall(request, revision, result)
    return result


def deliver_goal_message(
    conversation: BaseConversation,
    feedback: str,
    *,
    allow_paused: bool = False,
    allow_iteration_limit: bool = False,
) -> Delivery:
    """Deliver one attributed correction through the conversation's normal hooks."""
    if isinstance(conversation, LocalConversation):
        with conversation.state:
            status = conversation.state.execution_status
            resume = (
                allow_paused and status == ConversationExecutionStatus.PAUSED
            ) or (allow_iteration_limit and at_iteration_limit(conversation))
            sent, admitted = conversation._send_goal_message(feedback, resume=resume)
            return "superseded" if sent == "delivered" and not admitted else sent

    if isinstance(conversation, RemoteConversation):
        delivery = conversation._goal_delivery
        if delivery is None:
            remote = RemoteGoal(conversation, None)
        else:
            remote, expected = delivery
            if expected != feedback or remote.view.delivery is not None:
                return "superseded"
        resume = (allow_paused and remote.view.resume_from == "paused") or (
            allow_iteration_limit
            and (
                remote.view.resume_from == "iteration_limit"
                or remote.view.boundary == "iteration_limit"
            )
        )
        sent, admitted = remote.send(feedback, resume=resume)
        return "superseded" if sent == "delivered" and not admitted else sent

    if goal_admission(conversation):
        return "superseded"
    start = len(conversation.state.events)
    conversation.send_message(feedback, sender=GOAL_LOOP_SENDER)
    events = conversation.state.events[start:]
    messages = [e for e in events if isinstance(e, MessageEvent) and e.source == "user"]
    if len(messages) != 1:
        return "superseded"
    message = messages[0]
    if any(
        isinstance(e, HookExecutionEvent) and e.message_id == message.id and e.blocked
        for e in events
    ):
        return "blocked"
    if message.sender not in (
        None,
        GOAL_LOOP_SENDER,
    ) or message.llm_message.content != [TextContent(text=feedback)]:
        return "superseded"
    return "delivered"


def _evidence(event: Event) -> Event:
    if isinstance(event, SystemPromptEvent):
        # Runtime executors can hold locks and must stay with their owner.
        tools = [tool.model_copy(update={"executor": None}) for tool in event.tools]
        event = event.model_copy(update={"tools": tools})
    return event.model_copy(deep=True)


def _evaluate_detached(evaluate: Evaluate, ctx: GoalContext) -> GoalDecision:
    events = tuple(_evidence(event) for event in ctx.events)
    return evaluate(replace(ctx, events=events))


def _interrupted(reason: GoalAsked | str, records: list[GoalRecord]) -> GoalResult:
    if isinstance(reason, GoalAsked):
        return GoalResult("interrupted", "pending_ask", tuple(records), ask=reason)
    if reason == "budget_exhausted":
        return GoalResult("capped", reason, tuple(records))
    return GoalResult("interrupted", reason, tuple(records))


def _commit(
    ctx: GoalContext,
    decision: GoalDecision,
    records: list[GoalRecord],
    deliver: Callable[[str], tuple[Delivery, bool]],
    allowed: bool,
) -> GoalResult | None:
    status = resolve(ctx, decision, can_continue=allowed)
    if status is not None:
        reason = decision.reason if isinstance(decision, Stop) else status
        if status == "capped":
            reason = (
                "followup_limit" if not ctx.remaining_followups else "budget_exhausted"
            )
        return GoalResult(status, reason, tuple(records), value=decision.value)
    assert isinstance(decision, Continue)
    sent, admitted = deliver(decision.feedback)
    records[-1] = replace(records[-1], delivery=sent)
    if not admitted:
        return _interrupted("superseded" if sent == "delivered" else sent, records)
    return None


def _drive(
    goal: Goal,
    run: Callable[[], object],
    evaluate: Evaluate,
    deliver: Deliver | None,
    can_run: Callable[[], bool] | None,
    *,
    conversation: BaseConversation | None = None,
    send_objective: bool = False,
    inspect_iteration_limit: bool = False,
    claim_id: bool = False,
    judge_policy_id: str | None = None,
) -> GoalResult:
    records: list[GoalRecord] = []
    scheduled_pause = False
    local = conversation if isinstance(conversation, LocalConversation) else None
    lock = local.state if local else nullcontext()
    legacy_judge = local is not None and judge_policy_id is not None
    native_run = local is not None and _same_callable(run, local.run)
    inspect_iteration_limit = inspect_iteration_limit or legacy_judge
    request = _LocalGoalRequest(
        goal,
        send_objective,
        inspect_iteration_limit,
        judge_policy_id,
        evaluate if judge_policy_id is None else None,
        run,
        deliver,
        can_run,
    )
    retry: _GoalRetry | None = None

    if claim_id and local and can_run is not None:
        with lock:
            previous = _previous_local_call(local, request)
            if isinstance(previous, GoalResult):
                return previous

    if can_run is not None and not can_run():
        return _interrupted("budget_exhausted", records)
    remote = (
        RemoteGoal(conversation, goal.goal_id if claim_id else None)
        if isinstance(conversation, RemoteConversation)
        else None
    )

    def send(text: str, *, initial: bool = False) -> tuple[Delivery, bool]:
        if deliver is None:
            if remote:
                return remote.send(
                    text, resume=initial or remote.view.boundary == "iteration_limit"
                )
            if local:
                resume = (
                    initial
                    or scheduled_pause
                    or (inspect_iteration_limit and at_iteration_limit(local))
                )
                return local._send_goal_message(text, resume=resume)
            assert conversation is not None
            sent = deliver_goal_message(conversation, text)
        elif remote:
            with remote.conversation.state._lock:
                if remote.conversation._goal_delivery is not None:
                    return "superseded", False
                remote.conversation._goal_delivery = (remote, text)
            try:
                sent = deliver(text)
            finally:
                with remote.conversation.state._lock:
                    remote.conversation._goal_delivery = None
            if remote.view.delivery == "delivered":
                return "delivered", sent == "delivered" and remote.view.reason is None
            if sent == "delivered":
                return "superseded", False
        elif local:
            if local._goal_delivery is not None:
                return "superseded", False
            before = local._goal_generation()
            first = len(local.state.events)
            local._goal_delivery = (local._goal_revision(), text)
            try:
                sent = deliver(text)
            finally:
                local._goal_delivery = None
            messages = [
                event
                for event in local.state.events[first:]
                if isinstance(event, MessageEvent) and event.source == "user"
            ]
            if messages and messages[0].sender == GOAL_LOOP_SENDER:
                expected = (messages[0].id, before[1], before[2])
                return "delivered", (
                    sent == "delivered"
                    and local._goal_generation() == expected
                    and not local._goal_waiting()
                )
            if sent == "delivered":
                return "superseded", False
        else:
            sent = deliver(text)
        if sent not in ("delivered", "blocked", "superseded"):
            raise TypeError(
                "Goal delivery must return delivered, blocked, or superseded."
            )
        return sent, sent == "delivered"

    with lock:
        if claim_id and local:
            previous = _previous_local_call(local, request)
            if isinstance(previous, GoalResult):
                return previous
            retry = previous
        if conversation is not None:
            reason = remote.view.reason if remote else goal_admission(conversation)
            if reason:
                return _interrupted(reason, records)
        if claim_id and local:
            if retry is not None:
                local._goal_call = None
                records.extend(retry.records)
            else:
                revision = local._goal_revision()
                record_claim(local, goal.goal_id)
                if revision != local._goal_revision():
                    return _interrupted("superseded", records)
        if send_objective and retry is None:
            sent, admitted = send(goal.objective, initial=True)
            if not admitted:
                return _interrupted(
                    "superseded" if sent == "delivered" else sent, records
                )
        generation = local._goal_generation() if local else None
        ready_revision = local._goal_revision() if local else None
        start = len(conversation.state.events) if conversation and not remote else 0
        if retry is not None:
            start = retry.start

    while True:
        if (send_objective or records) and can_run is not None and not can_run():
            result = _interrupted("budget_exhausted", records)
            if claim_id and local:
                with lock:
                    if (
                        ready_revision != local._goal_revision()
                        or local._active_goal is not None
                    ):
                        return _interrupted("superseded", records)
                    return _terminal_result(local, request, result)
            return result
        if retry is not None and retry.ctx is not None:
            ctx = retry.ctx
            assert local is not None
            with lock:
                if not is_current(local, ctx):
                    return _interrupted("superseded", records)
            scheduled_pause = retry.scheduled_pause
            progress = retry.progress
            retry = None
        else:
            retry = None
            scheduled_pause = False
            progress = True
            if remote:
                try:
                    with remote.conversation._goal_run(remote.view.revision):
                        attempt = run()
                except RemoteGoalSuperseded:
                    return _interrupted("superseded", records)
            elif local:
                assert generation is not None
                if generation != local._goal_generation():
                    return _interrupted("superseded", records)
                active = None
                try:
                    with local._goal_run(generation) as active:
                        attempt = run()
                except ConversationRunError as exc:
                    with lock:
                        if (
                            claim_id
                            and active is not None
                            and local._active_goal is None
                            and native_run
                            and isinstance(local.agent, Agent)
                            and local.state.execution_status
                            == ConversationExecutionStatus.ERROR
                            and active.expected == local._goal_generation()
                            and not local._goal_waiting()
                            and isinstance(
                                exc.original_exception,
                                (
                                    LLMNoResponseError,
                                    LLMRateLimitError,
                                    LLMServiceUnavailableError,
                                    LLMTimeoutError,
                                ),
                            )
                        ):
                            local._goal_call = _LocalGoalCall(
                                request,
                                local._goal_revision(),
                                _GoalRetry(tuple(records), start),
                            )
                    raise
                generation = active.expected
                scheduled_pause = active.paused
            else:
                attempt = run()
            with lock:
                if local and generation != local._goal_generation():
                    return _interrupted("superseded", records)
                if conversation is None:
                    ctx = goal.context(len(records), attempt=attempt)
                elif remote:
                    ctx = remote.snapshot(
                        goal, len(records), attempt, inspect_iteration_limit
                    )
                    if not isinstance(ctx, GoalContext):
                        return _interrupted(ctx, records)
                else:
                    ctx = snapshot(
                        conversation,
                        goal,
                        len(records),
                        attempt=attempt,
                        inspect_iteration_limit=inspect_iteration_limit,
                        scheduled_pause=scheduled_pause,
                    )
                    if not isinstance(ctx, GoalContext):
                        return _interrupted(ctx, records)
                    progress = made_progress(conversation, start)
                    if not progress and not scheduled_pause:
                        # A filtered reply can exhaust the turn without an agent event.
                        if not (
                            local
                            and not legacy_judge
                            and ctx.boundary == "iteration_limit"
                            and any(
                                isinstance(event, ConversationErrorEvent)
                                and event.code == "MaxIterationsReached"
                                for event in local.state.events[start:]
                            )
                        ):
                            return _interrupted("no_new_work", records)
                        ctx = replace(ctx, empty_turn=True)
                        progress = True

        records.append(
            GoalRecord(ctx.evaluation_id, ctx.round, None, boundary=ctx.boundary)
        )
        try:
            with (
                bind_capture(conversation) if conversation else nullcontext(),
                llm_call_context_scope(local.get_llm_call_context())
                if local
                else nullcontext(),
            ):
                decision = (
                    _evaluate_detached(evaluate, ctx)
                    if conversation and judge_policy_id is None
                    else evaluate(ctx)
                )
            if not isinstance(decision, (Complete, Continue, Stop)):
                raise TypeError(
                    "Goal evaluator must return Complete, Continue, or Stop."
                )
        except Exception as exc:
            if claim_id and legacy_judge and local:
                with lock:
                    if is_current(local, ctx):
                        local._goal_call = _LocalGoalCall(
                            request,
                            ctx._revision,
                            _GoalRetry(
                                tuple(records[:-1]),
                                start,
                                ctx,
                                progress,
                                scheduled_pause,
                            ),
                        )
            return GoalResult("error", "evaluation_error", tuple(records), error=exc)
        records[-1] = replace(records[-1], decision=decision)
        allowed = True
        if isinstance(decision, Continue) and ctx.remaining_followups:
            allowed = (
                can_run()
                if can_run is not None
                else ctx.boundary != "iteration_limit" or legacy_judge
            )
        with lock:
            if remote:
                current = remote_boundary(remote.conversation, AdmitGoal())
                if current.revision != ctx._revision or current.reason not in (
                    None,
                    "budget_exhausted",
                ):
                    return _interrupted("superseded", records)
                allowed = allowed and current.reason is None
            elif conversation is not None:
                if not is_current(conversation, ctx):
                    return _interrupted("superseded", records)
                if not progress and isinstance(decision, Complete):
                    return _interrupted("no_new_work", records)
                allowed = allowed and can_continue(conversation)
            if result := _commit(ctx, decision, records, send, allowed):
                if claim_id and local:
                    return _terminal_result(local, request, result)
                return result
            generation = local._goal_generation() if local else None
            ready_revision = local._goal_revision() if local else None
            start = len(conversation.state.events) if conversation and not remote else 0


def run_goal_loop(
    objective: str,
    *,
    run: Callable[[], object],
    evaluate: Evaluate,
    deliver: Deliver,
    max_followups: int,
    goal_id: str | None = None,
    can_run: Callable[[], bool] | None = None,
    conversation: BaseConversation | None = None,
    send_objective: bool = False,
    inspect_iteration_limit: bool = False,
) -> GoalResult:
    """Drive a custom transport with optional SDK conversation guards."""
    goal = Goal(objective, max_followups, uuid4().hex if goal_id is None else goal_id)
    return _drive(
        goal,
        run,
        evaluate,
        deliver,
        can_run,
        conversation=conversation,
        claim_id=goal_id is not None,
        send_objective=send_objective,
        inspect_iteration_limit=inspect_iteration_limit,
    )


@overload
def run_goal(
    conversation: BaseConversation,
    objective: str,
    judge_llm: LLM,
    *,
    max_iterations: int = 10,
    goal_id: str | None = None,
) -> GoalOutcome | GoalAsked: ...


@overload
def run_goal(
    conversation: BaseConversation,
    objective: str,
    *,
    evaluate: Evaluate,
    max_followups: int = 9,
    send_objective: bool = True,
    run: Callable[[], object] | None = None,
    can_run: Callable[[], bool] | None = None,
    goal_id: str | None = None,
    inspect_iteration_limit: bool = False,
) -> GoalResult: ...


def run_goal(
    conversation: BaseConversation,
    objective: str,
    judge_llm: LLM | None = None,
    *,
    max_iterations: int = 10,
    evaluate: Evaluate | None = None,
    max_followups: int | None = None,
    send_objective: bool = True,
    run: Callable[[], object] | None = None,
    can_run: Callable[[], bool] | None = None,
    goal_id: str | None = None,
    inspect_iteration_limit: bool = False,
) -> GoalResult | GoalOutcome | GoalAsked:
    """Run a bounded goal using a trusted evaluator or a transcript judge."""
    if (judge_llm is None) == (evaluate is None):
        raise ValueError("Provide either an evaluator or a judge LLM.")
    if judge_llm is not None:
        if max_followups is not None:
            raise ValueError("Use max_iterations with a judge LLM.")
        controller = GoalController(
            objective, judge_llm, max_iterations=max_iterations, goal_id=goal_id
        )
        goal = controller.goal
        judge_policy_id = controller.policy_id
        evaluate = partial(controller.evaluate, conversation=conversation)
    else:
        if max_iterations != 10:
            raise ValueError("Use max_followups with an evaluator.")
        assert evaluate is not None
        judge_policy_id = None
        goal = Goal(
            objective,
            9 if max_followups is None else max_followups,
            uuid4().hex if goal_id is None else goal_id,
        )
    result = _drive(
        goal,
        conversation.run if run is None else run,
        evaluate,
        None,
        can_run,
        conversation=conversation,
        send_objective=send_objective,
        inspect_iteration_limit=inspect_iteration_limit,
        claim_id=goal_id is not None,
        judge_policy_id=judge_policy_id,
    )
    if judge_llm is None:
        return result
    if result.ask is not None:
        return result.ask
    if result.error is not None:
        raise result.error
    if result.status in ("complete", "capped") and result.value is not None:
        # A caller can mutate its verdict without changing the cached decision.
        return GoalOutcome(
            status=result.status, iterations=result.iterations, verdict=result.value
        ).model_copy(deep=True)
    raise RuntimeError(f"Goal interrupted: {result.reason}")
