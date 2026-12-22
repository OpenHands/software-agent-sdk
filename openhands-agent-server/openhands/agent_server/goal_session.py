from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Self

from openhands.agent_server.exceptions import ConversationAlreadyRunning
from openhands.sdk.conversation.event_store import UNREADABLE_EVENT_FILE_CODE
from openhands.sdk.conversation.goal import (
    Delivery,
    GoalAsked,
    GoalContext,
    GoalContinue,
    GoalController,
    GoalDecision,
    GoalDone,
    GoalOutcome,
    GoalStatus,
    GoalStatusName,
    GoalVerdict,
    goal_admission,
)
from openhands.sdk.conversation.goal.boundary import is_current, made_progress
from openhands.sdk.conversation.goal.controller import GoalPhase
from openhands.sdk.conversation.goal.prompts import FOLLOWUP_PROMPT, RESUME_PROMPT
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.conversation.types import GOAL_LOOP_SENDER
from openhands.sdk.event import (
    ActionEvent,
    AgentErrorEvent,
    MessageEvent,
    ObservationEvent,
)
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.event.conversation_state import ConversationStateUpdateEvent
from openhands.sdk.event.types import ROOT_PARENT_ID
from openhands.sdk.llm import LLM


@dataclass
class GoalRun:
    conversation: LocalConversation
    generation: tuple[str | None, int, int]
    on_start: Callable[[], bool] | None = None

    def run(self) -> None:
        with self.conversation._goal_run(self.generation, on_start=self.on_start):
            self.conversation.run()

    async def arun(self) -> None:
        with self.conversation._goal_run(self.generation, on_start=self.on_start):
            await self.conversation.arun()


def last_goal_event(
    conversation: LocalConversation,
) -> ConversationStateUpdateEvent | None:
    state = conversation.state
    receipt = state.goal_receipt
    if state.goal is None or receipt is None:
        return None
    return ConversationStateUpdateEvent(
        id=receipt.id,
        parent_id=receipt.parent_id,
        timestamp=receipt.timestamp,
        key="goal",
        value=state.goal,
    )


def _new_work_since_block(
    conversation: LocalConversation, receipt: ConversationStateUpdateEvent
) -> bool:
    state = conversation.state
    if receipt.id not in state.events:
        return False
    start = state.events.get_index(receipt.id) + 1
    branch = list(state.walk_back(until=receipt.id))
    branch_ids = {event.id for event in branch}
    # Internal recovery messages also use source="user" and no sender.
    submitted = None
    for i in range(len(state.events) - 1, start - 1, -1):
        event = state.events[i]
        if (
            isinstance(event, ConversationStateUpdateEvent)
            and event.key == "goal_input"
            and event.parent_id in branch_ids
        ):
            submitted = event.value
            break
    return any(
        event.id == submitted
        or (event.source == "agent" and isinstance(event, (ActionEvent, MessageEvent)))
        for event in branch
    )


def _settled_running_attempt(
    conversation: LocalConversation, anchor: str | None
) -> bool:
    state = conversation.state
    events = state.events
    if anchor is None or anchor not in events:
        return False
    active = list(state.walk_back(until=anchor))
    active_ids = {event.id for event in active}
    observed = {
        event.action_id for event in active if isinstance(event, ObservationEvent)
    }
    if any(
        isinstance(event, AgentErrorEvent)
        and event.action_id not in observed
        and (
            event.recovery_reason == "server_restart"
            or event.cancelled
            # Legacy event serialization omits cancellation metadata.
            or (
                event.action_id is None
                and event.error
                in (
                    "Tool call cancelled by interrupt.",
                    "Tool call interrupted before completion. "
                    "The conversation was paused.",
                )
            )
        )
        for event in active
        if event.id != anchor
    ):
        return False
    start = events.get_index(anchor)
    sequence = events.get_seq(start)
    for i in range(start + 1, len(events)):
        sequence += 1
        event = events[i]
        if events.get_seq(i) != sequence or (
            isinstance(event, ConversationErrorEvent)
            and event.code == UNREADABLE_EVENT_FILE_CODE
        ):
            return False
        if (
            isinstance(event, ActionEvent)
            and event.action is not None
            and event.id not in active_ids
        ):
            return False
    return True


