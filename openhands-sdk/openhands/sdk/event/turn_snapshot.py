"""Filesystem snapshot of the sandbox, taken at turn boundaries."""

from typing import Literal

from pydantic import Field, StrictBool, StrictInt, with_config
from typing_extensions import TypedDict

from openhands.sdk.event.base import Event
from openhands.sdk.event.types import EventID, SourceType, UnmaskedID


# Legacy daemons emitted counters alongside the receipt fields.
@with_config(extra="allow")
class TurnSnapshotReceipt(TypedDict, total=False, extra_items=StrictInt):
    capture_id: str
    status: str
    reason: str
    gate_ms: StrictInt
    pickup_realtime_ns: StrictInt
    ack_before_release: StrictBool
    error: str
    trigger: str
    unchanged: bool


class TurnSnapshotEvent(Event):
    """Record a sandbox capture at a user-message pickup."""

    source: SourceType = "environment"
    trigger: Literal["idle", "message"] = "message"
    message_ids: list[EventID] = Field(default_factory=list)
    capture_id: UnmaskedID | None = None
    capture: TurnSnapshotReceipt = Field(default_factory=TurnSnapshotReceipt)
