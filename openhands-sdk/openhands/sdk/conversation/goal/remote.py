from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from openhands.sdk.conversation.goal.policy import (
    Boundary,
    Delivery,
    Goal,
    GoalAsked,
    GoalContext,
)
from openhands.sdk.conversation.impl.remote_conversation import (
    CONVERSATIONS_PATH,
    RemoteConversation,
    _send_request,
)


class AdmitGoal(BaseModel):
    operation: Literal["admit"] = "admit"
    claim_id: str | None = None


class SendGoal(BaseModel):
    operation: Literal["send"] = "send"
    revision: str
    feedback: str
    resume: bool = False


class RunGoal(BaseModel):
    operation: Literal["run"] = "run"
    revision: str | None


class InspectGoal(BaseModel):
    operation: Literal["inspect"] = "inspect"
    generation: str
    start: int = Field(ge=0)
    inspect_iteration_limit: bool = False


GoalRequest = AdmitGoal | InspectGoal | RunGoal | SendGoal


class RemoteBoundary(BaseModel):
    revision: str
    generation: str
    start: int
    reason: GoalAsked | str | None = None
    delivery: Delivery | None = None
    resume_from: Literal["paused", "iteration_limit"] | None = None
    boundary: Boundary | None = None
    event_ids: tuple[str, ...] = ()


def remote_boundary(
    conversation: RemoteConversation,
    request: AdmitGoal | SendGoal | InspectGoal,
) -> RemoteBoundary:
    response = _send_request(
        conversation._client,
        "POST",
        f"{CONVERSATIONS_PATH}/{conversation.id}/goal/boundary",
        json=request.model_dump(),
        acceptable_status_codes={404, 405},
    )
    if response.is_success:
        try:
            return RemoteBoundary.model_validate_json(response.content)
        except ValidationError:
            pass
    return RemoteBoundary(
        revision="", generation="", start=0, reason="unsupported_remote_goal"
    )


class RemoteGoal:
    def __init__(self, conversation: RemoteConversation, claim_id: str | None):
        self.conversation = conversation
        self.view = remote_boundary(conversation, AdmitGoal(claim_id=claim_id))

    def send(self, feedback: str, *, resume: bool) -> tuple[Delivery, bool]:
        if self.view.reason:
            return "superseded", False
        self.view = remote_boundary(
            self.conversation,
            SendGoal(revision=self.view.revision, feedback=feedback, resume=resume),
        )
        sent = self.view.delivery or "superseded"
        return sent, sent == "delivered" and self.view.reason is None

    def snapshot(
        self, goal: Goal, completed: int, attempt: Any, inspect_iteration_limit: bool
    ) -> GoalContext | GoalAsked | str:
        self.view = remote_boundary(
            self.conversation,
            InspectGoal(
                generation=self.view.generation,
                start=self.view.start,
                inspect_iteration_limit=inspect_iteration_limit,
            ),
        )
        if self.view.reason:
            return self.view.reason
        events = self.conversation.state.events
        by_id = {e.id: e for e in events[:]}
        required = set(self.view.event_ids)
        if not required.issubset(by_id):
            events.reconcile()
            by_id = {e.id: e for e in events[:]}
        if self.view.boundary is None or not required or not required.issubset(by_id):
            return "incomplete_evidence"
        return goal.context(
            completed,
            events=tuple(by_id[event_id] for event_id in self.view.event_ids),
            boundary=self.view.boundary,
            attempt=attempt,
            revision=self.view.revision,
        )
