from typing import Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    PrivateAttr,
    SerializationInfo,
    SerializerFunctionWrapHandler,
    model_serializer,
    model_validator,
)
from rich.text import Text

from openhands.sdk.event.base import N_CHAR_PREVIEW, LLMConvertibleEvent
from openhands.sdk.event.error_classification import ErrorClassification, FailureKind
from openhands.sdk.event.types import EventID, SourceType, ToolCallID
from openhands.sdk.llm import Message, TextContent, content_to_str
from openhands.sdk.tool.schema import Observation


# Source of action rejection - used to distinguish user rejections from hook blocks
RejectionSource = Literal["user", "hook"]


class ObservationBaseEvent(LLMConvertibleEvent):
    """Base class for anything as a response to a tool call.

    Examples include tool execution, error, user reject.
    """

    source: SourceType = "environment"
    tool_name: str = Field(
        ..., description="The tool name that this observation is responding to"
    )
    tool_call_id: ToolCallID = Field(
        ..., description="The tool call id that this observation is responding to"
    )


class ObservationEvent(ObservationBaseEvent):
    observation: Observation = Field(
        ..., description="The observation (tool call) sent to LLM"
    )
    action_id: EventID = Field(
        ..., description="The action id that this observation is responding to"
    )
    extended_content: list[TextContent] = Field(
        default_factory=list,
        description=(
            "Content added by agent context (e.g. path-scoped rules triggered "
            "by the touched file), appended after the tool result in to_llm_message."
        ),
    )

    @property
    def visualize(self) -> Text:
        """Return Rich Text representation of this observation event."""
        to_viz = self.observation.visualize
        content = Text()
        if to_viz.plain.strip():
            content.append("Tool: ", style="bold")
            content.append(self.tool_name)
            content.append("\nResult:\n", style="bold")
            content.append(to_viz)
        # Surface agent-context injections (e.g. path-scoped rules) for parity
        # with MessageEvent, so triggered rules are visible when debugging.
        if self.extended_content:
            content.append(
                "\n\nPrompt Extension based on Agent Context:\n", style="bold"
            )
            content.append(" ".join(content_to_str(self.extended_content)))
        return content

    def to_llm_message(self) -> Message:
        return Message(
            role="tool",
            content=list(self.observation.to_llm_content) + list(self.extended_content),
            name=self.tool_name,
            tool_call_id=self.tool_call_id,
        )

    def __str__(self) -> str:
        """Plain text string representation for ObservationEvent."""
        base_str = f"{self.__class__.__name__} ({self.source})"
        content_str = "".join(content_to_str(self.observation.to_llm_content))
        obs_preview = (
            content_str[:N_CHAR_PREVIEW] + "..."
            if len(content_str) > N_CHAR_PREVIEW
            else content_str
        )
        return f"{base_str}\n  Tool: {self.tool_name}\n  Result: {obs_preview}"


class UserRejectObservation(ObservationBaseEvent):
    """Observation when an action is rejected by user or hook.

    This event is emitted when:
    - User rejects an action during confirmation mode (rejection_source="user")
    - A PreToolUse hook blocks an action (rejection_source="hook")
    """

    rejection_reason: str = Field(
        default="User rejected the action",
        description="Reason for rejecting the action",
    )
    rejection_source: RejectionSource = Field(
        default="user",
        description=(
            "Source of the rejection: 'user' for confirmation mode rejections, "
            "'hook' for PreToolUse hook blocks"
        ),
    )
    action_id: EventID = Field(
        ..., description="The action id that this observation is responding to"
    )

    @property
    def visualize(self) -> Text:
        """Return Rich Text representation of this user rejection event."""
        content = Text()
        content.append("Tool: ", style="bold")
        content.append(self.tool_name)
        content.append("\n\nRejection Reason:\n", style="bold")
        content.append(self.rejection_reason)
        return content

    def to_llm_message(self) -> Message:
        return Message(
            role="tool",
            content=[TextContent(text=f"Action rejected: {self.rejection_reason}")],
            name=self.tool_name,
            tool_call_id=self.tool_call_id,
        )

    def __str__(self) -> str:
        """Plain text string representation for UserRejectObservation."""
        base_str = f"{self.__class__.__name__} ({self.source})"
        reason_preview = (
            self.rejection_reason[:N_CHAR_PREVIEW] + "..."
            if len(self.rejection_reason) > N_CHAR_PREVIEW
            else self.rejection_reason
        )
        return f"{base_str}\n  Tool: {self.tool_name}\n  Reason: {reason_preview}"


