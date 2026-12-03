import uuid
from typing import Annotated, Literal

from pydantic import Field
from rich.text import Text

from openhands.sdk.event.base import Event
from openhands.sdk.event.types import EventID, SourceType, ToolCallID, UnmaskedID
from openhands.sdk.utils.masking import SkipSecretMasking


ConfirmationDecision = Literal["approved", "rejected", "superseded"]

_DECISION_EVENT_NAMESPACE = uuid.UUID("5d0f0c55-4a43-4f1c-9c56-7f8e3e2b6a10")


def confirmation_decision_event_id(decision_id: str) -> EventID:
    """The stable event id of the audit event for ``decision_id``.

    Deterministic so that publication can be retried after a crash without
    producing a second audit event for the same committed decision.
    """
    return str(uuid.uuid5(_DECISION_EVENT_NAMESPACE, decision_id))


class ConfirmationDecisionEvent(Event):
    """Audit record of a committed explicit-confirmation decision.

    Carries identifiers only, never action arguments or the decision reason.
    Published after the decision is committed to the conversation state, and
    republished on reopen if the process stopped in between. A
    ``superseded`` decision was made by the system, not by a human.

    ``timestamp`` is when this event was published, in the same server-local
    form as every other event, so time-window queries treat it alike;
    ``decided_at`` is the decision's own commit time, which does not change
    when the event is republished after a restart.

    This event is not sent to the LLM.
    """

    source: SourceType = "user"
    request_id: UnmaskedID = Field(
        description="Confirmation request the decision answers."
    )
    decision_id: UnmaskedID = Field(description="Opaque, stable SDK decision id.")
    decision: ConfirmationDecision
    action_ids: list[EventID] = Field(
        description="Ordered ActionEvent ids the decision applies to."
    )
    tool_call_ids: list[ToolCallID] = Field(
        description="Tool-call ids of those actions, for correlation only."
    )
    decided_at: Annotated[str | None, SkipSecretMasking()] = Field(
        default=None,
        description="UTC ISO-8601 time the decision was committed, as stored on "
        "the confirmation record.",
    )
    client_decision_id: UnmaskedID | None = Field(
        default=None,
        description="Opaque caller id stored on the confirmation record, if any.",
    )

    @property
    def visualize(self) -> Text:
        text = (
            f"{self.decision} request={self.request_id} actions={len(self.action_ids)}"
        )
        if self.decided_at is not None:
            text += f" decided_at={self.decided_at}"
        return Text(text)
