import uuid
from abc import ABC, abstractmethod
from collections.abc import Collection
from typing import TYPE_CHECKING, Annotated, ClassVar

from pydantic import ConfigDict, Field, field_validator
from rich.text import Text

from openhands.sdk.event.types import ROOT_PARENT_ID, EventID, SourceType
from openhands.sdk.llm import ImageContent, Message, TextContent
from openhands.sdk.utils.datetime import utc_now
from openhands.sdk.utils.masking import SkipSecretMasking
from openhands.sdk.utils.models import DiscriminatedUnionMixin


if TYPE_CHECKING:
    from openhands.sdk.event.llm_convertible import ActionEvent

N_CHAR_PREVIEW = 500


class Event(DiscriminatedUnionMixin, ABC):
    """Base class for all events."""

    model_config: ClassVar[ConfigDict] = ConfigDict(extra="forbid", frozen=True)
    id: EventID = Field(
        default_factory=lambda: str(uuid.uuid4()),
        description="Unique event id (ULID/UUID)",
    )
    timestamp: Annotated[str, SkipSecretMasking()] = Field(
        default_factory=lambda: utc_now().isoformat(),
        description="Event timestamp",
    )  # consistent with V1
    source: SourceType = Field(..., description="The source of this event")
    parent_id: EventID | None = Field(
        default=None,
        description=(
            "Parent event id in the conversation tree. None for the root, or for "
            "legacy events predating the tree (see EventLog's effective-parent "
            "rule). Events sharing a parent_id are sibling branches."
        ),
    )

    @field_validator("id")
    @classmethod
    def _reject_reserved_id(cls, v: EventID) -> EventID:
        # ROOT_PARENT_ID is a reserved parent_id sentinel; an event whose id
        # equalled it would make its children look parentless in the tree.
        if v == ROOT_PARENT_ID:
            raise ValueError(f"Event id may not equal reserved sentinel {v!r}")
        return v

    @property
    def visualize(self) -> Text:
        """Return Rich Text representation of this event.

        This is a fallback implementation for unknown event types.
        Subclasses should override this method to provide specific visualization.
        """
        content = Text()
        content.append(f"Unknown event type: {self.__class__.__name__}")
        content.append(f"\n{self.model_dump()}")
        return content

    def __str__(self) -> str:
        """Plain text string representation for display."""
        return f"{self.__class__.__name__} ({self.source})"

    def __repr__(self) -> str:
        """Developer-friendly representation."""
        return (
            f"{self.__class__.__name__}(id='{self.id[:8]}...', "
            f"source='{self.source}', timestamp='{self.timestamp}')"
        )


class LLMConvertibleEvent(Event, ABC):
    """Base class for events that can be converted to LLM messages."""

    @abstractmethod
    def to_llm_message(self) -> Message:
        raise NotImplementedError()

    def __str__(self) -> str:
        """Plain text string representation showing LLM message content."""
        base_str = super().__str__()
        try:
            llm_message = self.to_llm_message()
            # Extract text content from the message
            text_parts = []
            for content in llm_message.content:
                if isinstance(content, TextContent):
                    text_parts.append(content.text)
                elif isinstance(content, ImageContent):
                    text_parts.append(f"[Image: {len(content.image_urls)} URLs]")

            if text_parts:
                content_preview = " ".join(text_parts)
                # Truncate long content for display
                if len(content_preview) > N_CHAR_PREVIEW:
                    content_preview = content_preview[: N_CHAR_PREVIEW - 3] + "..."
                return f"{base_str}\n  {llm_message.role}: {content_preview}"
            else:
                return f"{base_str}\n  {llm_message.role}: [no text content]"
        except Exception:
            # Fallback to base representation if LLM message conversion fails
            return base_str

    @staticmethod
    def events_to_messages(
        events: list["LLMConvertibleEvent"],
        *,
        prefix_modified_event_ids: Collection[EventID] | None = None,
    ) -> list[Message]:
        """Convert event stream to LLM message stream, handling multi-action batches.

        This is a read-only projection over the event log: events are
        immutable once created and appended, so merges build new content
        lists rather than mutating the events' own messages.

        When ``prefix_modified_event_ids`` is provided, detached assistant
        messages whose source event (or leading action in a multi-action
        batch) appears in that set and carries ``thinking_blocks`` are tagged
        with ``_prefix_modified_thinking = True`` so each target ``LLM`` can
        handle prefix-bound thinking blocks according to its own
        ``thinking_mode`` rules.
        """
        from openhands.sdk.event.llm_convertible import ActionEvent, AgentErrorEvent

        events = _defer_batch_input(events)
        messages = []
        i = 0

        while i < len(events):
            event = events[i]

            if isinstance(event, ActionEvent):
                # Collect all ActionEvents from same LLM response
                # This happens when function calling happens
                batch_events: list[ActionEvent] = [event]
                batch_errors: list[AgentErrorEvent] = []
                response_id = event.llm_batch_id

                # Look ahead for related events. A call that failed validation is
                # persisted as ActionEvent(action=None) immediately followed by its
                # AgentErrorEvent, between sibling actions of the same response.
                j = i + 1
                while j < len(events):
                    event = events[j]
                    previous = batch_events[-1]
                    if isinstance(event, ActionEvent):
                        if event.llm_batch_id != response_id:
                            break
                        batch_events.append(event)
                    elif (
                        isinstance(event, AgentErrorEvent)
                        and events[j - 1] is previous
                        and previous.action is None
                        and (
                            event.action_id == previous.id
                            if event.action_id is not None
                            else event.tool_call_id == previous.tool_call_id
                        )
                    ):
                        batch_errors.append(event)
                    else:
                        break
                    j += 1

                # Create combined message for the response
                msg = _combine_action_events(batch_events)
                if (
                    prefix_modified_event_ids
                    and batch_events[0].id in prefix_modified_event_ids
                    and msg.thinking_blocks
                ):
                    msg._prefix_modified_thinking = True
                if messages and _can_merge_user_messages(messages[-1], msg):
                    messages[-1].content = list(messages[-1].content) + list(
                        msg.content
                    )
                else:
                    messages.append(msg)
                messages.extend(error.to_llm_message() for error in batch_errors)
                i = j
            else:
                # Regular event - direct conversion
                msg = event.to_llm_message()
                if (
                    prefix_modified_event_ids
                    and event.id in prefix_modified_event_ids
                    and msg.role == "assistant"
                    and msg.thinking_blocks
                ):
                    msg._prefix_modified_thinking = True
                if messages and _can_merge_user_messages(messages[-1], msg):
                    messages[-1].content = list(messages[-1].content) + list(
                        msg.content
                    )
                else:
                    messages.append(msg)
                i += 1

        return messages


