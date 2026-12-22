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

from contextlib import nullcontext
from typing import TYPE_CHECKING

from openhands.sdk.conversation.goal._confirmation import (
    _require_confirmation_off,
    _require_no_pending_actions,
)
from openhands.sdk.conversation.goal.controller import (
    GoalAsked,
    GoalController,
    GoalDone,
    GoalOutcome,
)
from openhands.sdk.conversation.state import ConversationState
from openhands.sdk.conversation.types import GOAL_LOOP_SENDER
from openhands.sdk.event.ask_user import find_pending_ask
from openhands.sdk.trajectory.capture import bind_capture


if TYPE_CHECKING:
    from openhands.sdk.conversation.base import BaseConversation
    from openhands.sdk.llm import LLM


def run_goal(
    conversation: BaseConversation,
    objective: str,
    judge_llm: LLM,
    *,
    max_iterations: int = 10,
) -> GoalOutcome | GoalAsked:
    """Drive ``conversation`` toward ``objective``, judging completion each round.

    Sends the objective, runs the agent to a finish, and lets a
    :class:`GoalController` decide whether to re-prompt with the judge's feedback
    or stop. Returns a :class:`GoalOutcome` whose ``status`` is ``"complete"`` or
    ``"capped"``, or :class:`GoalAsked` when the agent asked the user a
    question (``ask_user``): answer it, then call ``run_goal`` again.

    Args:
        conversation: The conversation to drive (any agent/critic config).
        objective: The goal to pursue and audit against.
        judge_llm: The second LLM that grades completion.
        max_iterations: Hard cap on audit rounds before giving up.
    """
    controller = GoalController(objective, judge_llm, max_iterations=max_iterations)
    state = conversation.state
    with state if isinstance(state, ConversationState) else nullcontext():
        _require_confirmation_off(state)
        if isinstance(state, ConversationState):
            _require_no_pending_actions(state.active_branch())
    pending = find_pending_ask(conversation.state.events)
    if pending is not None:
        return GoalAsked(ask_id=pending.ask_id, question=pending.question)
    conversation.send_message(controller.start(), sender=GOAL_LOOP_SENDER)
    while True:
        _require_confirmation_off(conversation.state)
        conversation.run()
        _require_confirmation_off(conversation.state)
        with bind_capture(conversation):
            step = controller.on_run_finished(conversation.state.events)
        if isinstance(step, GoalDone):
            return step.outcome
        if isinstance(step, GoalAsked):
            return step
        with state if isinstance(state, ConversationState) else nullcontext():
            _require_confirmation_off(state)
            if isinstance(state, ConversationState):
                _require_no_pending_actions(state.active_branch())
            conversation.send_message(step.followup, sender=GOAL_LOOP_SENDER)
