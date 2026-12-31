"""Tools that read the user's other conversations on an agent server.

Neither is in the standard tool set: a user picks them for an agent profile,
and Projects give ``read_conversation`` to their coordinator and workers.

``find_conversations`` lists the user's conversations with a mention link for
each, and ``read_conversation`` reads one of them. A mention is a markdown link
``[Title](conversation:<id hex>)`` that UIs show as a way to open that
conversation (see :func:`openhands.sdk.conversation.types.conversation_mention`).
"""

from openhands.tools.conversation_mentions.definition import (
    ConversationMentionsObservation,
    FindConversationsAction,
    FindConversationsTool,
    ReadConversationAction,
    ReadConversationTool,
)


__all__ = [
    "ConversationMentionsObservation",
    "FindConversationsAction",
    "FindConversationsTool",
    "ReadConversationAction",
    "ReadConversationTool",
]
