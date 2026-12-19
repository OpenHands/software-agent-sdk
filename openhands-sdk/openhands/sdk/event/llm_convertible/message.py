import copy
from collections.abc import Sequence
from typing import Any, ClassVar, Literal

from pydantic import ConfigDict, Field, model_validator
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


SenderKind = Literal[
    "agent_message",
    "update",
    "reply_to_user",
    "user_message",
    "user_reaction",
    "paused",
]
"""What a user-role message that another conversation sent is.

- ``agent_message``: that conversation's agent wrote to this one.
- ``update``: a project member ended a turn or stopped; its coordinator is told.
- ``reply_to_user``: a member's reply to the user, on a turn the user started
  in that member, copied to the coordinator.
- ``user_message``: what the user wrote in a member, copied to the coordinator.
- ``user_reaction``: a reaction the user left in a member, copied to the
  coordinator.
- ``paused``: the user paused a member that was working for the coordinator.

The last four are for the coordinator's awareness and start no turn.
"""

_LEGACY_SENDER_HEADERS: tuple[tuple[str, SenderKind], ...] = (
    ("[Sent by ", "agent_message"),
    ("[Update from ", "update"),
    ("[Reply in ", "reply_to_user"),
    ("[Message from the user in ", "user_message"),
    ("[Reaction from the user in ", "user_reaction"),
    ("[Paused by the user: ", "paused"),
)
"""How the server's header opened each kind before ``sender_kind`` existed.
Read only to migrate events saved then; nothing else parses headers."""


def _legacy_sender_kind(data: dict[str, Any]) -> SenderKind | None:
    sender = data.get("sender")
    if not isinstance(sender, str) or not sender.startswith("conversation:"):
        return None
    message = data.get("llm_message")
    content = message.content if isinstance(message, Message) else None
    if isinstance(message, dict):
        content = message.get("content")
    first = content[0] if isinstance(content, list) and content else None
    text = first.text if isinstance(first, TextContent) else None
    if isinstance(first, dict) and first.get("type") == "text":
        text = first.get("text")
    if not isinstance(text, str):
        return None
    return next(
        (kind for prefix, kind in _LEGACY_SENDER_HEADERS if text.startswith(prefix)),
        None,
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

    sender_kind: SenderKind | None = Field(
        default=None,
        description=(
            "Set by the server, with a ``conversation:<id>`` sender, on a "
            "message another conversation sent: what kind of message it is. "
            "The message's first text block is then the server's header for "
            "the agent, which clients may show differently."
        ),
    )

    critic_result: CriticResult | None = Field(
        default=None,
        description="Optional critic evaluation of this message and preceding history.",
    )

    @model_validator(mode="before")
    @classmethod
    def _migrate_sender_kind(cls, data: Any) -> Any:
        """Events saved before ``sender_kind`` get it from their header."""
        if isinstance(data, dict) and data.get("sender_kind") is None:
            kind = _legacy_sender_kind(data)
            if kind is not None:
                data = {**data, "sender_kind": kind}
        return data

    @property
    def llm_attempt_id(self) -> EventID | None:
        return self.llm_message.attempt_id if self.source == "agent" else None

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
        msg.content = list(msg.content) + list(self.extended_content)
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