def _resumable(
    conversation: LocalConversation,
) -> tuple[ConversationStateUpdateEvent | None, GoalStatus]:
    value = conversation.state.goal
    if value is None:
        raise ValueError("no_resumable_goal")
    last = GoalStatus.model_validate(value)
    if last.status != "interrupted":
        raise ValueError("no_resumable_goal")
    event = last_goal_event(conversation)
    if event is None:
        if (
            last.goal_id is not None
            or last.policy_id is not None
            or last.phase is not None
        ):
            raise ValueError("goal_reconciliation_required")
        return None, last
    anchor = event.parent_id
    if anchor not in (None, ROOT_PARENT_ID) and not any(
        e.id == anchor for e in conversation.state.walk_back(until=anchor)
    ):
        raise ValueError("no_resumable_goal")
    if last.phase in ("delivering", "checking"):
        raise ValueError("goal_reconciliation_required")
    if last.phase == "running" and not _settled_running_attempt(conversation, anchor):
        raise ValueError("goal_reconciliation_required")
    if last.phase == "ready":
        events = conversation.state.events
        prompt = (
            events[events.get_index(anchor)]
            if anchor is not None and anchor in events
            else None
        )
        if not isinstance(prompt, MessageEvent) or prompt.sender != GOAL_LOOP_SENDER:
            raise ValueError("goal_reconciliation_required")
    if (
        last.delivery == "blocked"
        and (last.attempts or last.iteration)
        and not _new_work_since_block(conversation, event)
    ):
        raise ValueError("goal_feedback_blocked")
    return event, last


