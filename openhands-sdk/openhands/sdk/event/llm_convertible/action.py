from collections.abc import Sequence
from typing import Protocol, cast

from pydantic import Field
from rich.text import Text

from openhands.sdk.critic.result import CriticResult
from openhands.sdk.event.base import N_CHAR_PREVIEW, EventID, LLMConvertibleEvent
from openhands.sdk.event.llm_convertible.reasoning_utils import (
    append_visible_responses_reasoning,
)
from openhands.sdk.event.types import SourceType, ToolCallID
from openhands.sdk.llm import (
    Message,
    MessageToolCall,
    ReasoningItemModel,
    RedactedThinkingBlock,
    TextContent,
    ThinkingBlock,
)
from openhands.sdk.llm.chat_replay import ChatReplay
from openhands.sdk.security import risk
from openhands.sdk.tool.builtins.finish import FinishAction
from openhands.sdk.tool.schema import Action


class _MessageAction(Protocol):
    @property
    def message(self) -> str: ...


def _action_declares_message(action: Action) -> bool:
    # Field values live on the instance, but a ``message`` property or class
    # attribute lives on the class. Instance ``__dict__`` misses those.
    if "message" in type(action).model_fields:
        return True
    return any("message" in cls.__dict__ for cls in type(action).__mro__)


class ActionEvent(LLMConvertibleEvent):
    source: SourceType = "agent"
    thought: Sequence[TextContent] = Field(
        ..., description="The thought process of the agent before taking this action"
    )
    chat_replay: ChatReplay | None = Field(default=None, repr=False)
    reasoning_content: str | None = Field(
        default=None,
        description="Intermediate reasoning/thinking content from reasoning models",
    )
    thinking_blocks: list[ThinkingBlock | RedactedThinkingBlock] = Field(
        default_factory=list,
        description="Anthropic thinking blocks from the LLM response",
    )
    responses_reasoning_item: ReasoningItemModel | None = Field(
        default=None, description="OpenAI Responses reasoning item from model output"
    )
    action: Action | None = Field(
        default=None,
        description="Single tool call returned by LLM (None when non-executable)",
    )
    tool_name: str = Field(..., description="The name of the tool being called")
    tool_call_id: ToolCallID = Field(
        ..., description="The unique id returned by LLM API for this tool call"
    )
    tool_call: MessageToolCall = Field(
        ...,
        description=(
            "The tool call received from the LLM response. We keep a copy of it "
            "so it is easier to construct it into LLM message"
            "This could be different from `action`: e.g., `tool_call` may contain "
            "`security_risk` field predicted by LLM when LLM risk analyzer is enabled"
            ", while `action` does not."
        ),
    )
    llm_response_id: EventID = Field(
        description="Response ID returned by the LLM adapter. Providers may reuse IDs."
    )

    security_risk: risk.SecurityRisk = Field(
        default=risk.SecurityRisk.UNKNOWN,
        description="The LLM's assessment of the safety risk of this action.",
    )

    critic_result: CriticResult | None = Field(
        default=None,
        description="Optional critic evaluation of this action and preceding history.",
    )

    summary: str | None = Field(
        default=None,
        description=(
            "A concise summary (approximately 10 words) of what this action does, "
            "provided by the LLM for explainability and debugging. "
            "Examples of good summaries: "
            "'editing configuration file for deployment settings' | "
            "'searching codebase for authentication function definitions' | "
            "'installing required dependencies from package manifest' | "
            "'running tests to verify bug fix' | "
            "'viewing directory structure to locate source files'"
        ),
    )

    @property
    def llm_attempt_id(self) -> EventID | None:
        return self.tool_call.attempt_id

    @property
    def llm_batch_id(self) -> str:
        """Group parallel calls, falling back to the provider ID for old events."""
        return self.llm_attempt_id or self.llm_response_id

    @property
    def message(self) -> str | None:
        """User-facing message or summary from the action, if any."""
        action = self.action
        if action is None:
            return None
        if isinstance(action, FinishAction):
            return action.message
        if not _action_declares_message(action):
            return None
        message = cast(_MessageAction, action).message
        if isinstance(message, str) and message.strip():
            return message
        return None

    @property
    def visualize(self) -> Text:
        """Return Rich Text representation of this action event."""
        content = Text()

        if self.security_risk != risk.SecurityRisk.UNKNOWN:
            content.append(self.security_risk.visualize)

        # Display summary if available
        if self.summary:
            content.append("Summary: ", style="bold cyan")
            content.append(self.summary)
            content.append("\n\n")

        # Display reasoning content first if available
        if self.reasoning_content:
            content.append("Reasoning:\n", style="bold")
            content.append(self.reasoning_content)
            content.append("\n\n")

        # Display complete thought content
        thought_text = " ".join([t.text for t in self.thought])
        if thought_text:
            content.append("Thought:\n", style="bold")
            content.append(thought_text)
            content.append("\n\n")

        # Responses API reasoning (plaintext only; never render encrypted_content)
        append_visible_responses_reasoning(content, self.responses_reasoning_item)

        # Display action information using action's visualize method
        if self.action:
            content.append(self.action.visualize)
        else:
            # When action is None (non-executable), show the function call
            content.append("Function call:\n", style="bold")
            content.append(f"- {self.tool_call.name} ({self.tool_call.id})\n")

        # Display critic result if available
        if self.critic_result is not None:
            content.append(self.critic_result.visualize)

        return content

    def to_llm_message(self) -> Message:
        """Individual message - may be incomplete for multi-action batches"""
        return Message(
            role="assistant",
            content=self.thought,
            tool_calls=[self.tool_call],
            reasoning_content=self.reasoning_content,
            chat_replay=self.chat_replay,
            thinking_blocks=self.thinking_blocks,
            responses_reasoning_item=self.responses_reasoning_item,
        )

    def __str__(self) -> str:
        """Plain text string representation for ActionEvent."""
        base_str = f"{self.__class__.__name__} ({self.source})"
        thought_text = " ".join([t.text for t in self.thought])
        thought_preview = (
            thought_text[:N_CHAR_PREVIEW] + "..."
            if len(thought_text) > N_CHAR_PREVIEW
            else thought_text
        )
        if self.action:
            action_name = self.action.__class__.__name__
            return f"{base_str}\n  Thought: {thought_preview}\n  Action: {action_name}"
        else:
            # When action is None (non-executable), show the tool call
            call = f"{self.tool_call.name}:{self.tool_call.id}"
            return (
                f"{base_str}\n  Thought: {thought_preview}\n  Action: (not executed)"
                f"\n  Call: {call}"
            )

    def to_condensation_text(self) -> str:
        """Plain text representation for condensation, including tool arguments."""
        base_str = f"{self.__class__.__name__} ({self.source})"
        thought_text = " ".join([t.text for t in self.thought])
        tool_name = self.tool_call.name or self.tool_name
        arguments = self.tool_call.arguments
        if self.action:
            action_name = self.action.__class__.__name__
            return (
                f"{base_str}\n  Thought: {thought_text}"
                f"\n  Action: {action_name}"
                f"\n  Tool: {tool_name}"
                f"\n  Arguments: {arguments}"
            )
        call = f"{tool_name}:{self.tool_call.id}"
        return (
            f"{base_str}\n  Thought: {thought_text}"
            f"\n  Action: (not executed)"
            f"\n  Call: {call}"
            f"\n  Arguments: {arguments}"
        )
