"""Messages the user sent while the agent was working, held for the next turn."""

from datetime import UTC, datetime
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, Field

from openhands.sdk.llm.message import Message


MessageDelivery = Literal["steer", "queue", "interrupt"]
"""When a message sent while the agent works reaches it.

- ``steer``: after the current step, inside the running turn. The default.
  ACP agents cannot take a message mid-turn, so for them the server cancels
  the running prompt and starts a new one with the message: it interrupts.
- ``queue``: after the whole turn ends. The message waits in
  ``ConversationState.queued_messages`` and starts the next turn.
- ``interrupt``: now. The running step is cancelled first, as Stop does.
"""


class QueuedMessage(BaseModel):
    """A user message held until the agent finishes its current turn."""

    id: str = Field(
        default_factory=lambda: uuid4().hex,
        description="Id of the queued message, for removing or sending it now.",
    )
    message: Message = Field(description="The message to send.")
    sender: str | None = Field(
        default=None,
        description="Who sent it, as on the MessageEvent it becomes.",
    )
    queued_at: datetime = Field(
        default_factory=lambda: datetime.now(UTC),
        description="When the message was queued.",
    )