@dataclass
class GoalSession:
    """Persist one server goal's decisions and delivery receipts."""

    conversation: LocalConversation
    controller: GoalController
    revision: tuple[object, ...]
    prompt: str
    prepare_anchor: str
    start: int = 0
    runner: GoalRun | None = None
    attempts: int = 0
    retry: GoalContext | None = None
    status: ConversationStateUpdateEvent | None = None
    check_revision: object = None
    kept_revision: tuple[object, ...] | None = None
    kept_run: bool = False
    outcome: GoalOutcome | None = None
    closed: bool = False
    started: bool = False
    stop_requested: bool = False
    preserve_attempt_on_stop: bool = False

    @classmethod
    def prepare(
        cls,
        conversation: LocalConversation,
        objective: str | None,
        judge_llm: LLM | None,
        max_iterations: int | None,
    ) -> Self:
        with conversation.state:
            reason = goal_admission(conversation)
            if isinstance(reason, GoalAsked):
                raise ValueError("pending_ask")
            if reason == "running":
                raise ConversationAlreadyRunning()
            if reason is not None:
                raise ValueError(reason)
            if judge_llm is None:
                judge_llm = getattr(conversation.agent, "llm", None)
            if judge_llm is None:
                raise ValueError("no_judge_llm")
            receipt = previous = None
            if objective is None:
                receipt, previous = _resumable(conversation)
                objective = previous.objective
                if max_iterations is None:
                    max_iterations = previous.max_iterations
            assert max_iterations is not None
            controller = GoalController(
                objective,
                judge_llm,
                max_iterations=max_iterations,
                goal_id=previous.goal_id if previous else None,
            )
            session = cls(
                conversation,
                controller,
                conversation._goal_revision(),
                controller.start(),
                conversation.state._resolve_active_leaf() or ROOT_PARENT_ID,
                status=receipt,
            )
            if previous:
                legacy = previous.goal_id is None and previous.policy_id is None
                if not legacy and previous.policy_id != controller.policy_id:
                    raise ValueError("goal_policy_mismatch")
                controller.iteration = min(previous.iteration, max_iterations)
                session.attempts = max(previous.attempts, previous.iteration)
                if (
                    previous.evaluation_id
                    and previous.delivery in (None, "superseded")
                    and controller.iteration < session.attempts <= max_iterations
                ):
                    ctx = controller.snapshot(conversation)
                    if (
                        isinstance(ctx, GoalContext)
                        and ctx.evaluation_id == previous.evaluation_id
                    ):
                        session.retry = ctx
                if session.attempts or previous.delivery not in (
                    "blocked",
                    "superseded",
                ):
                    session.prompt = RESUME_PROMPT
            return session

    def _record(
        self,
        status: GoalStatusName,
        *,
        verdict: GoalVerdict | None = None,
        evaluation_id: str | None = None,
        delivery: Delivery | None = None,
        anchor: str | None = None,
        phase: GoalPhase | None = None,
    ) -> None:
        anchor = anchor or (
            self.status.parent_id
            if self.status and status == "interrupted"
            else self.conversation.state._resolve_active_leaf()
        )
        event = ConversationStateUpdateEvent(
            key="goal",
            parent_id=anchor,
            value=GoalStatus(
                active=status == "running",
                attempts=self.attempts,
                status=status,
                phase=phase,
                goal_id=self.controller.goal_id,
                policy_id=self.controller.policy_id,
                iteration=self.controller.iteration,
                max_iterations=self.controller.max_iterations,
                objective=self.controller.objective,
                verdict=verdict,
                evaluation_id=evaluation_id,
                delivery=delivery,
            ).model_dump(),
        )
        stamped = self.conversation.state._stamp_parent_id(event)
        assert isinstance(stamped, ConversationStateUpdateEvent)
        self.status = stamped
        self.closed = status != "running"
        if self.closed:
            # Final judge usage changes stats in place, outside the agent run.
            self.conversation.state.save_soon()
        self.conversation._on_event(self.status)

    def _start_attempt(self, current: Callable[[], bool]) -> bool:
        if self.closed or not current() or not self._owns_status():
            return False
        assert self.status is not None and self.runner is not None
        ready = self.status
        previous = GoalStatus.model_validate(ready.value)
        if previous.phase not in ("ready", "running"):
            return False
        new_attempt = previous.phase == "ready"
        self.attempts += int(new_attempt)
        self._record(
            "running",
            phase="running",
            delivery=previous.delivery,
            evaluation_id=previous.evaluation_id,
            verdict=previous.verdict,
        )
        if not self._owns_status():
            return False
        if (
            current()
            and self.runner.generation == self.conversation._goal_generation()
            and not self.conversation._goal_waiting()
        ):
            return True
        self.attempts -= int(new_attempt)
        self._record(
            "interrupted",
            phase=previous.phase,
            delivery=previous.delivery,
            anchor=ready.parent_id,
            evaluation_id=previous.evaluation_id,
            verdict=previous.verdict,
        )
        return False

    def _publish(
        self,
        delivery: Delivery,
        admitted: bool,
        current: Callable[[], bool],
        *,
        verdict: GoalVerdict | None,
        evaluation_id: str | None,
        anchor: str | None = None,
    ) -> None:
        if admitted:
            self.runner = GoalRun(
                self.conversation,
                self.conversation._goal_generation(),
                lambda: self._start_attempt(current),
            )
            self.start = len(self.conversation.state.events)
        self._record(
            "running" if admitted else "interrupted",
            phase="ready" if delivery == "delivered" else None,
            verdict=verdict,
            evaluation_id=evaluation_id,
            delivery=delivery,
            anchor=anchor,
        )

    def _deliver(
        self,
        prompt: str,
        current: Callable[[], bool],
        *,
        verdict: GoalVerdict | None = None,
        evaluation_id: str | None = None,
        resume: bool = False,
    ) -> None:
        events = self.conversation.state.events
        revision = self.conversation._goal_revision()
        self._record(
            "running", phase="delivering", verdict=verdict, evaluation_id=evaluation_id
        )
        start = len(events)
        if not current() or revision != self.conversation._goal_revision():
            delivery, admitted = "superseded", False
        else:
            delivery, admitted = self.conversation._send_goal_message(
                prompt, is_current=current, resume=resume or verdict is None
            )
        anchor = None
        if not admitted and delivery == "delivered":
            # A publication callback can move HEAD off the delivered prompt.
            anchor = next(
                e.id
                for e in events[start:]
                if isinstance(e, MessageEvent) and e.sender == GOAL_LOOP_SENDER
            )
        self._publish(
            delivery,
            admitted,
            current,
            verdict=verdict,
            evaluation_id=evaluation_id,
            anchor=anchor,
        )

    def _owns_status(self) -> bool:
        if self.status is None:
            return True
        receipt = self.conversation.state.goal_receipt
        return receipt is not None and receipt.id == self.status.id

    def _continue_attempt(self, current: Callable[[], bool]) -> None:
        self.runner = GoalRun(
            self.conversation,
            self.conversation._goal_generation(),
            lambda: self._start_attempt(current),
        )
        self.start = len(self.conversation.state.events)
        self.kept_run = False
        self._record("running", phase="running")

    @property
    def checking(self) -> bool:
        return bool(
            self.status is not None
            and self.status.value.get("phase") == "checking"
            and not self.closed
        )

    def accept_kept_input(
        self,
        previous: tuple[str | None, int, int],
        revision: tuple[object, ...],
        event: MessageEvent,
    ) -> bool:
        after = self.conversation._goal_generation()
        if (
            self.closed
            or self.stop_requested
            or not self._owns_status()
            or after != (event.id, previous[1], previous[2])
            or event.id in self.conversation.state.blocked_messages
        ):
            return False
        if self.checking and revision == (self.kept_revision or self.check_revision):
            self.kept_revision = self.conversation._goal_revision()
            return True
        if (
            self.runner is not None
            and self.status is not None
            and self.status.value.get("phase") in ("ready", "running")
            and self.runner.generation == previous
        ):
            self.runner.generation = after
            self.kept_run = True
            return True
        return False

    def continue_kept_run(self, current: Callable[[], bool]) -> bool:
        with self.conversation.state:
            if (
                not self.kept_run
                or not current()
                or not self._owns_status()
                or self.runner is None
                or self.runner.generation != self.conversation._goal_generation()
                or self.conversation.state.execution_status
                != ConversationExecutionStatus.IDLE
                or goal_admission(self.conversation) is not None
            ):
                return False
            self.kept_run = False
            if self.status is not None and self.status.value.get("phase") == "ready":
                return True
            self._continue_attempt(current)
            return True

    def continue_kept(self, current: Callable[[], bool]) -> bool:
        with self.conversation.state:
            revision = self.kept_revision
            if (
                revision is None
                or not current()
                or not self._owns_status()
                or not self.checking
                or self.conversation._goal_revision() != revision
                or goal_admission(self.conversation) is not None
            ):
                return False
            self.kept_revision = None
            self._continue_attempt(current)
            return True

    def begin(self, current: Callable[[], bool]) -> None:
        with self.conversation.state:
            if self.closed:
                return
            if (
                self.conversation._goal_revision() != self.revision
                or not current()
                or not self._owns_status()
            ):
                self.interrupt()
                return
            if self.retry:
                self.conversation._ensure_agent_ready()
                if not is_current(self.conversation, self.retry):
                    self.interrupt()
                    return
                return
            previous = (
                GoalStatus.model_validate(self.status.value) if self.status else None
            )
            if (
                previous is not None
                and previous.phase == "running"
                and self.controller.iteration
                < self.attempts
                <= self.controller.max_iterations
            ):
                ctx = self.controller.snapshot(self.conversation)
                if isinstance(ctx, GoalContext):
                    anchor = self.status.parent_id if self.status else None
                    if any(
                        e.id != anchor
                        and e.source == "agent"
                        and isinstance(e, (ActionEvent, MessageEvent))
                        for e in self.conversation.state.walk_back(until=anchor)
                    ):
                        self.retry = ctx
                        return
                self._continue_attempt(current)
                return
            if self.attempts >= self.controller.max_iterations:
                self._record("capped")
                return
            if previous is not None and previous.phase == "ready":
                assert self.status is not None
                self._publish(
                    "delivered",
                    True,
                    current,
                    verdict=previous.verdict,
                    evaluation_id=previous.evaluation_id,
                    anchor=self.status.parent_id,
                )
                return
            if (
                previous
                and previous.delivery == "blocked"
                and previous.verdict is not None
            ):
                self._deliver(
                    FOLLOWUP_PROMPT.format(
                        iteration=previous.iteration,
                        missing=previous.verdict.missing
                        or "Some requirements are not yet verified.",
                    ),
                    current,
                    verdict=previous.verdict,
                    evaluation_id=previous.evaluation_id,
                    resume=True,
                )
                return
            self._deliver(self.prompt, current)

    def snapshot(self) -> GoalContext | None:
        with self.conversation.state:
            if not self._owns_status() or self.conversation._goal_budget_exhausted():
                return None
            if self.retry:
                result, self.retry = self.retry, None
                if not is_current(self.conversation, result):
                    return None
            else:
                if (
                    self.runner is None
                    or self.runner.generation != self.conversation._goal_generation()
                    or not made_progress(self.conversation, self.start)
                ):
                    return None
                result = self.controller.snapshot(self.conversation)
                if not isinstance(result, GoalContext):
                    return None
            self.controller.register_judge(self.conversation)
            self.check_revision = result._revision
            self.kept_run = False
            self._record(
                "running", phase="checking", evaluation_id=result.evaluation_id
            )
            if not is_current(self.conversation, result):
                return None
            return replace(
                result,
                remaining_followups=self.controller.max_iterations - self.attempts,
            )

    def commit(
        self,
        ctx: GoalContext,
        decision: GoalDecision,
        current: Callable[[], bool],
    ) -> None:
        with self.conversation.state:
            if not self._owns_status():
                self.closed = True
                return
            if self.continue_kept(current):
                return
            step = (
                self.controller.commit(self.conversation, ctx, decision)
                if current()
                else None
            )
            if isinstance(step, GoalDone):
                self.outcome = step.outcome
                self._record(
                    self.outcome.status,
                    verdict=self.outcome.verdict,
                    evaluation_id=ctx.evaluation_id,
                )
            elif isinstance(step, GoalContinue):
                self._deliver(
                    step.followup,
                    current,
                    verdict=step.verdict,
                    evaluation_id=ctx.evaluation_id,
                )
            else:
                if self.kept_revision == self.conversation._goal_revision():
                    self._record(
                        "interrupted",
                        phase="running",
                        anchor=self.conversation.state._resolve_active_leaf(),
                    )
                else:
                    self._record(
                        "interrupted",
                        evaluation_id=ctx.evaluation_id,
                        delivery="superseded",
                    )

    def _retryable_agent_failure(self) -> bool:
        if (
            self.conversation.state.execution_status
            != ConversationExecutionStatus.ERROR
            or self.runner is None
            or made_progress(self.conversation, self.start)
        ):
            return False
        event = next(self.conversation.state.walk_back(), None)
        return (
            isinstance(event, ConversationErrorEvent)
            and event.classification is not None
            and event.classification.retryable
            and event.code
            in (
                "LLMTimeoutError",
                "LLMNoResponseError",
                "LLMServiceUnavailableError",
                "LLMRateLimitError",
            )
        )

    def interrupt(
        self, failed_evaluation_id: str | None = None, preserve_attempt: bool = False
    ) -> None:
        with self.conversation.state:
            if self.closed:
                return
            self.closed = True
            if not self._owns_status():
                return
            if self.status is None:
                self._record(
                    "interrupted", delivery="superseded", anchor=self.prepare_anchor
                )
            elif self.status.value["active"]:
                last = GoalStatus.model_validate(self.status.value)
                if (
                    last.phase == "checking"
                    and self.kept_revision == self.conversation._goal_revision()
                ):
                    self._record(
                        "interrupted",
                        phase="running",
                        anchor=self.conversation.state._resolve_active_leaf(),
                    )
                    return
                resume_run = last.phase == "running" and (
                    self.preserve_attempt_on_stop
                    or preserve_attempt
                    and (
                        (
                            self.runner is not None
                            and self.runner.generation[1]
                            != self.conversation._goal_generation()[1]
                        )
                        or self.conversation.state.execution_status
                        in (
                            ConversationExecutionStatus.PAUSED,
                            ConversationExecutionStatus.WAITING_FOR_CONFIRMATION,
                        )
                        or isinstance(goal_admission(self.conversation), GoalAsked)
                        or self._retryable_agent_failure()
                    )
                )
                if last.phase in ("delivering", "ready") or resume_run:
                    self._record(
                        "interrupted",
                        phase=last.phase,
                        delivery=last.delivery,
                        evaluation_id=last.evaluation_id,
                        verdict=last.verdict,
                    )
                else:
                    self._record(
                        "interrupted",
                        evaluation_id=failed_evaluation_id
                        or (last.evaluation_id if last.phase == "checking" else None),
                    )