class ToolValidationError(BaseModel):
    """A validation failure's location and code, without argument values."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    type: str
    loc: tuple[str | int, ...]


class AgentErrorEvent(ObservationBaseEvent):
    """Error triggered by the agent.

    Note: This event should not contain model "thought" or "reasoning_content". It
    represents an error produced by the agent/scaffold, not model output.
    """

    source: SourceType = "agent"
    error: str = Field(..., description="The error message from the scaffold")
    action_id: EventID | None = Field(
        default=None,
        strict=True,
        exclude_if=lambda value: value is None,
        description="The action id that this error is responding to, when known",
    )
    origin: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="OpenHands module and function where this failure originated.",
    )
    grouping_key: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="Stable diagnostic key derived from origin and exception type.",
    )
    classification: ErrorClassification | None = Field(
        default=None,
        description="Safe structured error semantics for API consumers.",
    )
    recovery_reason: Literal["server_restart"] | None = Field(
        default=None,
        description="Why this outcome was synthesized during recovery, when known.",
    )

    validation_errors: list[ToolValidationError] | None = Field(
        default=None,
        description="Validation locations and codes for detecting repeated failures.",
    )
    cancelled: bool = Field(
        default=False,
        strict=True,
        exclude_if=lambda value: not value,
        description="Whether the SDK synthesized this result for a tool interruption.",
    )

    @model_validator(mode="after")
    def classify(self) -> "AgentErrorEvent":
        """Default to UNKNOWN when the producer did not supply a classification.

        ``AgentErrorEvent`` describes *where* an error was surfaced (the agent
        scaffold), not *why* it happened. Producers that know the error is an
        expected, agent-correctable validation failure pass ``AGENT_ACTION``
        explicitly; unexpected exceptions and crash-recovery paths leave the
        default so telemetry treats them as diagnostics.
        """
        if self.classification is None:
            object.__setattr__(
                self,
                "classification",
                ErrorClassification(kind=FailureKind.UNKNOWN, retryable=False),
            )
        return self

    _legacy_tool_outcome_shape: bool = PrivateAttr(default=False)

    def _with_legacy_tool_outcome_shape(self) -> Self:
        if self._legacy_tool_outcome_shape or not self.model_dump(
            include={"action_id", "cancelled"}
        ):
            return self
        event = self.model_copy()
        event._legacy_tool_outcome_shape = True
        return event

    @model_serializer(mode="wrap")
    def _serialize_by_kind(
        self, handler: SerializerFunctionWrapHandler, info: SerializationInfo
    ):
        payload = super()._serialize_by_kind(handler, info)
        include_outcome = (
            isinstance(info.context, dict)
            and info.context.get("include_native_tool_outcome_fields") is True
        )
        if self._legacy_tool_outcome_shape and not include_outcome:
            payload.pop("action_id", None)
            payload.pop("cancelled", None)
        return payload

    @property
    def visualize(self) -> Text:
        """Return Rich Text representation of this agent error event."""
        content = Text()
        content.append("Error Details:\n", style="bold")
        content.append(self.error)
        return content

    def to_llm_message(self) -> Message:
        # Provide plain string error content; serializers handle Chat vs Responses.
        # For Responses API, output is a string; JSON is not required.
        return Message(
            role="tool",
            content=[TextContent(text=self.error)],
            name=self.tool_name,
            tool_call_id=self.tool_call_id,
        )

    def __str__(self) -> str:
        """Plain text string representation for AgentErrorEvent."""
        base_str = f"{self.__class__.__name__} ({self.source})"
        error_preview = (
            self.error[:N_CHAR_PREVIEW] + "..."
            if len(self.error) > N_CHAR_PREVIEW
            else self.error
        )
        return f"{base_str}\n  Error: {error_preview}"
