from typing import Annotated, Literal

from pydantic import Field, StrictBool, StrictInt, StrictStr

from openhands.sdk.event.base import Event
from openhands.sdk.event.types import EventID, SourceType, UnmaskedID


TurnPickupStatus = Literal["acknowledged", "skipped", "error"]
TurnPickupReceipt = dict[str, StrictStr | StrictInt | StrictBool | None]


class TurnPickupEvent(Event):
    """Record the outcome of an optional user-message pickup hook."""

    source: SourceType = "environment"
    pickup_id: UnmaskedID
    message_ids: list[EventID]
    pickup_realtime_ns: int | None = None
    wait_ms: int | None = Field(
        default=None,
        description="Historical wait budget in milliseconds.",
    )
    status: TurnPickupStatus
    reason: str | None = None
    receipt: TurnPickupReceipt = Field(
        default_factory=dict, description="Opaque response fields supplied by the hook."
    )
    ack_before_release: (
        Annotated[
            StrictInt,
            Field(
                ge=0,
                le=1,
                description=(
                    "Historical ordering. 1 if acknowledgment preceded release of a "
                    "potentially mutating operation, 0 if release came first. "
                    "Omitted if unknown."
                ),
            ),
        ]
        | None
    ) = None
