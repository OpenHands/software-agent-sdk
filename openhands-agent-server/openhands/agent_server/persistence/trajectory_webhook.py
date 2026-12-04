import asyncio
import logging
import sqlite3
from dataclasses import dataclass
from random import uniform
from typing import Literal
from uuid import UUID

import httpx

from openhands.agent_server.persistence.trajectory_archive import ObjectRef
from openhands.agent_server.persistence.trajectory_batches import (
    MAX_BATCH_BYTES,
    FragmentManifest,
    batch_after,
)
from openhands.sdk.errors import Conflict, Unavailable
from openhands.sdk.observability.trajectory_capture import (
    Run,
    ShadowCapture,
)
from openhands.sdk.observability.trajectory_journal import Journal, digest


logger = logging.getLogger(__name__)
_INTERVAL = 2
IngressChannel = Literal["websocket", "agent_server_api"]


def ingress_reference(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return UUID(value).hex
    except ValueError:
        return None


@dataclass(frozen=True)
class IngressReceipt:
    reference: str
    channel: IngressChannel
    kind: Literal["input", "run"]
    run_requested: bool
    input_sha256: str | None = None
    forwarded: bool = False


async def record_ingress(
    capture: ShadowCapture,
    webhook: tuple[str, dict[str, str]],
    receipt: IngressReceipt,
    phase: Literal["requested", "accepted", "completed", "cancelled"],
    *,
    event_id: str | None = None,
    run_id: str | None = None,
) -> None:
    base_url, headers = webhook
    url = (
        f"{base_url}/trajectories/{capture.conversation_id}/{capture.capture_id}"
        f"/ingress/{receipt.reference}"
    )
    try:
        async with httpx.AsyncClient(headers=headers, timeout=5) as client:
            response = await client.put(
                url,
                json={
                    "kind": receipt.kind,
                    "phase": phase,
                    "channel": receipt.channel,
                    "run_requested": receipt.run_requested,
                    "input_sha256": receipt.input_sha256,
                    "forwarded": receipt.forwarded,
                    "event_id": event_id,
                    "run_id": run_id,
                },
            )
            if response.status_code == 409:
                raise Conflict("Trajectory ingress reference conflicts")
            response.raise_for_status()
    except httpx.HTTPError as error:
        raise Unavailable("Trajectory ingress receipt is unavailable") from error


def _ack(response: httpx.Response) -> int:
    response.raise_for_status()
    data = response.json()
    value = data.get("acked_through") if isinstance(data, dict) else None
    if type(value) is not int or value < 0:
        raise ValueError("Invalid Cloud trajectory acknowledgment")
    return value


async def _drain(
    client: httpx.AsyncClient, url: str, journal: Journal, *, after: int | None = None
) -> tuple[int, bool]:
    if after is None:
        after = _ack(await client.get(url))
    for _ in range(4):
        data, through = await asyncio.to_thread(batch_after, journal, after)
        if not data:
            return after, True
        response = await _post_batch(client, url, after + 1, data)
        if _ack(response) != through:
            raise ValueError("Cloud acknowledged a different trajectory range")
        after = through
    return after, False


async def _post_batch(
    client: httpx.AsyncClient, url: str, first: int, data: bytes
) -> httpx.Response:
    if len(data) <= MAX_BATCH_BYTES:
        return await client.post(
            url,
            params={"first": first},
            content=data,
            headers={"Content-Type": "application/x-ndjson"},
        )
    fragments = []
    for offset in range(0, len(data), MAX_BATCH_BYTES):
        part = data[offset : offset + MAX_BATCH_BYTES]
        checksum = digest(part)
        response = await client.put(f"{url}/fragments/{checksum}", content=part)
        response.raise_for_status()
        ref = ObjectRef.model_validate_json(response.content)
        if ref.sha256 != checksum or ref.size != len(part):
            raise ValueError("Cloud returned a different trajectory fragment")
        fragments.append(ref)
    manifest = FragmentManifest(sha256=digest(data), fragments=fragments)
    return await client.post(
        url,
        params={"first": first, "fragmented": "true"},
        json=manifest.model_dump(),
    )


def _retryable(error: Exception) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        return status in (408, 429) or status >= 500
    return isinstance(error, (httpx.RequestError, sqlite3.OperationalError))


def _auth_failure(error: Exception) -> bool:
    return isinstance(error, httpx.HTTPStatusError) and error.response.status_code in (
        401,
        403,
    )


def _retry_delay(error: Exception, failures: int) -> float:
    if _auth_failure(error):
        cap = 30 if failures == 1 else 60
        return uniform(cap / 2, cap)
    cap = min(60, 2 ** min(failures, 6))
    delay = uniform(cap / 2, cap)
    if isinstance(error, httpx.HTTPStatusError):
        header = error.response.headers.get("Retry-After", "")
        if len(header) <= 6 and header.isascii() and header.isdecimal():
            delay = max(delay, int(header))
    return delay


def _has_records(journal: Journal) -> bool:
    with journal.read() as (head, _):
        return head > 0


@dataclass
class _Stream:
    url: str
    journal: Journal
    after: int | None = None
    failures: int = 0
    retry_at: float = 0
    caught_up: bool = False
    stopped: bool = False

    async def flush(self, client: httpx.AsyncClient, now: float) -> None:
        if self.stopped or now < self.retry_at:
            return
        try:
            if self.after is None:
                if not await asyncio.to_thread(_has_records, self.journal):
                    self.caught_up = True
                    return
                self.after = _ack(await client.get(self.url))
            self.after, self.caught_up = await _drain(
                client, self.url, self.journal, after=self.after
            )
        except (httpx.HTTPError, sqlite3.Error, ValueError, OSError) as error:
            self.caught_up = False
            self.failures += 1
            self.stopped = not (_auth_failure(error) or _retryable(error))
            self.retry_at = asyncio.get_running_loop().time() + _retry_delay(
                error, self.failures
            )
            if self.stopped or self.failures in (1, 4, 16):
                logger.warning(
                    "Cloud trajectory upload failed for %s (%s, retry=%s)",
                    self.journal.conversation_id,
                    error.response.status_code
                    if isinstance(error, httpx.HTTPStatusError)
                    else type(error).__name__,
                    not self.stopped,
                )
        else:
            self.failures = 0
            self.retry_at = 0


async def admission(ticket: Run, base_url: str, headers: dict[str, str]) -> bool:
    capture = ticket.capture
    url = (
        f"{base_url}/trajectories/{capture.conversation_id}/{capture.capture_id}"
        f"/admissions/{ticket.run_id}"
    )
    async with httpx.AsyncClient(headers=headers, timeout=2) as client:
        for attempt in range(2):
            try:
                response = await client.post(
                    url, json={"origin": ticket.capture.origin}
                )
                response.raise_for_status()
                return True
            except (httpx.HTTPError, ValueError) as error:
                delay = _retry_delay(error, 1)
                if attempt == 1 or not _retryable(error) or delay > 2:
                    logger.warning(
                        "Cloud trajectory admission failed for %s (%s)",
                        capture.conversation_id,
                        type(error).__name__,
                    )
                    break
                await asyncio.sleep(delay)
    return False


async def publish(
    capture: ShadowCapture,
    base_url: str,
    headers: dict[str, str],
    idle: asyncio.Event,
    dirty: asyncio.Event | None = None,
) -> None:
    if capture.journal is None:
        return
    journal = capture.journal
    url = f"{base_url}/trajectories/{journal.conversation_id}/{journal.instance_id}"
    streams = [_Stream(f"{url}/journal", journal)]
    if capture.witness is not None:
        streams.append(_Stream(f"{url}/witness", capture.witness))

    loop = asyncio.get_running_loop()
    async with httpx.AsyncClient(headers=headers, timeout=12) as client:
        while True:
            changed = dirty is None or dirty.is_set()
            if dirty is not None:
                dirty.clear()
            was_idle = idle.is_set()
            now = loop.time()
            await asyncio.gather(
                *(
                    stream.flush(client, now)
                    for stream in streams
                    if changed or not was_idle or not stream.caught_up
                )
            )
            if all(stream.stopped for stream in streams):
                return
            is_idle = idle.is_set()
            if is_idle:
                if not was_idle or (dirty is not None and dirty.is_set()):
                    continue
                if all(stream.caught_up or stream.stopped for stream in streams):
                    return
            delay = min(
                max(_INTERVAL, stream.retry_at - loop.time())
                for stream in streams
                if not stream.stopped and (not is_idle or not stream.caught_up)
            )
            signal = dirty if is_idle else idle
            if signal is None:
                await asyncio.sleep(delay)
            else:
                try:
                    await asyncio.wait_for(signal.wait(), delay)
                except TimeoutError:
                    pass
