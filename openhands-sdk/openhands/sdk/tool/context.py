from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID


if TYPE_CHECKING:
    from openhands.sdk.event import ActionEvent
    from openhands.sdk.tool.schema import Action


@dataclass(frozen=True, slots=True)
class ToolCallContext:
    conversation_id: UUID
    action_id: str
    timestamp: str
    is_replay: bool = False


_current: ContextVar[tuple[Action, ToolCallContext] | None] = ContextVar(
    "openhands_tool_call", default=None
)


def current_tool_call(action: Action) -> ToolCallContext | None:
    """Return the identity of this dispatched action, or None for a direct call."""
    call = _current.get()
    return call[1] if call is not None and call[0] is action else None


@contextmanager
def tool_call_scope(
    conversation_id: UUID, event: ActionEvent | None, *, is_replay: bool = False
) -> Iterator[None]:
    call = None
    if event is not None and event.action is not None:
        context = ToolCallContext(conversation_id, event.id, event.timestamp, is_replay)
        call = event.action, context
    token = _current.set(call)
    try:
        yield
    finally:
        _current.reset(token)
