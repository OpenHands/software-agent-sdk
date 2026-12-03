"""Explicit confirmation records for ``ExplicitConfirm`` conversations.

A record binds a confirmation request to one conversation, to the branch it
was raised on (``head_event_id`` must stay on the active branch) and to the
exact ordered ``ActionEvent`` ids that were waiting. Tool-call ids are kept
for correlation only. The policy outcome (``requires_confirmation``), the
decision (``decision``) and the dispatch (``dispatch_started``) are separate
fields; tool results stay in the event log.
"""

import hashlib
import json
from collections.abc import Sequence
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from openhands.sdk.conversation.types import ConversationID
from openhands.sdk.errors import Conflict
from openhands.sdk.event.confirmation import ConfirmationDecision
from openhands.sdk.event.llm_convertible.action import ActionEvent
from openhands.sdk.event.types import EventID


MAX_CONFIRMATION_RECORDS = 32

ConfirmationConflictReason = Literal[
    "stale", "conflict", "not_pending", "decision_required"
]


class ConfirmationRecord(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    request_id: str = Field(description="Fresh id minted for this request.")
    conversation_id: ConversationID
    head_event_id: EventID = Field(
        description="HEAD when the request was minted; must stay on the "
        "active branch for a decision or dispatch to be valid."
    )
    action_ids: list[EventID] = Field(
        description="Exact ordered ActionEvent ids this record covers."
    )
    tool_call_ids: list[str] = Field(
        description="Tool-call ids of those actions, for correlation only."
    )
    requires_confirmation: bool = Field(
        description="Policy outcome: whether a decision is needed to dispatch."
    )
    decision: ConfirmationDecision | None = None
    decision_id: str | None = Field(
        default=None, description="Opaque, stable SDK decision id."
    )
    decided_at: str | None = Field(
        default=None, description="UTC ISO-8601 time the decision was committed."
    )
    client_decision_id: str | None = Field(
        default=None,
        description="Opaque caller id committed with the first accepted "
        "decision, if the caller supplied one; never changed by a retry. None "
        "for a decision made without one.",
    )
    superseded_reason: str | None = Field(
        default=None,
        description="Set when a newer message superseded the batch for good: "
        "its calls are answered with this reason. None when a branch change "
        "only invalidated the request.",
    )
    retired: bool = Field(
        default=False,
        description="HEAD was moved deliberately; the record can no longer "
        "authorize dispatch, but its decision stays as recorded.",
    )
    dispatch_started: bool = Field(
        default=False,
        description="Persisted before the first tool of the batch runs.",
    )
    dispatch_head_event_id: EventID | None = Field(
        default=None, description="HEAD when the dispatch started."
    )
    actions_digest: str | None = Field(
        default=None,
        description="confirmation_actions_digest of the exact actions when the "
        "request was raised, for a trusted caller to sign with its decision.",
    )

    @property
    def pending(self) -> bool:
        return self.requires_confirmation and self.decision is None and not self.retired

    @property
    def authorizes_dispatch(self) -> bool:
        return (
            not self.dispatch_started
            and not self.retired
            and (self.decision == "approved" or not self.requires_confirmation)
        )


def confirmation_actions_digest(action_events: Sequence[ActionEvent]) -> str:
    """SHA-256 of the exact ordered actions a decision applies to.

    Covers each action's event id, tool-call id, tool name and arguments, so
    a decision bound to it cannot be moved to other or edited calls.
    """
    payload = [
        {
            "id": ae.id,
            "tool_call_id": ae.tool_call_id,
            "tool_name": ae.tool_name,
            "action": ae.action.model_dump(mode="json") if ae.action else None,
        }
        for ae in action_events
    ]
    canonical = json.dumps(
        payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


class ConfirmationConflict(Conflict):
    """A confirmation decision does not match the conversation's state."""

    def __init__(self, reason: ConfirmationConflictReason, detail: str) -> None:
        super().__init__(detail, extra={"reason": reason})
        self.reason: ConfirmationConflictReason = reason
