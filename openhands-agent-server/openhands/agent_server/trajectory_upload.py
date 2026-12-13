"""Upload trajectory journals from the spool to OpenHands Cloud (see trajectory.md)."""

import asyncio
import math
import os
import random
import sqlite3
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from openhands.sdk.logger import get_logger
from openhands.sdk.trajectory.journal import (
    SPOOL_ENV,
    corrupt,
    lock,
    progress,
    read_rows,
    set_aside,
)


logger = get_logger(__name__)

CLOUD_URL_ENV = "OPENHANDS_TRAJECTORY_CLOUD_URL"
_SCAN_SECONDS = 1.0
_CADENCE_SECONDS = 15.0
_UNREADABLE_SECONDS = 5.0
_MAX_BACKOFF_SECONDS = 300.0
_REJECTED_SECONDS = 3600.0
_SHUTDOWN_SECONDS = 3.0
_FLUSH_RETRY_SECONDS = 0.2
_CONCURRENCY = 4
_MAX_ROWS = 1000
_MAX_BYTES = 4 * 1024 * 1024
_REFUSED = (403, 413, 422)
_TIMEOUT = httpx.Timeout(60.0, connect=10.0)


@dataclass
class _Capture:
    path: Path
    acked: int | None = None
    last_seq: int = 0
    stamp: tuple[int, ...] = ()
    seen: tuple[int, ...] = ()
    sent_at: float = field(default_factory=time.monotonic)
    retry_at: float = 0.0
    failures: int = 0
    max_rows: int = 0
    suspect: int | None = None
    refused: int | None = None
    backlog: bool = False
    ended: bool = False
    gone: bool = False
    held: bool = False

    @property
    def url_path(self) -> str:
        return f"/trajectories/{self.path.parent.name}/{self.path.stem}"

    @property
    def pending(self) -> bool:
        """Whether rows remain to send: Cloud never answered, or is behind."""
        return not self.gone and (self.acked is None or self.last_seq > self.acked)


