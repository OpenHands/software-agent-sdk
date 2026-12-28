"""Agent-initiated in-place pruning of a single tool observation."""

from __future__ import annotations

from collections.abc import Sequence

from pydantic import Field, field_validator
from rich.text import Text

from openhands.sdk.event.base import Event, LLMConvertibleEvent
from openhands.sdk.event.llm_convertible import (
    ActionEvent,
    AgentErrorEvent,
    ObservationBaseEvent,
    ObservationEvent,
)
from openhands.sdk.event.types import EventID, SourceType, ToolCallID
from openhands.sdk.tool.schema import Observation


def _last_batch(
    events: Sequence[LLMConvertibleEvent],
    end: int,
) -> tuple[int, list[ActionEvent]]:
    """Walk back over the outcomes and actions of one response only."""
    i = end - 1
    while i >= 0 and isinstance(events[i], ObservationBaseEvent):
        i -= 1
    actions: list[ActionEvent] = []
    while i >= 0:
        event = events[i]
        if isinstance(event, AgentErrorEvent) and i > 0:
            # An invalid call and its error can sit between parallel actions.
            prior = events[i - 1]
            if not (
                isinstance(prior, ActionEvent)
                and prior.action is None
                and (
                    event.action_id == prior.id
                    if event.action_id is not None
                    else event.tool_call_id == prior.tool_call_id
                )
            ):
                break
            event = prior
            width = 2
        else:
            width = 1
        if not isinstance(event, ActionEvent) or (
            actions and event.llm_batch_id != actions[-1].llm_batch_id
        ):
            break
        actions.append(event)
        i -= width
    actions.reverse()
    return i + 1, actions


def previous_result(
    events: Sequence[LLMConvertibleEvent],
) -> tuple[int, ObservationEvent, list[ActionEvent]] | None:
    """Resolve the last outcome before the current batch without crossing input."""
    start, current = _last_batch(events, len(events))
    if not current or start == 0:
        return None
    target = events[start - 1]
    if not isinstance(target, ObservationEvent):
        return None
    _, previous = _last_batch(events, start)
    if not any(
        action.id == target.action_id
        and action.tool_call_id == target.tool_call_id
        and action.tool_name == target.tool_name
        and action.action is not None
        for action in previous
    ):
        return None
    return start - 1, target, current


class PrunedObservation(Observation):
    """Replacement observation content produced when an agent prunes a result."""


class ObservationPrunedEvent(Event):
    """Records an agent-initiated replacement of one observation in the View.

    The original ``ObservationEvent`` remains intact in the append-only event
    log. When ``View`` applies this event, only the matching observation's
    LLM-visible payload is swapped on a shallow copy; its event ID,
    ``action_id``, ``tool_call_id``, ``extended_content``, and position are
    preserved so tool-call matching, batch atomicity, and tool-loop atomicity
    continue to hold without dropping any surrounding events.
    """

    source: SourceType = "agent"
    target_event_id: EventID = Field(
        ...,
        description="ID of the ObservationEvent whose content is replaced in View.",
    )
    target_tool_name: str = Field(
        ...,
        description="Tool name of the pruned observation (for display and audit).",
    )
    target_tool_call_id: ToolCallID = Field(
        ...,
        description="Tool call ID of the pruned observation (for display and audit).",
    )
    summary: str = Field(
        ...,
        min_length=1,
        max_length=320,
        description="One-line summary replacing the observation's content in View.",
    )

    @field_validator("source")
    @classmethod
    def _validate_source(cls, source: SourceType) -> SourceType:
        if source != "agent":
            raise ValueError("ObservationPrunedEvent must originate from the agent.")
        return source

    @field_validator("summary")
    @classmethod
    def _validate_summary(cls, summary: str) -> str:
        note = summary.strip()
        if not note or len(note.splitlines()) > 1:
            raise ValueError("Summary must be a non-empty single line.")
        return note

    @property
    def visualize(self) -> Text:
        text = Text()
        text.append("Observation Pruned by Agent\n", style="bold")
        target_desc = self.target_tool_name or self.target_event_id
        if self.target_tool_call_id:
            target_desc = f"{target_desc} ({self.target_tool_call_id})"
        text.append(f"Target: {target_desc} [{self.target_event_id}]\n")
        text.append(f"Summary: {self.summary}\n")
        return text

    def apply_to(self, events: list[LLMConvertibleEvent]) -> None:
        """Replace one slot in the View, leaving the stored event untouched."""
        match = previous_result(events)
        if match is None:
            return
        index, target, _ = match
        if (
            target.id != self.target_event_id
            or target.tool_call_id != self.target_tool_call_id
            or target.tool_name != self.target_tool_name
            or isinstance(target.observation, PrunedObservation)
        ):
            return
        replacement = PrunedObservation.from_text(f"[pruned] {self.summary}")
        events[index] = target.model_copy(update={"observation": replacement})
