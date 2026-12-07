import asyncio
import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from itertools import islice
from pathlib import Path
from threading import RLock
from typing import Annotated, Literal
from uuid import UUID, uuid4

import httpx
from pydantic import BaseModel, Field, TypeAdapter

from openhands.agent_server.conversation_lease import ConversationOwnershipLostError
from openhands.agent_server.persistence.trajectory_webhook import (
    CAPTURE_DISABLED,
    IngressReceipt,
    _retry_delay,
    capture_disabled,
    disable_cloud_capture,
    require_receipt_acknowledgment,
)
from openhands.sdk.errors import Conflict, Unavailable
from openhands.sdk.observability.trajectory_capture import (
    SHADOW_CHECKPOINT_STAGING_PREFIX,
)
from openhands.sdk.utils.files import atomic_write_text


logger = logging.getLogger(__name__)
_PREFIX = ".trajectory-ingress-"
SETTLED_INGRESS_PREFIX = f"{SHADOW_CHECKPOINT_STAGING_PREFIX}settled-ingress-"
_COMPACT_AFTER = 64
DELIVERY_GRACE_SECONDS = 300
IngressPhase = Literal["requested", "accepted", "completed", "cancelled"]
_OutboxPhase = Literal[
    "requested", "accepted", "completed", "cancelled", "admitted", "gap", "stop"
]
_Delivery = Literal["pending", "local", "sent", "conflict"]
_DeliveryReason = Literal["capture-disabled"]
_HexUUID = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]


class _Receipt(BaseModel, frozen=True):
    reference: _HexUUID
    capture_id: _HexUUID
    phase: _OutboxPhase
    body: dict[str, str | bool | None]

    @property
    def key(self) -> tuple[str, _OutboxPhase]:
        return self.reference, self.phase


class _Entry(BaseModel, frozen=True):
    sequence: Annotated[int, Field(gt=0)]
    receipt: _Receipt
    delivery: _Delivery
    reason: _DeliveryReason | None = None
    acceptance_local: bool | None = None

    @property
    def packable(self) -> bool:
        return self.delivery == "sent" and self.receipt.phase in {
            "completed",
            "admitted",
        }


_Entries = TypeAdapter(list[_Entry])


