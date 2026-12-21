from enum import StrEnum

from pydantic import Field
from rich.text import Text

from openhands.sdk.event.base import Event
from openhands.sdk.event.types import EventID, SourceType


class ConfirmationDecision(StrEnum):
    """A caller's answer to the tool calls waiting for confirmation."""

    APPROVED = "approved"
    REJECTED = "rejected"


class ConfirmationDecisionEvent(Event):
    """A caller's explicit decision on the tool calls waiting for confirmation.

    Recorded once per accepted decision, in the conversation's history, so a
    client can show which tool calls an approval or rejection covered. It says
    what the caller allowed, not what ran: each call's ``ObservationEvent``,
    ``AgentErrorEvent`` or ``UserRejectObservation`` shows that, and an
    approved call may never run, for example when the run is stopped first.
    It is informational: execution and rejection work as they do without it,
    and a rejection's reason reaches the agent through
    ``UserRejectObservation``. The LLM never sees this event.
    """

    source: SourceType = "user"
    decision: ConfirmationDecision
    action_ids: list[EventID] = Field(
        description="The ActionEvent ids the decision covered, in order."
    )

    @property
    def visualize(self) -> Text:
        return Text(f"{self.decision.capitalize()} {len(self.action_ids)} action(s)")