class TrajectoryUploader:
    """Sends every journal in the spool, whichever conversations are loaded."""

    def __init__(self, spool: Path, base_url: str, client: httpx.AsyncClient) -> None:
        self._spool = spool
        self._base_url = base_url.rstrip("/")
        self._client = client
        self._captures: dict[Path, _Capture] = {}
        self._steps: dict[Path, asyncio.Task[None]] = {}
        self._limit = asyncio.Semaphore(_CONCURRENCY)
        self._task: asyncio.Task[None] | None = None

    @classmethod
    def start(
        cls,
        session_api_key: str | None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> "TrajectoryUploader | None":
        """Start uploading when both the spool and the Cloud URL are configured."""
        spool = os.environ.get(SPOOL_ENV)
        base_url = os.environ.get(CLOUD_URL_ENV)
        if not spool or not base_url:
            return None
        headers = {"X-Session-API-Key": session_api_key} if session_api_key else {}
        client = httpx.AsyncClient(
            headers=headers, timeout=_TIMEOUT, transport=transport
        )
        uploader = cls(Path(spool), base_url, client)
        uploader._task = asyncio.create_task(uploader._run())
        return uploader

    async def close(self) -> None:
        """Stop, then make one bounded attempt to send what is left."""
        if self._task is not None:
            self._task.cancel()
            with suppress(asyncio.CancelledError):
                await self._task
        try:
            await asyncio.wait_for(self._final_attempt(), _SHUTDOWN_SECONDS)
        except TimeoutError:
            logger.warning("Trajectory upload did not finish before shutdown")
        except Exception:
            logger.exception("Trajectory upload failed at shutdown")
        finally:
            steps = list(self._steps.values())
            for step in steps:
                step.cancel()
            await asyncio.gather(*steps, return_exceptions=True)
            await self._client.aclose()

    async def flush(self, seconds: float, conversation: str | None = None) -> int:
        """Send what is pending, retrying for ``seconds``; return how many
        journals still hold rows Cloud has not acknowledged."""
        found = await asyncio.to_thread(_journals, self._spool)
        rejected_until = time.monotonic() + _MAX_BACKOFF_SECONDS
        captures = []
        for path, stamp in found.items():
            if conversation is not None and path.parent.name != conversation:
                continue
            capture = self._captures.setdefault(path, _Capture(path))
            capture.stamp = stamp
            captures.append(capture)
        flushes = [
            asyncio.create_task(self._flush(capture))
            for capture in captures
            if capture.retry_at <= rejected_until
        ]
        if flushes:
            try:
                await asyncio.wait(flushes, timeout=seconds)
            finally:
                for flush in flushes:
                    flush.cancel()
                await asyncio.gather(*flushes, return_exceptions=True)
        unacked = [
            asyncio.to_thread(_unacked, capture)
            for capture in captures
            if self._captures.get(capture.path) is capture and not capture.gone
        ]
        return sum(await asyncio.gather(*unacked))

    async def _flush(self, capture: _Capture) -> None:
        while True:
            while (step := self._steps.get(capture.path)) is not None:
                await asyncio.wait([step])
            if self._captures.get(capture.path) is not capture:
                return
            await self._schedule(capture, final=True)
            if (
                self._captures.get(capture.path) is not capture
                or not capture.pending
                or capture.held
                or capture.retry_at - time.monotonic() > _MAX_BACKOFF_SECONDS
            ):
                return
            await asyncio.sleep(
                max(_FLUSH_RETRY_SECONDS, capture.retry_at - time.monotonic())
            )

    async def _run(self) -> None:
        while True:
            try:
                await self._tick()
            except Exception:
                logger.exception("Trajectory upload scan of %s failed", self._spool)
                await asyncio.sleep(_CADENCE_SECONDS)
            await asyncio.sleep(_SCAN_SECONDS)

    async def _tick(self) -> None:
        found = await asyncio.to_thread(_journals, self._spool)
        for path in self._captures.keys() - found.keys() - self._steps.keys():
            del self._captures[path]
        now = time.monotonic()
        for path, stamp in found.items():
            capture = self._captures.setdefault(path, _Capture(path))
            capture.stamp = stamp
            if self._due(capture, now):
                self._schedule(capture)

    def _schedule(
        self, capture: _Capture, *, final: bool = False
    ) -> asyncio.Task[None]:
        path = capture.path
        step = asyncio.create_task(self._step(capture, final=final))
        self._steps[path] = step
        # A step cancelled before it starts never enters its own finally block.
        step.add_done_callback(lambda _: self._steps.pop(path, None))
        return step

    def _due(self, capture: _Capture, now: float) -> bool:
        if capture.path in self._steps or now < capture.retry_at:
            return False
        if capture.held:
            return capture.stamp != capture.seen
        if capture.stamp != capture.seen or (capture.ended and not capture.pending):
            return True
        return capture.pending and (
            capture.backlog or now - capture.sent_at >= _CADENCE_SECONDS
        )

    async def _step(self, capture: _Capture, *, final: bool = False) -> None:
        try:
            async with self._limit:
                await self._sync(capture, final=final)
        except sqlite3.Error as error:
            logger.debug("Cannot read %s (%s)", capture.path, error)
            delay = _REJECTED_SECONDS if corrupt(error) else _UNREADABLE_SECONDS
            capture.retry_at = time.monotonic() + delay
        except Exception:
            logger.exception("Trajectory upload failed for %s", capture.path)
            capture.retry_at = time.monotonic() + _MAX_BACKOFF_SECONDS

    async def _sync(self, capture: _Capture, *, final: bool) -> None:
        if capture.held:
            await self._set_aside(capture)
            return
        if capture.acked is None and not capture.gone:
            await self._send(capture)
            if capture.acked is None and not capture.gone:
                return
        capture.seen = capture.stamp
        while True:
            last_seq, run_ended, ended = await asyncio.to_thread(
                progress, capture.path, capture.acked or 0
            )
            capture.last_seq, capture.ended = last_seq, ended
            if not capture.gone and capture.acked and last_seq < capture.acked:
                logger.error(
                    "Cloud holds rows 1..%d of %s but the journal ends at %d: "
                    "setting it aside; its writer goes on in a new capture",
                    capture.acked,
                    capture.path,
                    last_seq,
                )
                capture.held = True
                await self._set_aside(capture)
                return
            if not capture.pending:
                if ended and await asyncio.to_thread(_delete, capture.path):
                    self._captures.pop(capture.path, None)
                return
            due = run_ended or capture.backlog or final
            if not due and time.monotonic() - capture.sent_at < _CADENCE_SECONDS:
                return
            assert capture.acked is not None
            first = capture.acked + 1
            body = await asyncio.to_thread(
                _batch, capture.path, first, capture.max_rows, capture.refused
            )
            if await self._send(capture, first=first, body=body):
                capture.sent_at = time.monotonic()
            elif not capture.gone:
                return

    async def _set_aside(self, capture: _Capture) -> None:
        capture.seen = capture.stamp
        if await asyncio.to_thread(set_aside, capture.path, "held", held_ok=True):
            self._captures.pop(capture.path, None)

    async def _send(
        self, capture: _Capture, *, first: int | None = None, body: bytes = b""
    ) -> bool:
        """Return whether the next batch can be sent immediately."""
        url = self._base_url + capture.url_path
        try:
            if first is None:
                response = await self._client.get(url)
            else:
                response = await self._client.post(
                    url,
                    params={"first": first},
                    content=body,
                    headers={"Content-Type": "application/x-ndjson"},
                )
        except httpx.HTTPError as error:
            self._back_off(capture, None, type(error).__name__)
            return False
        status = response.status_code
        retry_after = response.headers.get("Retry-After")
        if status in (200, 409) and (acked := _acked_through(response)) is not None:
            if first is not None:
                last = first + body.count(b"\n") - 1
                if acked > last:
                    # Confirm another sender's progress before retiring local rows.
                    capture.acked = None
                    capture.backlog = True
                    return False
                if (status == 200 and acked != last) or acked == first - 1:
                    self._back_off(capture, retry_after, "invalid acknowledgement")
                    return False
            elif status != 200:
                self._back_off(capture, retry_after, str(status))
                return False
            capture.acked = acked
            capture.backlog = status == 409 or acked < capture.last_seq
            capture.failures = 0
            capture.retry_at = 0.0
            capture.suspect = None
            capture.refused = None
            capture.max_rows *= 2
            if capture.max_rows >= _MAX_ROWS:
                capture.max_rows = 0
            return status == 200
        if status == 410:
            capture.gone = True
            logger.info("Cloud stopped the trajectory upload of %s", capture.path)
        elif first is not None and status in _REFUSED:
            rows = body.count(b"\n")
            logger.warning(
                "Cloud refused rows %d..%d of %s: %d",
                first,
                first + rows - 1,
                capture.path,
                status,
            )
            capture.backlog = True
            if capture.refused is not None:
                capture.refused = capture.suspect = None
                self._back_off(capture, retry_after, "gap refused")
            elif retry_after is not None:
                self._back_off(capture, retry_after, str(status))
            elif rows > 1:
                capture.max_rows = rows // 2
            elif first == 1 or (capture.ended and first == capture.last_seq):
                self._back_off(capture, None, "capture boundary refused")
            elif status == 403 and capture.suspect != first:
                capture.suspect = first
                capture.max_rows = 1
                self._back_off(capture, None, "possible temporary refusal")
            else:
                capture.max_rows = 1
                capture.refused = status
        elif 400 <= status < 500 and status not in (401, 403, 409, 429):
            logger.error(
                "Cloud rejected the trajectory rows of %s: %d",
                capture.path,
                status,
            )
            capture.retry_at = time.monotonic() + _REJECTED_SECONDS
        else:
            self._back_off(capture, retry_after, str(status))
        return False

    def _back_off(
        self, capture: _Capture, retry_after: str | None, reason: str
    ) -> None:
        capture.failures += 1
        capture.backlog = True
        delay = min(_MAX_BACKOFF_SECONDS, 2.0 ** min(capture.failures, 10))
        delay *= random.uniform(0.5, 1.0)
        if retry_after is not None:
            with suppress(ValueError):
                value = float(retry_after)
                if math.isfinite(value) and value >= 0:
                    delay = value
        capture.retry_at = time.monotonic() + delay
        log = logger.warning if capture.failures in (1, 10) else logger.debug
        log("Trajectory upload of %s will retry (%s)", capture.path, reason)

    async def _final_attempt(self) -> None:
        if self._steps:
            await asyncio.wait(list(self._steps.values()))
        found = await asyncio.to_thread(_journals, self._spool)
        rejected_until = time.monotonic() + _MAX_BACKOFF_SECONDS
        steps = []
        for path, stamp in found.items():
            capture = self._captures.setdefault(path, _Capture(path))
            capture.stamp = stamp
            if capture.retry_at <= rejected_until:
                steps.append(self._schedule(capture, final=True))
        await asyncio.gather(*steps)


def _acked_through(response: httpx.Response) -> int | None:
    try:
        acked = response.json()["acked_through"]
    except (ValueError, KeyError, TypeError):
        return None
    return acked if type(acked) is int and acked >= 0 else None


def _journals(spool: Path) -> dict[Path, tuple[int, ...]]:
    found: dict[Path, tuple[int, ...]] = {}
    for path in spool.glob("*/*.sqlite3"):
        with suppress(OSError):
            stamp = [path.stat().st_mtime_ns]
            with suppress(OSError):
                stamp.append(path.with_name(f"{path.name}-wal").stat().st_mtime_ns)
            found[path] = tuple(stamp)
    return found


def _unacked(capture: _Capture) -> bool:
    try:
        last_seq, _, _ = progress(capture.path, capture.acked or 0)
    except (OSError, sqlite3.Error):
        return capture.path.exists()
    return capture.acked is None or last_seq > capture.acked


def _batch(path: Path, first: int, max_rows: int, refused: int | None) -> bytes:
    """Read the rows from ``first``; a refused row is sent as a gap instead."""
    rows = read_rows(
        path,
        first,
        max_rows=max_rows or _MAX_ROWS,
        max_bytes=_MAX_BYTES,
        refused=refused,
    )
    if not rows:
        raise ValueError("Missing trajectory rows")
    return b"".join(row + b"\n" for row in rows)


def _delete(path: Path) -> bool:
    """Delete an ended journal unless a writer still holds it."""
    fd = lock(path.with_suffix(".lock"))
    if fd is None:
        return False
    try:
        path.unlink(missing_ok=True)
        for suffix in ("-wal", "-shm"):
            path.with_name(f"{path.name}{suffix}").unlink(missing_ok=True)
        path.with_suffix(".lock").unlink(missing_ok=True)
    finally:
        os.close(fd)
    return True
