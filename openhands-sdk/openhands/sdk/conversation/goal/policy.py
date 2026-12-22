from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import BaseModel

from openhands.sdk.event import Event, LLMConvertibleEvent


type Delivery = Literal["delivered", "blocked", "superseded"]
type Boundary = Literal["finished", "stuck", "iteration_limit", "checkpoint"]
type Status = Literal["complete", "stopped", "capped", "interrupted", "error"]


@dataclass(frozen=True)
class Complete:
    value: Any = None


@dataclass(frozen=True)
class Continue:
    feedback: str
    value: Any = None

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


type GoalDecision = Complete | Continue | Stop


@dataclass(frozen=True)
class GoalContext:
    objective: str
    round: int
    remaining_followups: int
    evaluation_id: str
    boundary: Boundary = "finished"
    events: tuple[Event, ...] = ()
    attempt: Any = None
    _revision: object = field(default=None, repr=False)
    empty_turn: bool = False


@dataclass(frozen=True)
class GoalRecord:
    evaluation_id: str
    round: int
    decision: GoalDecision | None
    delivery: Delivery | None = None
    boundary: Boundary = "finished"


class GoalAsked(BaseModel):
    """Report a pending question without answering it or charging a check."""

    ask_id: str
    question: str


@dataclass(frozen=True)
class GoalResult:
    status: Status
    reason: str
    records: tuple[GoalRecord, ...]
    value: Any = None
    error: Exception | None = field(default=None, repr=False)
    ask: GoalAsked | None = None

    @property
    def iterations(self) -> int:
        return len(self.records)

    @property
    def followups(self) -> int:
        return sum(record.delivery == "delivered" for record in self.records)


@dataclass(frozen=True)
class Goal:
    objective: str
    max_followups: int
    goal_id: str

    def __post_init__(self) -> None:
        if not self.objective.strip():
            raise ValueError("Goal objective must not be empty.")
        if type(self.max_followups) is not int or self.max_followups < 0:
            raise ValueError("max_followups must be an integer >= 0.")
        if not self.goal_id.strip():
            raise ValueError("Goal ID must not be empty.")

    def context(
        self,
        completed: int,
        *,
        events: tuple[Event, ...] = (),
        boundary: Boundary = "finished",
        attempt: Any = None,
        revision: object = None,
    ) -> GoalContext:
        if completed > self.max_followups:
            raise ValueError("No remaining goal attempts.")
        leaf = next(
            (e.id for e in reversed(events) if isinstance(e, LLMConvertibleEvent)), ""
        )
        key = f"{self.goal_id}/{completed + 1}/{leaf}"
        return GoalContext(
            objective=self.objective,
            round=completed + 1,
            remaining_followups=self.max_followups - completed,
            evaluation_id=uuid5(NAMESPACE_URL, key).hex,
            boundary=boundary,
            events=events,
            attempt=attempt,
            _revision=revision,
        )


def resolve(
    ctx: GoalContext, decision: GoalDecision, *, can_continue: bool
) -> Status | None:
    if isinstance(decision, Complete):
        return "complete"
    if isinstance(decision, Stop):
        return "stopped"
    if not isinstance(decision, Continue):
        raise TypeError("Goal evaluator must return Complete, Continue, or Stop.")
    if not ctx.remaining_followups or not can_continue:
        return "capped"
    return None
