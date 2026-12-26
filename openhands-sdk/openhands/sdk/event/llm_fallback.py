"""Observability event for automatic LLM fallback attempts."""

from typing import Literal

from pydantic import Field
from rich.text import Text

from openhands.sdk.event.base import Event
from openhands.sdk.event.types import SourceType, UnmaskedID


FallbackOutcome = Literal["succeeded", "failed", "exhausted"]


class LLMFallbackEvent(Event):
    """Record an automatic model fallback attempt or final exhaustion.

    Emitted by the SDK LLM layer when a retryable transient provider failure
    triggers a configured fallback profile chain. Only model/provider
    identifiers and exception class names are recorded: provider response
    bodies, messages, and credentials are never included.
    """

    source: SourceType = Field(
        default="environment",
        description="Source is 'environment' for SDK fallback recovery events",
    )
    usage_id: UnmaskedID = Field(
        default="default",
        description="Usage ID of the primary LLM that triggered fallback",
    )
    primary_model: str = Field(description="Primary model name")
    primary_provider: str | None = Field(
        default=None, description="Resolved provider of the primary model"
    )
    fallback_model: str | None = Field(
        default=None, description="Fallback model name, when a fallback was tried"
    )
    fallback_provider: str | None = Field(
        default=None, description="Resolved provider of the fallback model"
    )
    fallback_profile: str | None = Field(
        default=None, description="Profile name backing the fallback model"
    )
    attempt: int = Field(
        default=0,
        ge=0,
        description="1-based fallback attempt, or attempts made when exhausted",
    )
    total_fallbacks: int = Field(
        default=0, ge=0, description="Number of configured fallback profiles"
    )
    outcome: FallbackOutcome = Field(
        description="Outcome of this fallback attempt or chain exhaustion"
    )
    primary_error_type: str | None = Field(
        default=None, description="Primary provider exception class name"
    )
    error_type: str | None = Field(
        default=None,
        description="Fallback exception class name, or primary error on exhaustion",
    )
    pinned_for_session: bool = Field(
        default=False,
        description=(
            "True when this successful fallback is pinned as the active model "
            "for the rest of the conversation session."
        ),
    )

    @property
    def visualize(self) -> Text:
        content = Text()
        content.append("LLM Fallback\n", style="bold")
        content.append(f"Outcome: {self.outcome}\n")
        content.append(f"Primary: {self.primary_model}")
        if self.primary_provider:
            content.append(f" ({self.primary_provider})")
        if self.fallback_model:
            content.append(f"\nFallback {self.attempt}/{self.total_fallbacks}: ")
            content.append(self.fallback_model)
            if self.fallback_provider:
                content.append(f" ({self.fallback_provider})")
        if self.fallback_profile:
            content.append(f"\nProfile: {self.fallback_profile}")
        if self.pinned_for_session:
            content.append("\nPinned for this session")
        if self.error_type:
            content.append(f"\nError: {self.error_type}")
        return content

    def __str__(self) -> str:
        target = self.fallback_model or "no fallback model"
        return (
            f"LLMFallbackEvent(outcome={self.outcome}, "
            f"primary={self.primary_model}, fallback={target}, "
            f"attempt={self.attempt}/{self.total_fallbacks})"
        )
