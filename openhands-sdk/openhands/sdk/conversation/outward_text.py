"""Rewrite the text an agent hands to the user before it is recorded.

A conversation can be given one *outward text filter*: a function from the
agent's text to the text to keep. It runs on the agent's terminal messages
only, the ones a person reads as the agent's answer:

- a ``MessageEvent`` from the agent (each text part), and
- an ``ActionEvent`` whose action is ``FinishAction`` (its ``message``).

Tool calls, observations, thinking and user messages pass through untouched.
The filter runs before the event is stored, so the user, later turns and
every subscriber see the same text. It must fail open: return its input
when it cannot do better.
"""

from __future__ import annotations

from collections.abc import Callable

from openhands.sdk.event import ActionEvent, Event, MessageEvent
from openhands.sdk.llm import TextContent
from openhands.sdk.tool.builtins.finish import FinishAction


OutwardTextFilter = Callable[[str], str]


def filter_outward_text(event: Event, text_filter: OutwardTextFilter) -> Event:
    """``event`` with its outward text passed through ``text_filter``, or
    ``event`` itself when it carries none or nothing changed."""
    if isinstance(event, MessageEvent) and event.source == "agent":
        message = event.llm_message
        content = list(message.content)
        changed = False
        for index, part in enumerate(content):
            if isinstance(part, TextContent):
                text = _filtered(part.text, text_filter)
                if text != part.text:
                    content[index] = part.model_copy(update={"text": text})
                    changed = True
        if not changed:
            return event
        return event.model_copy(
            update={"llm_message": message.model_copy(update={"content": content})}
        )
    if isinstance(event, ActionEvent) and isinstance(event.action, FinishAction):
        text = _filtered(event.action.message, text_filter)
        if text == event.action.message:
            return event
        return event.model_copy(
            update={"action": event.action.model_copy(update={"message": text})}
        )
    return event


def _filtered(text: str, text_filter: OutwardTextFilter) -> str:
    if not text.strip():
        return text
    return text_filter(text)
