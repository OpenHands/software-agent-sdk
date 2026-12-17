"""What a conversation needs from the user, from what the catalog holds.

A conversation's attention comes from its execution status, refined by the
tags :class:`~openhands.agent_server.conversation_outcome.ConversationOutcomeSubscriber`
writes when its turns end: a finished turn that asked the user something is
``asking``, and a resolved conversation is ``resolved`` unless it is blocked on
the user. Only the catalog is read: no conversation state, no event.
"""

from enum import Enum
from typing import Literal

from openhands.agent_server.conversation_turns import TurnOutcome
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.conversation.types import (
    ASK_TAG_KEY,
    RESOLVE_NOTE_TAG_KEY,
    RESOLVED_TAG_KEY,
    TURN_TAG_KEY,
)


class ConversationAttention(str, Enum):
    """What a conversation needs from the user, most pressing first."""

    NEEDS_YOU = "needs_you"
    ASKING = "asking"
    WORKING = "working"
    IDLE = "idle"
    RESOLVED = "resolved"


class InboxGroup(str, Enum):
    """The inbox's groups. A conversation that asks the user something is in
    ``needs_you`` with the ones that are blocked on the user."""

    NEEDS_YOU = "needs_you"
    WORKING = "working"
    IDLE = "idle"
    RESOLVED = "resolved"


ResolvedBy = Literal["user", "auto"]

_ATTENTION_BY_STATUS = {
    ConversationExecutionStatus.WAITING_FOR_CONFIRMATION: ConversationAttention.NEEDS_YOU,  # noqa: E501
    ConversationExecutionStatus.PAUSED: ConversationAttention.NEEDS_YOU,
    ConversationExecutionStatus.ERROR: ConversationAttention.NEEDS_YOU,
    ConversationExecutionStatus.STUCK: ConversationAttention.NEEDS_YOU,
    ConversationExecutionStatus.RUNNING: ConversationAttention.WORKING,
    ConversationExecutionStatus.FINISHED: ConversationAttention.IDLE,
    ConversationExecutionStatus.IDLE: ConversationAttention.IDLE,
}

ATTENTION_ORDER = {
    attention: index for index, attention in enumerate(ConversationAttention)
}


def resolved_by(tags: dict[str, str]) -> ResolvedBy | None:
    value = tags.get(RESOLVED_TAG_KEY)
    return value if value in ("user", "auto") else None


def turn_outcome(tags: dict[str, str]) -> TurnOutcome | None:
    value = tags.get(TURN_TAG_KEY)
    return value if value in ("asking", "finished") else None


def resolve_note(tags: dict[str, str]) -> str | None:
    """Why the server resolved the conversation, while ``resolved=auto``."""
    if resolved_by(tags) != "auto":
        return None
    return tags.get(RESOLVE_NOTE_TAG_KEY) or None


def open_question(tags: dict[str, str]) -> str | None:
    """The question the conversation stopped on, while ``turn=asking``."""
    if turn_outcome(tags) != "asking":
        return None
    return tags.get(ASK_TAG_KEY) or None


def attention_of(
    execution_status: ConversationExecutionStatus, tags: dict[str, str]
) -> ConversationAttention:
    attention = _ATTENTION_BY_STATUS.get(execution_status, ConversationAttention.IDLE)
    # A running conversation is working even if a resolve has not been cleared
    # yet: the tag is removed just after the new user message.
    if attention in (ConversationAttention.NEEDS_YOU, ConversationAttention.WORKING):
        return attention
    if resolved_by(tags) is not None:
        return ConversationAttention.RESOLVED
    # A finished turn that asked something; an idle (reloaded) one stays idle.
    if (
        execution_status == ConversationExecutionStatus.FINISHED
        and turn_outcome(tags) == "asking"
    ):
        return ConversationAttention.ASKING
    return attention


def inbox_group(attention: ConversationAttention) -> InboxGroup:
    if attention == ConversationAttention.ASKING:
        return InboxGroup.NEEDS_YOU
    return InboxGroup(attention.value)
