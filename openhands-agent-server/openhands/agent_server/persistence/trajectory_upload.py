"""Upload trajectory journals from the spool to OpenHands Cloud (see trajectory.md)."""

import asyncio
import os
import random
import sqlite3
import time
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path

import httpx

from openhands.sdk.logger import get_logger
from openhands.sdk.observability.trajectory_journal import (
    SPOOL_ENV,
    lock,
    progress,
    read_rows,
)


logger = get_logger(__name__)

CLOUD_URL_ENV = "OPENHANDS_TRAJECTORY_CLOUD_URL"
_SCAN_SECONDS = 1.0
_CADENCE_SECONDS = 15.0
_UNREADABLE_SECONDS = 5.0
_MAX_BACKOFF_SECONDS = 300.0
_REJECTED_SECONDS = 3600.0
_SHUTDOWN_SECONDS = 3.0
_CONCURRENCY = 4
_MAX_ROWS = 1000
_MAX_BYTES = 4 * 1024 * 1024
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
    backlog: bool = False
    ended: bool = False
    stopped: bool = False

    @property
    def url_path(self) -> str:
        return f"/trajectories/{self.path.parent.name}/{self.path.stem}"


class TrajectoryUploader:
    """Sends every journal in the spool, whichever conversations are loaded.

    One request is in flight per capture and at most ``_CONCURRENCY`` overall.
    A capture is sent when it has new rows and 15 s passed, a run or the capture
    ended, or the previous batch left rows behind.
    """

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
        finally:
            for step in list(self._steps.values()):
                step.cancel()
            await self._client.aclose()

    async def _run(self) -> None:
        while True:
            await self._tick()
            await asyncio.sleep(_SCAN_SECONDS)

    async def _tick(self) -> None:
        found = await asyncio.to_thread(_journals, self._spool)
        for path in self._captures.keys() - found.keys() - self._steps.keys():
            del self._captures[path]
        now = time.monotonic()
        for path, stamp in found.items():
            capture = self._captures.setdefault(path, _Capture(path))
            capture.stamp = stamp
            if path in self._steps or capture.stopped or now < capture.retry_at:
                continue
            pending = capture.acked is None or capture.last_seq > capture.acked
            if (
                stamp != capture.seen
                or (capture.ended and not pending)
                or (
                    pending
                    and (capture.backlog or now - capture.sent_at >= _CADENCE_SECONDS)
                )
            ):
                self._steps[path] = asyncio.create_task(self._step(capture))

    async def _step(self, capture: _Capture, *, final: bool = False) -> None:
        try:
            async with self._limit:
                await self._sync(capture, final=final)
        except sqlite3.Error as error:
            logger.debug("Cannot read %s yet (%s)", capture.path, error)
            capture.retry_at = time.monotonic() + _UNREADABLE_SECONDS
        except Exception:
            logger.exception("Trajectory upload failed for %s", capture.path)
            capture.retry_at = time.monotonic() + _MAX_BACKOFF_SECONDS
        finally:
            self._steps.pop(capture.path, None)

    async def _sync(self, capture: _Capture, *, final: bool) -> None:
        if capture.acked is None and not await self._send(capture):
            return
        capture.seen = capture.stamp
        while capture.acked is not None:
            last_seq, run_ended, ended = await asyncio.to_thread(
                progress, capture.path, capture.acked
            )
            capture.last_seq, capture.ended = last_seq, ended
            if last_seq <= capture.acked:
                if ended and await asyncio.to_thread(_delete, capture.path):
                    self._captures.pop(capture.path, None)
                return
            due = run_ended or capture.backlog or final
            if not due and time.monotonic() - capture.sent_at < _CADENCE_SECONDS:
                return
            first = capture.acked + 1
            rows = await asyncio.to_thread(
                read_rows, capture.path, first, max_rows=_MAX_ROWS, max_bytes=_MAX_BYTES
            )
            body = b"".join(row + b"\n" for row in rows)
            if not await self._send(capture, first=first, body=body):
                return
            capture.sent_at = time.monotonic()
            if final:
                return

    async def _send(
        self, capture: _Capture, *, first: int | None = None, body: bytes = b""
    ) -> bool:
        """Send one request; apply the reply and return whether it was a 200."""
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
        if status in (200, 409) and (acked := _acked_through(response)) is not None:
            capture.acked = acked
            capture.backlog = status == 409 or acked < capture.last_seq
            capture.failures = 0
            return status == 200
        if status == 410:
            capture.stopped = True
            logger.info("Cloud stopped the trajectory upload of %s", capture.path)
        elif 400 <= status < 500 and status not in (401, 403, 409, 429):
            logger.error(
                "Cloud rejected the trajectory rows of %s: %d %s",
                capture.path,
                status,
                response.text[:200],
            )
            capture.retry_at = time.monotonic() + _REJECTED_SECONDS
        else:
            self._back_off(capture, response.headers.get("Retry-After"), str(status))
        return False

    def _back_off(
        self, capture: _Capture, retry_after: str | None, reason: str
    ) -> None:
        capture.failures += 1
        delay = min(_MAX_BACKOFF_SECONDS, 2.0**capture.failures)
        delay *= random.uniform(0.5, 1.0)
        if retry_after is not None:
            with suppress(ValueError):
                delay = max(0.0, float(retry_after))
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
            if not capture.stopped and capture.retry_at <= rejected_until:
                steps.append(self._step(capture, final=True))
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


def _delete(path: Path) -> bool:
    """Delete a delivered journal unless a writer still holds it."""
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
