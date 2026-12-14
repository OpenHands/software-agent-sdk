"""Rewrite the text an agent hands to the user before it is recorded.

A conversation can be given one *outward text filter*: a function from the
agent's text to the text to keep. It runs on the agent's terminal text only,
the text a person reads as the agent's answer:

- the text parts of a plain answer (an assistant message without tool
  calls), and
- the ``message`` argument of a ``finish`` tool call.

Thinking, other tool calls and the thought text beside them pass through
untouched. The filter runs on the LLM's reply before any event is made from
it, so the stored events, the user, later turns and every subscriber see the
same text. The agent calls it off the event loop (``arun`` hands it to a
worker thread), so a filter may block, for example on another model. It
must fail open: return its input when it cannot do better.
"""

from __future__ import annotations

import json
from collections.abc import Callable

from openhands.sdk.llm import Message, TextContent


OutwardTextFilter = Callable[[str], str]


def filter_outward_message(
    message: Message,
    text_filter: OutwardTextFilter,
    is_finish: Callable[[str], bool],
) -> Message:
    """``message`` with its outward text passed through ``text_filter``, or
    ``message`` itself when it carries none or nothing changed.
    ``is_finish`` tells whether a tool name is the agent's finish tool."""
    if message.tool_calls:
        calls = list(message.tool_calls)
        changed = False
        for index, call in enumerate(calls):
            if not is_finish(call.name):
                continue
            arguments = _filtered_finish_arguments(call.arguments, text_filter)
            if arguments is not None:
                calls[index] = call.model_copy(update={"arguments": arguments})
                changed = True
        return message.model_copy(update={"tool_calls": calls}) if changed else message
    content = list(message.content)
    changed = False
    for index, part in enumerate(content):
        if isinstance(part, TextContent):
            text = _filtered(part.text, text_filter)
            if text != part.text:
                content[index] = part.model_copy(update={"text": text})
                changed = True
    return message.model_copy(update={"content": content}) if changed else message


def _filtered_finish_arguments(
    arguments: str, text_filter: OutwardTextFilter
) -> str | None:
    """The finish call's arguments with its message filtered; None when they
    do not parse or nothing changed (the tool call then reports as usual)."""
    try:
        parsed = json.loads(arguments)
    except ValueError:
        return None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("message"), str):
        return None
    text = _filtered(parsed["message"], text_filter)
    if text == parsed["message"]:
        return None
    return json.dumps({**parsed, "message": text}, ensure_ascii=False)


def _filtered(text: str, text_filter: OutwardTextFilter) -> str:
    if not text.strip():
        return text
    return text_filter(text)
