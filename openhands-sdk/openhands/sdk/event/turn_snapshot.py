"""Filesystem snapshot of the sandbox, taken at turn boundaries."""

from typing import Any, Literal

from pydantic import Field

from openhands.sdk.event.base import Event
from openhands.sdk.event.types import EventID, SourceType, UnmaskedID


class TurnSnapshotEvent(Event):
    """Record a sandbox capture at a user-message pickup."""

    source: SourceType = "environment"
    trigger: Literal["idle", "message"] = "message"
    message_ids: list[EventID] = Field(default_factory=list)
    capture_id: UnmaskedID | None = None
    capture: dict[str, Any] = Field(default_factory=dict)
