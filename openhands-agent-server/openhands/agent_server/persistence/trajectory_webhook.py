import asyncio
import logging
import sqlite3
from dataclasses import dataclass, field
from random import uniform
from threading import Lock
from typing import Annotated, Literal
from uuid import UUID
from weakref import WeakKeyDictionary

import httpx
from pydantic import BaseModel, Field, ValidationError

from openhands.agent_server.persistence.trajectory_archive import Hash, ObjectRef
from openhands.agent_server.persistence.trajectory_batches import (
    EMPTY_PREFIX_SHA256,
    MAX_BATCH_BYTES,
    FragmentManifest,
    batch_after,
    batch_prefix,
    journal_prefix,
)
from openhands.sdk.observability.trajectory_capture import (
    ShadowCapture,
)
from openhands.sdk.observability.trajectory_journal import Journal, digest


logger = logging.getLogger(__name__)
_INTERVAL = 2
_FINAL_GRACE = 3
_MISSING_ROUTE_STATUSES = frozenset({404, 405})
TRAJECTORY_ERROR_HEADER = "X-OpenHands-Trajectory-Error"
CAPTURE_DISABLED = "capture-disabled"
IngressChannel = Literal["websocket", "agent_server_api"]


def ingress_reference(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        return UUID(value).hex
    except ValueError:
        return None


def capture_disabled(response: httpx.Response) -> bool:
    return (
        response.status_code == 404
        and response.headers.get(TRAJECTORY_ERROR_HEADER) == CAPTURE_DISABLED
    )


def disable_cloud_capture(conversation_id: str, disabled: asyncio.Event) -> None:
    if not disabled.is_set():
        disabled.set()
        logger.warning(
            "Trajectory capture is disabled in Cloud for %s", conversation_id
        )


@dataclass(frozen=True)
class IngressReceipt:
    reference: str
    channel: IngressChannel
    kind: Literal["input", "run"]
    run_requested: bool
    input_sha256: str | None = None
    forwarded: bool = False


class _Acknowledgment(BaseModel):
    acked_through: Annotated[int, Field(ge=0, strict=True)]
    prefix_sha256: Hash | None = None


class _InvalidReceiverResponse(httpx.HTTPError):
    def __init__(self, response: httpx.Response) -> None:
        super().__init__("Malformed Cloud trajectory response")
        self.response = response


def _parse_response[Model: BaseModel](
    response: httpx.Response, model: type[Model]
) -> Model:
    response.raise_for_status()
    try:
        return model.model_validate_json(response.content)
    except ValidationError:
        raise _InvalidReceiverResponse(response) from None


def require_receipt_acknowledgment(response: httpx.Response) -> None:
    response.raise_for_status()
    if not response.content:
        return
    media_type = response.headers.get("content-type", "").split(";", 1)[0]
    declared_html = media_type.strip().lower() in {"text/html", "application/xhtml+xml"}
    prefix = response.content[:256].removeprefix(b"\xef\xbb\xbf").lstrip().lower()
    if declared_html or prefix.startswith((b"<!doctype html", b"<html")):
        raise _InvalidReceiverResponse(response)


@dataclass(frozen=True)
class _Prefix:
    through: int
    sha256: str


_EMPTY_PREFIX = _Prefix(0, EMPTY_PREFIX_SHA256)
_prefixes: WeakKeyDictionary[Journal, _Prefix] = WeakKeyDictionary()
_prefix_lock = Lock()


def _remember_prefix(journal: Journal, prefix: _Prefix) -> None:
    with _prefix_lock:
        _prefixes[journal] = prefix


async def _local_prefix(journal: Journal, through: int) -> _Prefix:
    with _prefix_lock:
        previous = _prefixes.get(journal, _EMPTY_PREFIX)
    if through == previous.through:
        return previous
    if through < previous.through:
        previous = _EMPTY_PREFIX
    checksum = await asyncio.to_thread(
        journal_prefix,
        journal,
        through,
        after=previous.through,
        prefix_sha256=previous.sha256,
    )
    return _Prefix(through, checksum)


async def _watermark(client: httpx.AsyncClient, url: str, journal: Journal) -> _Prefix:
    response = await client.get(url, params={"prefix": "true"})
    acknowledgment = _parse_response(response, _Acknowledgment)
    after = acknowledgment.acked_through
    if not after:
        return _EMPTY_PREFIX
    expected = await _local_prefix(journal, after)
    received = acknowledgment.prefix_sha256
    if received is None:
        return _EMPTY_PREFIX
    if received != expected.sha256:
        raise ValueError("Cloud trajectory prefix conflicts with the spool")
    _remember_prefix(journal, expected)
    return expected


async def _drain(
    client: httpx.AsyncClient, url: str, journal: Journal, *, after: int | None = None
) -> tuple[int, bool]:
    return await _Stream(url, journal, after=after).drain(client)


async def _post_batch(
    client: httpx.AsyncClient, url: str, first: int, data: bytes, prefix: str
) -> httpx.Response:
    params: dict[str, int | str] = {"first": first, "prefix_sha256": prefix}
    if len(data) <= MAX_BATCH_BYTES:
        return await client.post(
            url,
            params=params,
            content=data,
            headers={"Content-Type": "application/x-ndjson"},
        )
    fragments = []
    for offset in range(0, len(data), MAX_BATCH_BYTES):
        part = data[offset : offset + MAX_BATCH_BYTES]
        checksum = digest(part)
        response = await client.put(f"{url}/fragments/{checksum}", content=part)
        ref = _parse_response(response, ObjectRef)
        if ref.sha256 != checksum or ref.size != len(part):
            raise ValueError("Cloud returned a different trajectory fragment")
        fragments.append(ref)
    manifest = FragmentManifest(sha256=digest(data), fragments=fragments)
    return await client.post(
        url,
        params={**params, "fragmented": "true"},
        json=manifest.model_dump(),
    )


def _retryable(error: Exception) -> bool:
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
        return (
            status in _MISSING_ROUTE_STATUSES or status in (408, 429) or status >= 500
        )
    return isinstance(
        error, (_InvalidReceiverResponse, httpx.RequestError, sqlite3.OperationalError)
    )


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
    minimum = 0
    if isinstance(error, (httpx.HTTPStatusError, _InvalidReceiverResponse)):
        if (
            isinstance(error, _InvalidReceiverResponse)
            or error.response.status_code in _MISSING_ROUTE_STATUSES
        ):
            cap = 15 * 2 ** min(failures, 3)
        header = error.response.headers.get("Retry-After", "")
        if len(header) <= 6 and header.isascii() and header.isdecimal():
            minimum = int(header)
    return max(uniform(cap / 2, cap), minimum)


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
    cloud_disabled: asyncio.Event = field(default_factory=asyncio.Event)

    def recheck_prefix(self) -> None:
        with _prefix_lock:
            _prefixes.pop(self.journal, None)
        self.after = None
        self.caught_up = False

    async def drain(self, client: httpx.AsyncClient) -> tuple[int, bool]:
        prefix = (
            await _watermark(client, self.url, self.journal)
            if self.after is None
            else await _local_prefix(self.journal, self.after)
        )
        self.after = prefix.through
        for _ in range(4):
            data, through = await asyncio.to_thread(
                batch_after, self.journal, prefix.through
            )
            if not data:
                return prefix.through, True
            response = await _post_batch(
                client, self.url, prefix.through + 1, data, prefix.sha256
            )
            if _parse_response(response, _Acknowledgment).acked_through != through:
                raise ValueError("Cloud acknowledged a different trajectory range")
            checksum = await asyncio.to_thread(batch_prefix, prefix.sha256, data)
            prefix = _Prefix(through, checksum)
            self.after = through
            _remember_prefix(self.journal, prefix)
        return prefix.through, False

    async def flush(self, client: httpx.AsyncClient, now: float) -> None:
        if self.stopped or now < self.retry_at:
            return
        try:
            if self.after is None and not await asyncio.to_thread(
                _has_records, self.journal
            ):
                self.caught_up = True
                return
            _, self.caught_up = await self.drain(client)
        except (httpx.HTTPError, sqlite3.Error, ValueError, OSError) as error:
            if isinstance(error, httpx.HTTPStatusError) and capture_disabled(
                error.response
            ):
                disable_cloud_capture(self.journal.conversation_id, self.cloud_disabled)
                self.stopped = True
                return
            self.caught_up = False
            self.failures += 1
            self.stopped = not (_auth_failure(error) or _retryable(error))
            if not self.stopped:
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


async def publish(
    capture: ShadowCapture,
    base_url: str,
    headers: dict[str, str],
    idle: asyncio.Event,
    dirty: asyncio.Event | None = None,
    cloud_disabled: asyncio.Event | None = None,
) -> bool:
    """Upload the capture; return True if the final grace left records unsent."""
    if capture.journal is None or capture.writer_failed:
        return False
    journal = capture.journal
    url = f"{base_url}/trajectories/{journal.conversation_id}/{journal.instance_id}"
    if cloud_disabled is None:
        cloud_disabled = asyncio.Event()
    streams = [
        _Stream(f"{url}/{name}", source, cloud_disabled=cloud_disabled)
        for name, source in (("journal", journal), ("witness", capture.witness))
        if source is not None
    ]

    loop = asyncio.get_running_loop()
    final_check = False
    final_until: float | None = None
    async with httpx.AsyncClient(headers=headers, timeout=12) as client:
        while not capture.writer_failed and not cloud_disabled.is_set():
            if not final_check and capture.fenced:
                final_check = True
                final_until = loop.time() + _FINAL_GRACE
                for stream in streams:
                    stream.recheck_prefix()
                    stream.retry_at = 0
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
            if cloud_disabled.is_set() or all(stream.stopped for stream in streams):
                return False
            if not final_check and capture.fenced:
                continue
            is_idle = idle.is_set()
            if is_idle:
                if not was_idle or (dirty is not None and dirty.is_set()):
                    continue
                if all(stream.caught_up or stream.stopped for stream in streams):
                    return False
            delay = min(
                max(_INTERVAL, stream.retry_at - loop.time())
                for stream in streams
                if not stream.stopped and (not is_idle or not stream.caught_up)
            )
            if final_until is not None and loop.time() + delay > final_until:
                return any(not (s.caught_up or s.stopped) for s in streams)
            signal = dirty if is_idle else idle
            if signal is None:
                await asyncio.sleep(delay)
            else:
                try:
                    await asyncio.wait_for(signal.wait(), delay)
                except TimeoutError:
                    pass
    return False
