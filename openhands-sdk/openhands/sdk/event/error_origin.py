"""Group caught exceptions by SDK code location and exception type.

Only module and qualified function names from OpenHands frames are eligible
for event origins. The key uses those names and the qualified exception type
so it is stable across processes and source line edits. Messages, locals,
source lines, filesystem paths and third-party frames never enter either field.
"""

import hashlib
import re
from collections.abc import Iterator
from types import TracebackType
from typing import NamedTuple, TypedDict


class TracebackFrame(NamedTuple):
    """Restricted frame metadata for diagnostic consumers."""

    module: str
    function: str
    lineno: int


def iter_traceback_frames(traceback: TracebackType | None) -> Iterator[TracebackFrame]:
    """Yield named frames within the first 256 traceback links."""
    for _ in range(256):
        if traceback is None:
            break
        frame = traceback.tb_frame
        module = frame.f_globals.get("__name__")
        if isinstance(module, str) and module:
            yield TracebackFrame(module, frame.f_code.co_qualname, traceback.tb_lineno)
        traceback = traceback.tb_next


class ErrorOriginFields(TypedDict, total=False):
    """Optional fields to include when constructing an error event."""

    origin: str
    grouping_key: str


_IDENTIFIER = r"[a-zA-Z_][a-zA-Z0-9_]*"
_DOTTED_IDENTIFIER = re.compile(rf"{_IDENTIFIER}(?:\.{_IDENTIFIER})*")
_OPENHANDS_MODULES = (
    "openhands.sdk",
    "openhands.agent_server",
    "openhands.tools",
    "openhands.workspace",
)


def error_origin_fields(exc: BaseException | None) -> ErrorOriginFields:
    """Build optional diagnostic fields for the deepest OpenHands frame."""
    if exc is None:
        return {}

    origin = None
    for frame in iter_traceback_frames(exc.__traceback__):
        if not any(
            frame.module == root or frame.module.startswith(f"{root}.")
            for root in _OPENHANDS_MODULES
        ):
            continue
        function = frame.function.replace(".<locals>.", ".")
        candidate = f"{frame.module}.{function}"
        if len(candidate) <= 192 and _DOTTED_IDENTIFIER.fullmatch(candidate):
            origin = candidate

    exc_type = type(exc)
    error_type = f"{exc_type.__module__}.{exc_type.__qualname__}".replace(
        ".<locals>.", "."
    )
    if origin is None or not _DOTTED_IDENTIFIER.fullmatch(error_type):
        return {}
    key = hashlib.blake2s(f"{origin}:{error_type}".encode(), digest_size=16)
    return {"origin": origin, "grouping_key": key.hexdigest()}
