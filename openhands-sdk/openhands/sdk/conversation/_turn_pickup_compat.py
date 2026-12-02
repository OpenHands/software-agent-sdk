import json
from typing import Final

from openhands.sdk.event.turn_pickup import TurnPickupEvent, TurnPickupStatus


LEGACY_PICKUP_DIR: Final[str] = "turn-snapshots"
LEGACY_PICKUP_KIND: Final[str] = "TurnSnapshotEvent"


def read_legacy_pickup(payload: str) -> TurnPickupEvent:
    record = json.loads(payload)
    if not isinstance(record, dict) or record.get("kind") != LEGACY_PICKUP_KIND:
        raise ValueError("Invalid legacy pickup event")
    capture = record.get("capture", {})
    if not isinstance(capture, dict):
        raise ValueError("Invalid legacy pickup receipt")
    receipt = {
        key: value
        if value is None or isinstance(value, (str, int, bool))
        else json.dumps(value, separators=(",", ":"))
        for key, value in capture.items()
    }
    capture_id = record.get("capture_id") or receipt.get("capture_id")
    if isinstance(capture_id, str) and capture_id:
        receipt.setdefault("capture_id", capture_id)
    else:
        capture_id = record["id"]
    if "trigger" in record:
        receipt.setdefault("trigger", record["trigger"])
    previous_status = receipt.get("status")
    status: TurnPickupStatus = "error"
    if previous_status in ("pending", "partial", "ready"):
        status = "acknowledged"
    elif previous_status == "skipped":
        status = "skipped"
    ack = receipt.get("ack_before_release")
    return TurnPickupEvent.model_validate(
        {
            "id": record["id"],
            "timestamp": record["timestamp"],
            "source": record.get("source", "environment"),
            "parent_id": record.get("parent_id"),
            "pickup_id": capture_id,
            "message_ids": record.get("message_ids", []),
            "pickup_realtime_ns": _legacy_integer(receipt.get("pickup_realtime_ns")),
            "wait_ms": _legacy_integer(receipt.get("gate_ms")),
            "status": status,
            "ack_before_release": (
                int(ack)
                if status == "acknowledged" and isinstance(ack, int) and ack in (0, 1)
                else None
            ),
            "receipt": receipt,
        }
    )


def _legacy_integer(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None
