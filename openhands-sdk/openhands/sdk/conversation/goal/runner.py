"""The synchronous ``/goal`` driver.

``run_goal`` is a thin synchronous driver over :class:`GoalController`: it owns
the I/O (sending messages, running the agent) while the controller owns the
judging and continue-vs-stop decision. An async agent-server task can reuse the
same controller with its own I/O loop.

Unlike a critic (which the run loop consults *inside* one ``run()``), this drives
the conversation from the outside, so it composes with whatever critic the agent
already has -- that critic governs each inner ``run()``; this loop governs the
overall objective.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from pydantic import BaseModel, Field

from openhands.sdk.conversation.goal.controller import (
    GoalAsked,
    GoalController,
    GoalDone,
    GoalOutcome,
)
from openhands.sdk.conversation.impl.remote_conversation import RemoteState
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.conversation.types import GOAL_LOOP_SENDER
from openhands.sdk.event.ask_user import find_pending_ask
from openhands.sdk.trajectory.capture import bind_capture


if TYPE_CHECKING:
    from openhands.sdk.conversation.base import BaseConversation
    from openhands.sdk.llm import LLM


class GoalWaitingForConfirmation(BaseModel):
    """The conversation is waiting for a user's decision on pending tool calls."""

    iterations: int = Field(ge=0, description="Audit rounds completed by this call.")


def _waiting_for_confirmation(conversation: BaseConversation) -> bool:
    state = conversation.state
    if isinstance(state, RemoteState):
        # A confirmation response can finish before its WebSocket update arrives.
        info = state.refresh_from_server()
        status = ConversationExecutionStatus(info["execution_status"])
    else:
        status = state.execution_status
    return status == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION


def run_goal(
    conversation: BaseConversation,
    objective: str,
    judge_llm: LLM,
    *,
    max_iterations: int = 10,
) -> GoalOutcome | GoalAsked | GoalWaitingForConfirmation:
    """Drive ``conversation`` toward ``objective``, judging completion each round.

    Sends the objective, runs the agent to a finish, and lets a
    :class:`GoalController` decide whether to re-prompt with the judge's feedback
    or stop. Returns a :class:`GoalOutcome` whose ``status`` is ``"complete"`` or
    ``"capped"``, or :class:`GoalAsked` when the agent asked the user a
    question (``ask_user``). Returns :class:`GoalWaitingForConfirmation` when
    tool calls need approval. Resolve the question or confirmation before
    calling ``run_goal`` again.

    Args:
        conversation: The conversation to drive (any agent/critic config).
        objective: The goal to pursue and audit against.
        judge_llm: The second LLM that grades completion.
        max_iterations: Hard cap on audit rounds before giving up.
    """
    controller = GoalController(objective, judge_llm, max_iterations=max_iterations)
    if _waiting_for_confirmation(conversation):
        state = conversation.state
        if isinstance(state, RemoteState):
            state.events.reconcile()
        return GoalWaitingForConfirmation(iterations=0)
    pending = find_pending_ask(conversation.state.events)
    if pending is not None:
        return GoalAsked(ask_id=pending.ask_id, question=pending.question)
    conversation.send_message(controller.start(), sender=GOAL_LOOP_SENDER)
    while True:
        conversation.run()
        if _waiting_for_confirmation(conversation):
            return GoalWaitingForConfirmation(iterations=controller.iteration)
        with bind_capture(conversation):
            step = controller.on_run_finished(conversation.state.events)
        if isinstance(step, GoalDone):
            return step.outcome
        if isinstance(step, GoalAsked):
            return step
        conversation.send_message(step.followup, sender=GOAL_LOOP_SENDER)
