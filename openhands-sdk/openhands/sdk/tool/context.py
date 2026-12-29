"""Identity of the tool dispatch, independent of model-supplied arguments."""

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True, slots=True)
class ToolCallContext:
    conversation_id: UUID
    action_id: str
    timestamp: str


_CURRENT: ContextVar[ToolCallContext | None] = ContextVar("tool_call", default=None)


def current_tool_call() -> ToolCallContext | None:
    """Return the dispatched event's identity, or None outside an agent call."""
    return _CURRENT.get()


@contextmanager
def _tool_call_context_scope(context: ToolCallContext | None) -> Iterator[None]:
    token = _CURRENT.set(context)
    try:
        yield
    finally:
        _CURRENT.reset(token)
