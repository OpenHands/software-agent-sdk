from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Self

from openhands.agent_server.exceptions import ConversationAlreadyRunning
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
from openhands.sdk.conversation.goal.prompts import RESUME_PROMPT
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.types import GOAL_LOOP_SENDER
from openhands.sdk.event import ActionEvent, LLMConvertibleEvent, MessageEvent
from openhands.sdk.event.conversation_state import ConversationStateUpdateEvent
from openhands.sdk.event.types import ROOT_PARENT_ID
from openhands.sdk.llm import LLM


@dataclass(frozen=True)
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
    # Internal recovery messages also use source="user" and no sender.
    submitted = next(
        (
            e.value
            for e in reversed(state.events[start:])
            if isinstance(e, ConversationStateUpdateEvent) and e.key == "goal_input"
        ),
        None,
    )
    return any(
        event.id == submitted
        or (event.source == "agent" and isinstance(event, (ActionEvent, MessageEvent)))
        for event in state.walk_back(until=receipt.id)
    )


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
    if last.phase in ("delivering", "running", "checking"):
        raise ValueError("goal_reconciliation_required")
    if last.phase == "ready":
        latest = next(
            (
                e
                for e in conversation.state.walk_back()
                if isinstance(e, LLMConvertibleEvent)
            ),
            None,
        )
        if (
            not isinstance(latest, MessageEvent)
            or latest.id != anchor
            or latest.sender != GOAL_LOOP_SENDER
        ):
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
    start: int = 0
    runner: GoalRun | None = None
    attempts: int = 0
    retry: GoalContext | None = None
    status: ConversationStateUpdateEvent | None = None
    outcome: GoalOutcome | None = None
    closed: bool = False
    started: bool = False
    stop_requested: bool = False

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
                    and previous.delivery is None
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
        if ready.value["phase"] != "ready":
            return False
        self.attempts += 1
        self._record("running", phase="running")
        if not self._owns_status():
            return False
        if (
            current()
            and self.runner.generation == self.conversation._goal_generation()
            and not self.conversation._goal_waiting()
        ):
            return True
        self.attempts -= 1
        self._record(
            "interrupted",
            phase="ready",
            delivery="delivered",
            anchor=ready.parent_id,
            evaluation_id=ready.value["evaluation_id"],
            verdict=ready.value["verdict"],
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
                prompt, is_current=current, resume=verdict is None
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
            if self.attempts >= self.controller.max_iterations:
                self._record("capped")
                return
            if self.status and self.status.value.get("phase") == "ready":
                previous = GoalStatus.model_validate(self.status.value)
                self._publish(
                    "delivered",
                    True,
                    current,
                    verdict=previous.verdict,
                    evaluation_id=previous.evaluation_id,
                    anchor=self.status.parent_id,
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
            self._record(
                "running", phase="checking", evaluation_id=result.evaluation_id
            )
            if not is_current(self.conversation, result):
                return None
            # An interrupted run spends an attempt even without a completed audit.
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
                self._record(
                    "interrupted",
                    evaluation_id=ctx.evaluation_id,
                    delivery="superseded",
                )

    def interrupt(self, failed_evaluation_id: str | None = None) -> None:
        with self.conversation.state:
            if self.closed:
                return
            self.closed = True
            if not self._owns_status():
                return
            if self.status is None:
                self._record("interrupted", delivery="superseded")
            elif self.status.value["active"]:
                last = GoalStatus.model_validate(self.status.value)
                if last.phase in ("delivering", "ready"):
                    self._record(
                        "interrupted",
                        phase=last.phase,
                        delivery=last.delivery,
                        evaluation_id=last.evaluation_id,
                        verdict=last.verdict,
                    )
                else:
                    self._record("interrupted", evaluation_id=failed_evaluation_id)