class IngressOutbox:
    def __init__(
        self,
        directory: Path,
        write_guard: Callable[[], AbstractContextManager],
    ) -> None:
        self.directory = directory
        self._write_guard = write_guard
        self._lock = RLock()
        self._entries: dict[tuple[str, _OutboxPhase], _Entry] = {}
        self._conflicts: set[str] = set()
        self._last_stops: dict[str, int] = {}
        self._sequence = 0
        self._pending: dict[int, _Entry] = {}
        self._settled_paths: dict[Path, _Entry] = {}
        self._packed_paths: set[Path] = set()
        self._loose_sequence_watermark = 0
        entries = [
            entry
            for path in directory.glob(f"{SETTLED_INGRESS_PREFIX}*.json")
            for entry in _Entries.validate_json(path.read_bytes())
        ]
        if any(not entry.packable for entry in entries):
            raise ValueError("Invalid compacted trajectory receipt")
        packed = {entry.receipt.key: entry for entry in entries}
        self._packed_keys = set(packed)
        for path in directory.glob(f"{_PREFIX}*.json"):
            entry = _Entry.model_validate_json(path.read_bytes())
            entries.append(entry)
            previous = packed.get(entry.receipt.key)
            if previous == entry:
                self._packed_paths.add(path)
            elif previous is None:
                self._track_settled(path, entry)
        for entry in sorted(entries, key=lambda entry: entry.sequence):
            receipt = entry.receipt
            existing = self._entries.get(receipt.key)
            if existing is not None and (
                existing.receipt != receipt or not existing.packable
            ):
                raise ValueError("Conflicting trajectory ingress checkpoints")
            self._entries[receipt.key] = entry
            self._sequence = max(self._sequence, entry.sequence)
            if receipt.phase == "stop":
                self._last_stops[receipt.capture_id] = entry.sequence
            if entry.delivery == "pending":
                self._pending[entry.sequence] = entry
            elif entry.delivery == "conflict":
                self._conflicts.add(receipt.reference)

    def _store(self, entry: _Entry) -> None:
        receipt = entry.receipt
        path = self.directory / f"{_PREFIX}{receipt.reference}-{receipt.phase}.json"
        with self._write_guard():
            atomic_write_text(path, entry.model_dump_json(exclude_unset=True))
        self._entries[receipt.key] = entry
        self._track_settled(path, entry)

    def _track_settled(self, path: Path, entry: _Entry) -> None:
        if entry.packable and entry.receipt.key not in self._packed_keys:
            self._settled_paths[path] = entry
            self._loose_sequence_watermark = max(
                self._loose_sequence_watermark, entry.sequence
            )

    def _compact(self) -> bool:
        with self._lock:
            if not self._packed_paths and len(self._settled_paths) <= _COMPACT_AFTER:
                return False
            try:
                with self._write_guard():
                    if len(self._settled_paths) > _COMPACT_AFTER:
                        eligible = (
                            (path, entry)
                            for path, entry in self._settled_paths.items()
                            if entry.sequence != self._loose_sequence_watermark
                        )
                        batch = dict(islice(eligible, _COMPACT_AFTER))
                        entries = list(batch.values())
                        first = min(entry.sequence for entry in entries)
                        atomic_write_text(
                            self.directory / f"{SETTLED_INGRESS_PREFIX}{first}.json",
                            _Entries.dump_json(entries, exclude_unset=True).decode(),
                        )
                        self._packed_keys.update(entry.receipt.key for entry in entries)
                        self._packed_paths.update(batch)
                        for path in batch:
                            del self._settled_paths[path]
                    for path in tuple(islice(self._packed_paths, _COMPACT_AFTER)):
                        path.unlink(missing_ok=True)
                        self._packed_paths.remove(path)
            except OSError:
                logger.warning(
                    "Could not compact trajectory receipts in %s", self.directory
                )
                return False
            return bool(self._packed_paths or len(self._settled_paths) > _COMPACT_AFTER)

    def _record(
        self,
        receipt: _Receipt,
        *,
        local: bool = False,
        acceptance_local: bool | None = None,
    ) -> bool:
        with self._lock:
            if receipt.reference in self._conflicts:
                raise Conflict("Trajectory ingress reference conflicts")
            existing = self._entries.get(receipt.key)
            if existing is not None:
                if existing.receipt != receipt or (
                    acceptance_local is not None
                    and existing.acceptance_local not in (None, acceptance_local)
                ):
                    raise Conflict("Trajectory ingress reference conflicts")
                return False
            self._sequence += 1
            entry = _Entry(
                sequence=self._sequence,
                receipt=receipt,
                delivery="local" if local else "pending",
            )
            if acceptance_local is not None:
                entry = entry.model_copy(update={"acceptance_local": acceptance_local})
            try:
                self._store(entry)
            except OSError as error:
                raise Unavailable(
                    "Trajectory ingress checkpoint is unavailable"
                ) from error
            if receipt.phase == "stop":
                self._last_stops[receipt.capture_id] = entry.sequence
            if not local:
                self._pending[entry.sequence] = entry
            return True

    def record(
        self,
        capture_id: str,
        receipt: IngressReceipt,
        phase: IngressPhase,
        *,
        event_id: str | None = None,
        run_id: str | None = None,
        local: bool = False,
    ) -> bool:
        return self._record(
            _Receipt(
                reference=receipt.reference,
                capture_id=capture_id,
                phase=phase,
                body={
                    "kind": receipt.kind,
                    "phase": phase,
                    "channel": receipt.channel,
                    "run_requested": receipt.run_requested,
                    "input_sha256": receipt.input_sha256,
                    "forwarded": receipt.forwarded,
                    "event_id": event_id,
                    "run_id": run_id,
                },
            ),
            local=local or (receipt.forwarded and phase != "accepted"),
            acceptance_local=local
            if receipt.forwarded and phase == "requested"
            else None,
        )

    def admit(self, capture_id: str, run_id: str, origin: str) -> None:
        self._record(
            _Receipt(
                capture_id=capture_id,
                reference=run_id,
                phase="admitted",
                body={"origin": origin},
            ),
        )

    def record_capture_gap(self, capture_id: str) -> None:
        self._record(
            _Receipt(
                capture_id=capture_id,
                reference=capture_id,
                phase="gap",
                body={"reason": "capture_stream_unavailable"},
            ),
            local=True,
        )

    def has_capture_gap(self, capture_id: str) -> bool:
        with self._lock:
            return (capture_id, "gap") in self._entries

    def record_stop(self, capture_id: str) -> None:
        self._record(
            _Receipt(
                capture_id=capture_id,
                reference=uuid4().hex,
                phase="stop",
                body={},
            ),
            local=True,
        )

    def has_completed(self, reference: str) -> bool:
        with self._lock:
            return (reference, "completed") in self._entries

    def has_admissions(self, capture_id: str) -> bool:
        with self._lock:
            return any(
                phase == "admitted" and entry.receipt.capture_id == capture_id
                for (_, phase), entry in self._entries.items()
            )

    def unresolved_input_runs(self, capture_id: str) -> set[str]:
        with self._lock:
            return {
                event_id
                for (reference, phase), entry in self._entries.items()
                if phase == "accepted"
                and entry.receipt.capture_id == capture_id
                and entry.receipt.body.get("kind") == "input"
                and entry.receipt.body.get("run_requested") is True
                and (reference, "completed") not in self._entries
                and reference not in self._conflicts
                and isinstance(event_id := entry.receipt.body.get("event_id"), str)
            }

    def resumable_input(
        self, capture_id: str, event_id: str
    ) -> tuple[bool, str] | None:
        reference = UUID(event_id).hex
        with self._lock:
            accepted = self._entries.get((reference, "accepted"))
            entry = accepted or self._entries.get((reference, "requested"))
            if (
                entry is None
                or reference in self._conflicts
                or (reference, "completed") in self._entries
                or entry.receipt.capture_id != capture_id
                or entry.receipt.body.get("kind") != "input"
                or entry.receipt.body.get("run_requested") is not True
                or (
                    accepted is not None
                    and entry.receipt.body.get("event_id") != event_id
                )
            ):
                return None
            checksum = entry.receipt.body.get("input_sha256")
            return (
                (accepted is not None, checksum) if isinstance(checksum, str) else None
            )

    def complete_resumed_input(
        self, capture_id: str, event_id: str, input_sha256: str | None = None
    ) -> bool:
        reference = UUID(event_id).hex
        with self._lock:
            if (reference, "completed") in self._entries:
                return False
            accepted = self._entries.get((reference, "accepted"))
            if accepted is None and input_sha256 is not None:
                requested = self._entries.get((reference, "requested"))
                local = requested.acceptance_local if requested is not None else None
                if (
                    requested is not None
                    and requested.receipt.body.get("forwarded") is False
                ):
                    local = False
                if (
                    requested is not None
                    and local is not None
                    and self.resumable_input(capture_id, event_id)
                    == (False, input_sha256)
                ):
                    self._record(
                        requested.receipt.model_copy(
                            update={
                                "phase": "accepted",
                                "body": {
                                    **requested.receipt.body,
                                    "phase": "accepted",
                                    "event_id": event_id,
                                },
                            }
                        ),
                        local=local,
                    )
                    accepted = self._entries[reference, "accepted"]
            if (
                accepted is None
                or accepted.receipt.capture_id != capture_id
                or accepted.receipt.body.get("kind") != "input"
                or accepted.receipt.body.get("run_requested") is not True
                or accepted.receipt.body.get("event_id") != event_id
            ):
                return False
            return self._record(
                accepted.receipt.model_copy(
                    update={
                        "phase": "completed",
                        "body": {**accepted.receipt.body, "phase": "completed"},
                    }
                ),
                local=accepted.delivery == "local",
            )

    def stopped_after_request(self, reference: str) -> bool:
        with self._lock:
            requested = self._entries[reference, "requested"]
            return self._last_stops.get(requested.receipt.capture_id, 0) > (
                requested.sequence
            )

    def _next(self) -> _Entry | None:
        with self._lock:
            return next(iter(self._pending.values()), None)

    def _settle(
        self, entry: _Entry, delivery: _Delivery, reason: _DeliveryReason | None = None
    ) -> None:
        with self._lock:
            updates: dict[str, str] = {"delivery": delivery}
            if reason is not None:
                updates["reason"] = reason
            self._store(entry.model_copy(update=updates))
            if delivery == "conflict":
                self._conflicts.add(entry.receipt.reference)
            del self._pending[entry.sequence]
        self._compact()

    async def publish(
        self,
        conversation_id: str,
        webhook: tuple[str, dict[str, str]],
        dirty: asyncio.Event,
        cloud_disabled: asyncio.Event | None = None,
    ) -> None:
        base_url, headers = webhook
        failures = 0
        if cloud_disabled is None:
            cloud_disabled = asyncio.Event()
        async with httpx.AsyncClient(headers=headers, timeout=5) as client:
            while True:
                dirty.clear()
                entry = await asyncio.to_thread(self._next)
                if entry is None:
                    try:
                        more = await asyncio.to_thread(self._compact)
                    except ConversationOwnershipLostError:
                        return
                    if more or dirty.is_set():
                        continue
                    return
                receipt = entry.receipt
                url = f"{base_url}/trajectories/{conversation_id}/{receipt.capture_id}"
                try:
                    if receipt.reference in self._conflicts:
                        await asyncio.to_thread(self._settle, entry, "conflict")
                        continue
                    if cloud_disabled.is_set():
                        await asyncio.to_thread(
                            self._settle, entry, "local", CAPTURE_DISABLED
                        )
                        continue
                    if receipt.phase == "admitted":
                        response = await client.post(
                            f"{url}/admissions/{receipt.reference}", json=receipt.body
                        )
                    else:
                        response = await client.put(
                            f"{url}/ingress/{receipt.reference}", json=receipt.body
                        )
                    try:
                        require_receipt_acknowledgment(response)
                    except httpx.HTTPStatusError as error:
                        if capture_disabled(response):
                            disable_cloud_capture(conversation_id, cloud_disabled)
                            continue
                        if (
                            response.status_code == 422
                            and receipt.phase == "completed"
                            and receipt.body.get("forwarded") is True
                        ):
                            # Older receivers accept only forwarded acceptance.
                            await asyncio.to_thread(self._settle, entry, "local")
                            logger.warning(
                                "Cloud declined resumed input %s for %s. "
                                "Retry the original request key.",
                                receipt.reference,
                                conversation_id,
                            )
                            continue
                        if response.status_code not in {400, 409, 422}:
                            raise
                        await asyncio.to_thread(self._settle, entry, "conflict")
                        logger.error(
                            "Cloud rejected trajectory %s for %s/%s (%s)",
                            receipt.phase,
                            conversation_id,
                            receipt.reference,
                            error.response.status_code,
                        )
                    else:
                        await asyncio.to_thread(self._settle, entry, "sent")
                except ConversationOwnershipLostError:
                    return
                except (httpx.HTTPError, OSError) as error:
                    failures += 1
                    if failures in (1, 4, 16):
                        logger.warning(
                            "Cloud trajectory receipts pending for %s (%s)",
                            conversation_id,
                            type(error).__name__,
                        )
                    await asyncio.sleep(_retry_delay(error, failures))
                else:
                    failures = 0


def has_pending(directory: Path, *, newer_than: float | None = None) -> bool:
    for path in directory.glob(f"{_PREFIX}*.json"):
        try:
            if newer_than is not None and path.stat().st_mtime < newer_than:
                continue
            if _Entry.model_validate_json(path.read_bytes()).delivery == "pending":
                return True
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            logger.error("Unreadable trajectory ingress checkpoint in %s", directory)
            return True
    return False
