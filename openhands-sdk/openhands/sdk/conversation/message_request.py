from typing import Literal
from uuid import UUID

from pydantic import BaseModel, Field

from openhands.sdk.conversation.queued_message import MessageDelivery
from openhands.sdk.llm.message import ImageContent, Message, TextContent


class SendMessageRequest(BaseModel):
    """Payload to send a message to the agent."""

    role: Literal["user", "system", "assistant", "tool"] = "user"
    content: list[TextContent | ImageContent] = Field(default_factory=list)
    run: bool = Field(
        default=False,
        description="Whether the agent loop should automatically run if not running",
    )
    delivery: MessageDelivery = Field(
        default="steer",
        description=(
            "When a message sent while the agent is working reaches it. "
            "`steer` (default): after the current step, inside the running "
            "turn. ACP agents (Claude Code, Codex, Gemini CLI) cannot take a "
            "message mid-turn, so for them `steer` cancels the running prompt "
            "and starts a new one with the message: it acts as `interrupt`. "
            "`queue`: after the whole turn ends; the message waits in the "
            "conversation's `queued_messages` and starts the next turn, one "
            "message per turn, and stays there if the turn ends without "
            "finishing (paused, error, waiting for approval or an answer). "
            "With no turn in progress, no message held and no question "
            "open, it is sent at once, like `steer`. "
            "`interrupt`: now; the running step is cancelled first, as "
            "POST /interrupt does."
        ),
    )
    sender_conversation_id: UUID | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description=(
            "The conversation sending this message, when an agent rather than "
            "the user sends it. The saved message records it as its `sender` "
            "(`conversation:<id hex>`) and opens with a line telling the "
            "receiving agent which conversation sent it, that the user did "
            "not, and that it approves nothing on the user's behalf. On a new "
            "conversation's `initial_message` it marks the first message the "
            "same way. A sender in a project may only message conversations of "
            "the same project. Leave it out for the user's own messages."
        ),
    )

    def create_message(self) -> Message:
        return Message(role=self.role, content=self.content)
