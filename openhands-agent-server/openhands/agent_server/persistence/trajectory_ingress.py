import asyncio
import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from threading import RLock
from typing import Annotated, Literal
from uuid import uuid4

import httpx
from pydantic import BaseModel, Field

from openhands.agent_server.conversation_lease import ConversationOwnershipLostError
from openhands.agent_server.persistence.trajectory_webhook import (
    IngressReceipt,
    _retry_delay,
)
from openhands.sdk.errors import Conflict, Unavailable
from openhands.sdk.utils.files import atomic_write_text


logger = logging.getLogger(__name__)
_PREFIX = ".trajectory-ingress-"
IngressPhase = Literal["requested", "accepted", "completed", "cancelled"]
_OutboxPhase = Literal[
    "requested", "accepted", "completed", "cancelled", "admitted", "gap", "stop"
]
_Delivery = Literal["pending", "local", "sent", "conflict"]
_HexUUID = Annotated[str, Field(pattern=r"^[a-f0-9]{32}$")]


class _Receipt(BaseModel, frozen=True):
    reference: _HexUUID
    capture_id: _HexUUID
    phase: _OutboxPhase
    body: dict[str, str | bool | None]


class _Entry(BaseModel, frozen=True):
    sequence: Annotated[int, Field(gt=0)]
    receipt: _Receipt
    delivery: _Delivery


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
        entries = (
            _Entry.model_validate_json(path.read_bytes())
            for path in directory.glob(f"{_PREFIX}*.json")
        )
        for entry in sorted(entries, key=lambda entry: entry.sequence):
            receipt = entry.receipt
            self._entries[receipt.reference, receipt.phase] = entry
            self._sequence = entry.sequence
            if receipt.phase == "stop":
                self._last_stops[receipt.capture_id] = entry.sequence
            if entry.delivery == "pending":
                self._pending[entry.sequence] = entry
            elif entry.delivery == "conflict":
                self._conflicts.add(receipt.reference)

    @property
    def pending(self) -> bool:
        return bool(self._pending)

    def _store(self, entry: _Entry) -> None:
        receipt = entry.receipt
        path = self.directory / f"{_PREFIX}{receipt.reference}-{receipt.phase}.json"
        with self._write_guard():
            atomic_write_text(path, entry.model_dump_json())
        self._entries[receipt.reference, receipt.phase] = entry

    def _record(self, receipt: _Receipt, *, local: bool = False) -> bool:
        with self._lock:
            key = (receipt.reference, receipt.phase)
            if receipt.reference in self._conflicts:
                raise Conflict("Trajectory ingress reference conflicts")
            existing = self._entries.get(key)
            if existing is not None:
                if existing.receipt != receipt:
                    raise Conflict("Trajectory ingress reference conflicts")
                return False
            self._sequence += 1
            entry = _Entry(
                sequence=self._sequence,
                receipt=receipt,
                delivery="local" if local else "pending",
            )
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

    def stopped_after_request(self, reference: str) -> bool:
        with self._lock:
            requested = self._entries[reference, "requested"]
            return self._last_stops.get(requested.receipt.capture_id, 0) > (
                requested.sequence
            )

    def _next(self) -> _Entry | None:
        with self._lock:
            return next(iter(self._pending.values()), None)

    def _settle(self, entry: _Entry, delivery: _Delivery) -> None:
        with self._lock:
            self._store(entry.model_copy(update={"delivery": delivery}))
            if delivery == "conflict":
                self._conflicts.add(entry.receipt.reference)
            del self._pending[entry.sequence]

    async def publish(
        self,
        conversation_id: str,
        webhook: tuple[str, dict[str, str]],
        dirty: asyncio.Event,
    ) -> None:
        base_url, headers = webhook
        failures = 0
        async with httpx.AsyncClient(headers=headers, timeout=5) as client:
            while True:
                dirty.clear()
                entry = await asyncio.to_thread(self._next)
                if entry is None:
                    if dirty.is_set():
                        continue
                    return
                receipt = entry.receipt
                url = f"{base_url}/trajectories/{conversation_id}/{receipt.capture_id}"
                try:
                    if receipt.reference in self._conflicts:
                        await asyncio.to_thread(self._settle, entry, "conflict")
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
                        response.raise_for_status()
                    except httpx.HTTPStatusError as error:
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


def has_pending(directory: Path) -> bool:
    for path in directory.glob(f"{_PREFIX}*.json"):
        try:
            if _Entry.model_validate_json(path.read_bytes()).delivery == "pending":
                return True
        except (OSError, ValueError):
            logger.error("Unreadable trajectory ingress checkpoint in %s", directory)
            return True
    return False
