"""Date/time and UUID helpers."""

from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from pydantic import PlainSerializer


def utc_now() -> datetime:
    """Return the current time in UTC (``datetime.utcnow`` is deprecated)."""
    return datetime.now(UTC)


def to_utc_timestamp(timestamp: str) -> str:
    """Return an ISO event timestamp in UTC with an explicit offset.

    Events used to be stamped in naive local time, so a naive value is read as
    the local time of this process. Values that are not ISO 8601 are returned
    unchanged.
    """
    try:
        return datetime.fromisoformat(timestamp).astimezone(UTC).isoformat()
    except ValueError:
        return timestamp


def _uuid_to_hex(uuid_obj: UUID) -> str:
    return uuid_obj.hex


OpenHandsUUID = Annotated[UUID, PlainSerializer(_uuid_to_hex, when_used="json")]
"""UUID type that serialises to a hex string (no hyphens) in JSON."""
