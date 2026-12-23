from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal


if TYPE_CHECKING:
    from openhands.sdk.conversation.goal.controller import GoalAsked
    from openhands.sdk.conversation.impl.local_conversation import LocalConversation
    from openhands.sdk.event import Event


@dataclass(frozen=True)
class Complete:
    value: Any = None


@dataclass(frozen=True)
class Continue:
    feedback: str

    def __post_init__(self) -> None:
        if not isinstance(self.feedback, str) or not self.feedback.strip():
            raise ValueError("Goal feedback must be a non-empty string.")


@dataclass(frozen=True)
class Stop:
    reason: str
    value: Any = None

    def __post_init__(self) -> None:
        if not isinstance(self.reason, str) or not self.reason.strip():
            raise ValueError("Goal stop reason must be a non-empty string.")


type _Decision = Complete | Continue | Stop
type _StopReason = Literal["finished", "stuck", "iteration_limit"]


@dataclass(frozen=True)
class GoalContext:
    """Inspect one settled attempt, excluding its prompt and earlier history."""

    conversation: LocalConversation
    stop_reason: _StopReason
    round: int
    remaining_followups: int
    attempt_events: tuple[Event, ...] = ()


@dataclass(frozen=True)
class GoalResult:
    status: Literal["complete", "stopped", "capped", "interrupted"]
    iterations: int = 0
    reason: str | None = None
    value: Any = None
    ask: GoalAsked | None = None


def _resolve(
    decision: _Decision, round: int, remaining_followups: int
) -> GoalResult | None:
    if isinstance(decision, Complete):
        return GoalResult("complete", round, value=decision.value)
    if isinstance(decision, Stop):
        return GoalResult("stopped", round, decision.reason, decision.value)
    if not isinstance(decision, Continue):
        raise TypeError("Goal evaluator must return Complete, Continue, or Stop.")
    if remaining_followups <= 0:
        return GoalResult("capped", round, "followup_limit")
    return None
