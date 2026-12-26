"""The transport-agnostic brain of the ``/goal`` loop.

``GoalController`` decides -- after each agent run finishes -- whether to
continue (with a followup message) or stop (with a ``GoalOutcome``). It performs
NO I/O: a *driver* (the sync ``run_goal``, or an async agent-server task) owns
sending messages and running the agent; the controller only judges and decides.
That split lets the sync and async drivers share identical decision logic.
"""

from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, Field

from openhands.sdk.conversation.goal.judge import GoalVerdict, judge_goal
from openhands.sdk.conversation.goal.policy import Complete, Continue, _resolve
from openhands.sdk.conversation.goal.prompts import FOLLOWUP_PROMPT
from openhands.sdk.event import (
    Event,
    HookExecutionEvent,
    LLMConvertibleEvent,
    MessageEvent,
)
from openhands.sdk.event.user_input import find_pending_user_input
from openhands.sdk.llm import LLM
from openhands.sdk.logger import get_logger


logger = get_logger(__name__)


class GoalPromptBlocked(RuntimeError):
    """UserPromptSubmit vetoed a Goal message, so there is no attempt to audit."""


def _check_goal_prompt(events: Sequence[Event]) -> None:
    # A blocked message ends a run as FINISHED without an agent response.
    # The local log appends hook results before the message, but the remote
    # cache sorts by timestamp and can put them after it. Match only the
    # unanswered prompt's id. The remote API need not preserve its sender.
    prompt_id: str | None = None
    vetoes: set[str] = set()
    for event in reversed(events):
        if (
            isinstance(event, HookExecutionEvent)
            and event.hook_event_type == "UserPromptSubmit"
            and event.blocked
            and event.message_id is not None
        ):
            vetoes.add(event.message_id)
        elif isinstance(event, LLMConvertibleEvent):
            if prompt_id is not None:
                break
            if not isinstance(event, MessageEvent) or event.source != "user":
                return
            prompt_id = event.id
    if prompt_id is not None and prompt_id in vetoes:
        raise GoalPromptBlocked("UserPromptSubmit blocked the goal message")


class GoalOutcome(BaseModel):
    """Result of a ``/goal`` loop.

    ``status`` distinguishes genuine completion from hitting the iteration cap,
    so a driver never has to guess whether a silent finish meant success.
    """

    status: Literal["complete", "capped"]
    iterations: int = Field(ge=1, description="Number of audit rounds performed.")
    verdict: GoalVerdict


GoalStatusName = Literal["running", "complete", "capped", "interrupted"]
"""Lifecycle state of a ``/goal`` loop."""


class GoalStatus(BaseModel):
    """Live status of a ``/goal`` loop, for a UI progress chip.

    The agent server publishes this as the ``value`` of a
    ``ConversationStateUpdateEvent`` with ``key="goal"`` at each lifecycle point
    (start, each round, and the terminal/interrupted state).
    """

    active: bool = Field(description="Whether the goal loop is still running.")
    status: GoalStatusName
    iteration: int = Field(ge=0, description="Audit rounds completed so far.")
    max_iterations: int = Field(ge=1)
    objective: str
    verdict: GoalVerdict | None = Field(
        default=None, description="Last judge verdict; set once the loop ends."
    )


class GoalContinue(BaseModel):
    """Decision to keep going: send ``followup`` before the next run."""

    followup: str
    verdict: GoalVerdict = Field(
        description="The judge's verdict for the round that just finished."
    )


class GoalDone(BaseModel):
    """Decision to stop: the loop finished with ``outcome``."""

    outcome: GoalOutcome


class GoalAsked(BaseModel):
    """Decision to stop for now: the agent asked the user a question.

    The run ended on an ``ask_user`` call that only the user can answer, so a
    driver sends nothing more (a followup would land over the question) and
    stops; the user answers, then the goal can be resumed. No round is
    counted and the judge is not called.
    """

    ask_id: str = Field(description="The pending `ask_user` call.")
    question: str


GoalStep = GoalContinue | GoalDone | GoalAsked
"""One decision returned by :meth:`GoalController.on_run_finished`."""


def _judge_decision(verdict: GoalVerdict, iteration: int) -> Complete | Continue:
    if verdict.complete:
        return Complete(verdict)
    missing = verdict.missing or "Some requirements are not yet verified."
    return Continue(FOLLOWUP_PROMPT.format(iteration=iteration, missing=missing))


class GoalController:
    """Judges goal completion and decides continue-vs-stop, without doing I/O.

    A driver calls :meth:`start` once to get the first message to send, then
    calls :meth:`on_run_finished` after every agent run to get the next
    decision. The controller owns the iteration count and the ``max_iterations``
    cap, so drivers stay trivial.
    """

    def __init__(
        self, objective: str, judge_llm: LLM, *, max_iterations: int = 10
    ) -> None:
        if not objective.strip():
            raise ValueError("Goal objective must not be empty.")
        if max_iterations < 1:
            raise ValueError("max_iterations must be >= 1.")
        self.objective = objective
        self.judge_llm = judge_llm
        self.max_iterations = max_iterations
        self.iteration = 0

    def start(self) -> str:
        """Return the first message a driver should send (the objective)."""
        return self.objective

    def on_run_finished(self, events: Sequence[Event]) -> GoalStep:
        """Judge the objective after a run and decide whether to continue.

        Audits ``events`` with the judge LLM, counts the round once the judge
        has returned a verdict, and returns a :class:`GoalContinue` (with a
        followup) or a terminal :class:`GoalDone` (with a :class:`GoalOutcome`).
        A judge call that raises leaves the count unchanged: a failed or
        abandoned audit is not a completed round. A run that ended on a
        question for the user returns :class:`GoalAsked` without judging.
        A vetoed Goal prompt raises :class:`GoalPromptBlocked` before the
        judge runs or the audit counter advances.
        """
        pending = find_pending_user_input(events)
        if pending is not None:
            return GoalAsked(ask_id=pending.request_id, question=pending.message)
        _check_goal_prompt(events)
        verdict = self._audit(events)
        decision = _judge_decision(verdict, self.iteration)
        result = _resolve(
            decision, self.iteration, self.max_iterations - self.iteration
        )
        if result is not None:
            assert result.status in ("complete", "capped")
            return GoalDone(
                outcome=GoalOutcome(
                    status=result.status, iterations=self.iteration, verdict=verdict
                )
            )
        assert isinstance(decision, Continue)
        return GoalContinue(followup=decision.feedback, verdict=verdict)

    def _audit(self, events: Sequence[Event]) -> GoalVerdict:
        verdict = judge_goal(self.judge_llm, self.objective, events)
        self.iteration += 1
        logger.info(
            "Goal audit %d/%d: score=%.2f complete=%s",
            self.iteration,
            self.max_iterations,
            verdict.score,
            verdict.complete,
        )
        return verdict
