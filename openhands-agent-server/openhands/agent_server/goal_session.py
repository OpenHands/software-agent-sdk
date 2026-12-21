from collections.abc import Callable
from dataclasses import dataclass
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
from openhands.sdk.conversation.goal.boundary import made_progress
from openhands.sdk.conversation.goal.prompts import RESUME_PROMPT
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.event import ActionEvent, HookExecutionEvent, MessageEvent
from openhands.sdk.event.ask_user import is_from_user
from openhands.sdk.event.conversation_state import ConversationStateUpdateEvent
from openhands.sdk.event.types import ROOT_PARENT_ID
from openhands.sdk.llm import LLM


def last_goal_event(
    conversation: LocalConversation,
) -> ConversationStateUpdateEvent | None:
    # State updates are side records, so walk_back() never visits them.
    events = conversation.state.events
    for i in range(len(events) - 1, -1, -1):
        event = events[i]
        if isinstance(event, ConversationStateUpdateEvent) and event.key == "goal":
            return event
    return None


def _new_work_since_block(
    conversation: LocalConversation, receipt: ConversationStateUpdateEvent
) -> bool:
    state = conversation.state
    for event in state.walk_back(until=receipt.id):
        if event.source == "agent" and isinstance(event, (ActionEvent, MessageEvent)):
            return True
        # Internal recovery messages also use source="user" and no sender.
        if event.id == conversation._submitted_message_id and is_from_user(event):
            start = state.events.get_index(receipt.id) + 1
            return event.id not in state.blocked_messages and not any(
                isinstance(hook, HookExecutionEvent)
                and hook.message_id == event.id
                and hook.blocked
                for hook in state.events[start:]
            )
    return False


def _resumable(conversation: LocalConversation) -> GoalStatus:
    event = last_goal_event(conversation)
    if event is None:
        raise ValueError("no_resumable_goal")
    last = GoalStatus.model_validate(event.value)
    if last.status != "interrupted":
        raise ValueError("no_resumable_goal")
    anchor = event.parent_id
    if anchor not in (None, ROOT_PARENT_ID) and not any(
        e.id == anchor for e in conversation.state.walk_back(until=anchor)
    ):
        raise ValueError("no_resumable_goal")
    if (
        last.delivery == "blocked"
        and last.iteration
        and not _new_work_since_block(conversation, event)
    ):
        raise ValueError("goal_feedback_blocked")
    return last


@dataclass
class GoalSession:
    """Persist one server goal's decisions and delivery receipts."""

    conversation: LocalConversation
    controller: GoalController
    revision: tuple[object, ...]
    prompt: str
    start: int = 0
    generation: tuple[str | None, int, int] | None = None
    status: ConversationStateUpdateEvent | None = None
    outcome: GoalOutcome | None = None
    closed: bool = False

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
            previous = None
            if objective is None:
                previous = _resumable(conversation)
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
            prompt = controller.start()
            if previous:
                legacy = previous.goal_id is None and previous.policy_id is None
                if not legacy and previous.policy_id != controller.policy_id:
                    raise ValueError("goal_policy_mismatch")
                controller.iteration = min(previous.iteration, max_iterations)
                if previous.iteration or previous.delivery not in (
                    "blocked",
                    "superseded",
                ):
                    prompt = RESUME_PROMPT
            return cls(conversation, controller, conversation._goal_revision(), prompt)

    def _publish(
        self,
        status: GoalStatusName,
        *,
        verdict: GoalVerdict | None = None,
        evaluation_id: str | None = None,
        delivery: Delivery | None = None,
    ) -> None:
        anchor = (
            self.status.parent_id
            if self.status and status == "interrupted"
            else self.conversation.state._resolve_active_leaf()
        )
        self.status = ConversationStateUpdateEvent(
            key="goal",
            parent_id=anchor,
            value=GoalStatus(
                active=status == "running",
                status=status,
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
        self.conversation._on_event(self.status)
        self.closed = status != "running"
        if not self.closed:
            self.generation = self.conversation._goal_generation()
            self.start = len(self.conversation.state.events)

    def _owns_status(self) -> bool:
        if self.status is None:
            return True
        latest = last_goal_event(self.conversation)
        return latest is not None and latest.id == self.status.id

    def begin(self, current: Callable[[], bool]) -> None:
        with self.conversation.state:
            if self.conversation._goal_revision() != self.revision or not current():
                self._publish("interrupted", delivery="superseded")
                return
            if self.controller.iteration >= self.controller.max_iterations:
                self._publish("capped")
                return
            delivery = self.conversation._send_goal_message(
                self.prompt, is_current=current, resume=True
            )
            self._publish(
                "running" if delivery == "delivered" else "interrupted",
                delivery=delivery,
            )

    def run(self) -> None:
        assert self.generation is not None
        with self.conversation._goal_run(self.generation):
            self.conversation.run()

    async def arun(self) -> None:
        assert self.generation is not None
        with self.conversation._goal_run(self.generation):
            await self.conversation.arun()

    def snapshot(self) -> GoalContext | None:
        with self.conversation.state:
            if (
                self.generation != self.conversation._goal_generation()
                or not self._owns_status()
                or not made_progress(self.conversation, self.start)
            ):
                return None
            result = self.controller.snapshot(self.conversation)
            return result if isinstance(result, GoalContext) else None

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
                self._publish(
                    self.outcome.status,
                    verdict=self.outcome.verdict,
                    evaluation_id=ctx.evaluation_id,
                )
            elif isinstance(step, GoalContinue):
                delivery = self.conversation._send_goal_message(
                    step.followup, is_current=current
                )
                self._publish(
                    "running" if delivery == "delivered" else "interrupted",
                    verdict=step.verdict,
                    evaluation_id=ctx.evaluation_id,
                    delivery=delivery,
                )
            else:
                self._publish(
                    "interrupted",
                    evaluation_id=ctx.evaluation_id,
                    delivery="superseded",
                )

    def interrupt(self) -> None:
        with self.conversation.state:
            if not self.closed and self._owns_status():
                self._publish("interrupted")
