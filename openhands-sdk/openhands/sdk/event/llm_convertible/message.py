import copy
from collections.abc import Sequence
from typing import ClassVar, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field
from rich.text import Text

from openhands.sdk.critic.result import CriticResult
from openhands.sdk.event.base import N_CHAR_PREVIEW, EventID, LLMConvertibleEvent
from openhands.sdk.event.llm_convertible.reasoning_utils import (
    append_visible_responses_reasoning,
    has_visible_responses_reasoning,
)
from openhands.sdk.event.types import SourceType
from openhands.sdk.llm import (
    ImageContent,
    Message,
    RedactedThinkingBlock,
    TextContent,
    ThinkingBlock,
    content_to_str,
)


MessageOriginKind = Literal["message", "update", "user_turn", "user_message", "paused"]
"""What a message another conversation sent is.

- ``message``: that conversation's agent wrote to this one.
- ``update``: that conversation, a project member, ended a turn or stopped, and
  its coordinator is told.
- ``user_turn``: a member's reply on a turn the user started there, copied to
  the coordinator.
- ``user_message``: what the user wrote in a member, copied to the coordinator.
- ``paused``: the user paused a member that was working for the coordinator.

The last three are saved for the coordinator's awareness and start no turn.
"""


class MessageOrigin(BaseModel):
    """Where a message from another conversation comes from, as data.

    The server writes it; the agent reads ``header`` above the message, and
    clients read the other fields instead of parsing that text.
    """

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True)

    kind: MessageOriginKind
    conversation_id: UUID = Field(description="The conversation it comes from.")
    title: str | None = Field(
        default=None, description="That conversation's title when it was sent."
    )
    header: str = Field(
        description=(
            "The line the agent reads above the message: who sent it and what "
            "to do with it. Prepended by to_llm_message, not part of llm_message."
        )
    )


class MessageEvent(LLMConvertibleEvent):
    """Message from either agent or user.

    This is originally the "MessageAction", but it suppose not to be tool call."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True)

    source: SourceType
    llm_message: Message = Field(
        ..., description="The exact LLM message for this message event"
    )
    llm_response_id: EventID | None = Field(
        default=None,
        description=(
            "Completion or Response ID of the LLM response that generated this event"
            "If the source != 'agent', this field is None"
        ),
    )

    # context extensions stuff / skill can go here
    activated_skills: list[str] = Field(
        default_factory=list, description="List of activated skill name"
    )
    extended_content: list[TextContent] = Field(
        default_factory=list, description="List of content added by agent context"
    )
    sender: str | None = Field(
        default=None,
        description=(
            "Optional identifier of the sender. "
            "Can be used to track message origin in multi-agent scenarios."
        ),
    )

    origin: MessageOrigin | None = Field(
        default=None,
        description=(
            "Set by the server on a message another conversation sent: what "
            "kind of message it is and which conversation it comes from."
        ),
    )

    critic_result: CriticResult | None = Field(
        default=None,
        description="Optional critic evaluation of this message and preceding history.",
    )

    @property
    def reasoning_content(self) -> str:
        return self.llm_message.reasoning_content or ""

    @property
    def thinking_blocks(self) -> Sequence[ThinkingBlock | RedactedThinkingBlock]:
        """Return the Anthropic thinking blocks from the LLM message."""
        return self.llm_message.thinking_blocks

    @property
    def visualize(self) -> Text:
        """Return Rich Text representation of this message event."""
        content = Text()

        # Message text content
        text_parts = content_to_str(self.llm_message.content)
        if text_parts:
            full_content = "".join(text_parts)
            content.append(full_content)
        else:
            content.append("[no text content]")

        # Responses API reasoning (plaintext only; never render encrypted_content)
        if has_visible_responses_reasoning(self.llm_message.responses_reasoning_item):
            content.append("\n\n")
        append_visible_responses_reasoning(
            content, self.llm_message.responses_reasoning_item
        )

        # Add skill information if present
        if self.activated_skills:
            content.append(
                f"\n\nActivated Skills: {', '.join(self.activated_skills)}",
            )

        # Add extended content if available
        if self.extended_content:
            assert not any(
                isinstance(c, ImageContent) for c in self.extended_content
            ), "Extended content should not contain images"
            text_parts = content_to_str(self.extended_content)
            content.append(
                "\n\nPrompt Extension based on Agent Context:\n", style="bold"
            )
            content.append(" ".join(text_parts))

        # Display critic result if available
        if self.critic_result is not None:
            content.append(self.critic_result.visualize)

        return content

    def to_llm_message(self) -> Message:
        msg = copy.deepcopy(self.llm_message)
        header = [TextContent(text=self.origin.header)] if self.origin else []
        msg.content = header + list(msg.content) + list(self.extended_content)
        return msg

    def __str__(self) -> str:
        """Plain text string representation for MessageEvent."""
        base_str = f"{self.__class__.__name__} ({self.source})"
        # Extract text content from the message
        text_parts = []
        message = self.to_llm_message()
        for content in message.content:
            if isinstance(content, TextContent):
                text_parts.append(content.text)
            elif isinstance(content, ImageContent):
                text_parts.append(f"[Image: {len(content.image_urls)} URLs]")

        if text_parts:
            content_preview = " ".join(text_parts)
            if len(content_preview) > N_CHAR_PREVIEW:
                content_preview = content_preview[: N_CHAR_PREVIEW - 3] + "..."
            skill_info = (
                f" [Skills: {', '.join(self.activated_skills)}]"
                if self.activated_skills
                else ""
            )
            thinking_info = (
                f" [Thinking blocks: {len(self.thinking_blocks)}]"
                if self.thinking_blocks
                else ""
            )
            return (
                f"{base_str}\n  {message.role}: "
                f"{content_preview}{skill_info}{thinking_info}"
            )
        else:
            return f"{base_str}\n  {message.role}: [no text content]"