def _defer_batch_input(
    events: list["LLMConvertibleEvent"],
) -> list["LLMConvertibleEvent"]:
    """Move user input logged inside a tool batch to after the batch's results.

    A callback can send a message between the actions of one response or
    between their results. Providers require the assistant turn to be followed
    directly by all its tool results. The log keeps its order; this is only the
    message projection. An incomplete batch is left as logged.
    """
    from openhands.sdk.event.llm_convertible import (
        ActionEvent,
        MessageEvent,
        ObservationBaseEvent,
    )

    ordered = events
    pending: set[str] = set()
    batch: str | None = None
    first_user: int | None = None
    for index, event in enumerate(events):
        if isinstance(event, ActionEvent):
            if event.llm_response_id != batch:
                batch = event.llm_response_id
                pending.clear()
                first_user = None
            pending.add(event.tool_call_id)
        elif pending and isinstance(event, MessageEvent) and event.source == "user":
            if first_user is None:
                first_user = index
        elif isinstance(event, ObservationBaseEvent) and event.tool_call_id in pending:
            pending.remove(event.tool_call_id)
            if not pending and first_user is not None:
                if ordered is events:
                    ordered = list(events)
                span = events[first_user : index + 1]
                ordered[first_user : index + 1] = [
                    e for e in span if not isinstance(e, MessageEvent)
                ] + [e for e in span if isinstance(e, MessageEvent)]
                first_user = None
        else:
            batch = None
            pending.clear()
            first_user = None
    return ordered


def _is_plain_user_message(message: Message) -> bool:
    """A plain user turn with no tool-call metadata — safe to coalesce."""
    return (
        message.role == "user"
        and message.tool_calls is None
        and message.tool_call_id is None
        and message.name is None
    )


def _can_merge_user_messages(previous: Message, current: Message) -> bool:
    """Return whether two user messages can be safely sent as one LLM turn."""
    return _is_plain_user_message(previous) and _is_plain_user_message(current)


def _combine_action_events(events: list["ActionEvent"]) -> Message:
    """Combine multiple ActionEvents into single LLM message.

    We receive multiple ActionEvents per LLM message WHEN LLM returns
    multiple tool calls with parallel function calling.
    """
    if len(events) == 1:
        return events[0].to_llm_message()
    # Multi-action case - reconstruct original LLM response
    for e in events[1:]:
        assert len(e.thought) == 0, (
            "Expected empty thought for multi-action events after the first one"
        )

    return Message(
        role="assistant",
        content=events[0].thought,  # Shared thought content only in the first event
        tool_calls=[event.tool_call for event in events],
        reasoning_content=events[0].reasoning_content,  # Shared reasoning content
        chat_replay=events[0].chat_replay,
        thinking_blocks=events[0].thinking_blocks,  # Shared thinking blocks
        # Shared responses reasoning item
        responses_reasoning_item=events[0].responses_reasoning_item,
    )
