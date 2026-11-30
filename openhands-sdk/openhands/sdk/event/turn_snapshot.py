"""Filesystem snapshot taken when the agent picks up new user messages."""

from typing import Any

from pydantic import Field

from openhands.sdk.event.base import Event
from openhands.sdk.event.types import SourceType


class TurnSnapshotEvent(Event):
    """Record the sandbox capture taken before the agent acts on user messages."""

    source: SourceType = "environment"
    message_ids: list[str] = Field(default_factory=list)
    capture: dict[str, Any] = Field(default_factory=dict)
