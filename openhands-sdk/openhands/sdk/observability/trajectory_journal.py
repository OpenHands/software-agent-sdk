"""The trajectory journal: one SQLite file per capture, written by one thread.

The row format, spool layout and upload protocol are described in
``openhands/agent_server/persistence/trajectory.md``.
"""

import hashlib
import json
import math
import os
import sqlite3
import sys
import threading
import time
import uuid
from collections import deque
from collections.abc import Iterator, Sequence
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from openhands.sdk.logger import get_logger


if sys.platform != "win32":
    import fcntl


logger = get_logger(__name__)

SPOOL_ENV = "OPENHANDS_TRAJECTORY_SPOOL"
SPOOL_MAX_BYTES_ENV = "OPENHANDS_TRAJECTORY_SPOOL_MAX_BYTES"
MAX_ROW_BYTES = 32 * 1024 * 1024
_DEFAULT_SPOOL_MAX_BYTES = 10 * 1024**3
_MIN_JOURNAL_BYTES = 1024 * 1024
_QUEUE_BYTES = 64 * 1024 * 1024
_BATCH_BYTES = 8 * 1024 * 1024
_BATCH_ROWS = 1000
_LAZY_PAYLOAD_BYTES = 4096
_CLOSE_SECONDS = 10.0
_OPEN_SECONDS = 1.0
_SCHEMA = """
CREATE TABLE IF NOT EXISTS rows (
    seq INTEGER PRIMARY KEY,
    id TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    body BLOB NOT NULL
);
CREATE TABLE IF NOT EXISTS payloads (hash TEXT PRIMARY KEY);
"""


def canonical(value: Any) -> bytes:
    try:
        return _dumps(value)
    except ValueError:
        return _dumps(_finite(value))


def _dumps(value: Any, **kwargs: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        **kwargs,
    ).encode()


def _finite(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _finite(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(item) for item in value]
    return value


class Payload:
    """A body stored once per capture and referenced as ``{"$payload": sha256}``.

    Mutable values are encoded on construction; ``fresh`` values (immutable or
    owned by the row) are encoded by the writer.
    """

    __slots__ = ("value", "encoded")

    def __init__(self, value: Any, *, fresh: bool = False) -> None:
        self.value = value
        self.encoded = None if fresh else canonical(value)

    def resolve(self) -> bytes:
        if self.encoded is None:
            value = self.value
            if isinstance(value, BaseModel):
                value = value.model_dump(mode="json", exclude_none=True)
            self.encoded = canonical(value)
        return self.encoded

    @property
    def size(self) -> int:
        return _LAZY_PAYLOAD_BYTES if self.encoded is None else len(self.encoded)


@dataclass(slots=True)
class Row:
    kind: str
    data: dict[str, Any]
    run_id: str | None = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    time: float = field(default_factory=time.time)
    size: int = field(init=False)

    def __post_init__(self) -> None:
        self.size = 512 + sum(payload.size for payload in _payloads(self.data))


def gap(kind: str, error: BaseException | None = None) -> Row:
    error_type = type(error).__name__ if error is not None else None
    return Row("capture_gap", {"kind": kind, "error_type": error_type})


def _payloads(value: Any) -> Iterator[Payload]:
    if isinstance(value, Payload):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _payloads(item)
    elif isinstance(value, list):
        for item in value:
            yield from _payloads(item)


def _timestamp(seconds: float) -> str:
    stamp = datetime.fromtimestamp(seconds, UTC).isoformat(timespec="microseconds")
    return stamp.removesuffix("+00:00") + "Z"


def lock(path: Path, *, directory: bool = False) -> int | None:
    """Take an exclusive lock on ``path``; return its descriptor, or None if held."""
    if sys.platform == "win32":
        return None
    fd = os.open(path, os.O_RDONLY if directory else os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


class Journal:
    """The writable journal of one capture; the caller holds its lock."""

    def __init__(self, path: Path, *, max_bytes: int) -> None:
        self.path = path
        self._db = sqlite3.connect(
            path, isolation_level=None, check_same_thread=False, timeout=5.0
        )
        try:
            self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute("PRAGMA synchronous = FULL")
            self._db.executescript(_SCHEMA)
            page_size = self._db.execute("PRAGMA page_size").fetchone()[0]
            self._max_pages = max(max_bytes // page_size, 64)
            self._db.execute(f"PRAGMA max_page_count = {self._max_pages}")
            self.last_seq: int = self._db.execute(
                "SELECT COALESCE(MAX(seq), 0) FROM rows"
            ).fetchone()[0]
        except BaseException:
            self._db.close()
            raise

    def allow_overrun(self) -> None:
        """Leave room for the rows that record a full journal."""
        self._max_pages += 64
        self._db.execute(f"PRAGMA max_page_count = {self._max_pages}")

    def write(self, rows: Sequence[Row]) -> None:
        db = self._db
        seq = self.last_seq
        db.execute("BEGIN IMMEDIATE")
        try:
            for row in rows:
                if db.execute("SELECT 1 FROM rows WHERE id = ?", (row.id,)).fetchone():
                    continue
                seq += 1
                body, hashes = self._encode(seq, row)
                db.execute(
                    "INSERT INTO rows VALUES (?, ?, ?, ?)",
                    (seq, row.id, row.kind, body),
                )
                db.executemany("INSERT INTO payloads VALUES (?)", hashes)
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise
        self.last_seq = seq

    def _encode(self, seq: int, row: Row) -> tuple[bytes, list[tuple[str]]]:
        emitted: dict[str, bytes] = {}

        def reference(value: object) -> dict[str, str]:
            if not isinstance(value, Payload):
                raise TypeError(f"Cannot encode {type(value).__name__}")
            encoded = value.resolve()
            key = hashlib.sha256(encoded).hexdigest()
            if (
                key not in emitted
                and not self._db.execute(
                    "SELECT 1 FROM payloads WHERE hash = ?", (key,)
                ).fetchone()
            ):
                emitted[key] = encoded
            return {"$payload": key}

        try:
            data = _dumps(row.data, default=reference)
        except (TypeError, ValueError, RecursionError) as error:
            return self._replace(seq, row, "row_unencodable", type(error).__name__)
        payloads = b",".join(
            b'"%s":%s' % (key.encode(), body) for key, body in emitted.items()
        )
        body = (
            b'{"v":1,"seq":%d,"id":%s,"kind":%s,"time":%s,"run_id":%s,"data":%s,'
            b'"payloads":{%s}}'
            % (
                seq,
                _dumps(row.id),
                _dumps(row.kind),
                _dumps(_timestamp(row.time)),
                _dumps(row.run_id),
                data,
                payloads,
            )
        )
        if len(body) > MAX_ROW_BYTES:
            return self._replace(seq, row, "row_too_large", None)
        return body, [(key,) for key in emitted]

    def _replace(
        self, seq: int, row: Row, kind: str, error_type: str | None
    ) -> tuple[bytes, list[tuple[str]]]:
        data = {"kind": kind, "error_type": error_type, "row_kind": row.kind}
        return self._encode(seq, Row("capture_gap", data, row.run_id, row.id, row.time))

    def close(self) -> None:
        self._db.close()


class JournalWriter:
    """Owns one journal and its lock; a long-lived thread drains a bounded queue.

    ``submit`` never blocks. Overflow, a write error or ``fail`` records a gap
    when possible and stops accepting rows; only ``close`` waits, bounded.
    """

    def __init__(self, journal: Journal, lock_fd: int, capture_id: str) -> None:
        self.path = journal.path
        self.capture_id = capture_id
        self.enabled = True
        self._journal = journal
        self._lock_fd = lock_fd
        self._pid = os.getpid()
        self._closing = False
        self._cond = threading.Condition()
        self._queue: deque[Row] = deque()
        self._bytes = 0
        self._thread = threading.Thread(
            target=self._run, name="trajectory-writer", daemon=True
        )
        self._thread.start()

    def submit(self, row: Row) -> None:
        with self._cond:
            if not self.enabled or self._closing or os.getpid() != self._pid:
                return
            if self._bytes + row.size > _QUEUE_BYTES:
                self._disable("queue_overflow", None)
            else:
                self._push(row)

    def fail(self, kind: str, error: BaseException | None) -> None:
        with self._cond:
            if self.enabled and not self._closing:
                self._disable(kind, error)

    def close(self) -> None:
        with self._cond:
            if self._closing:
                return
            self._closing = True
            if os.getpid() == self._pid:
                self._push(Row("capture_end", {}))
        self._thread.join(_CLOSE_SECONDS)
        if self._thread.is_alive():
            logger.error(
                "Trajectory journal %s was not written within %.0f s of closing",
                self.path,
                _CLOSE_SECONDS,
            )

    def _disable(self, kind: str, error: BaseException | None) -> None:
        self.enabled = False
        logger.error(
            "Trajectory capture stopped for %s: %s (%s)",
            self.path,
            kind,
            type(error).__name__ if error is not None else "no error",
        )
        self._push(gap(kind, error))

    def _push(self, row: Row) -> None:
        self._queue.append(row)
        self._bytes += row.size
        self._cond.notify()

    def _run(self) -> None:
        try:
            while (batch := self._next_batch()) is not None:
                try:
                    self._journal.write(batch)
                except Exception as error:
                    self._write_failed(error)
                with self._cond:
                    self._bytes -= sum(row.size for row in batch)
        finally:
            self._journal.close()
            os.close(self._lock_fd)

    def _next_batch(self) -> list[Row] | None:
        with self._cond:
            while not self._queue:
                if self._closing:
                    return None
                self._cond.wait()
            batch: list[Row] = []
            size = 0
            while self._queue and len(batch) < _BATCH_ROWS:
                if batch and size + self._queue[0].size > _BATCH_BYTES:
                    break
                batch.append(row := self._queue.popleft())
                size += row.size
            return batch

    def _write_failed(self, error: Exception) -> None:
        full = getattr(error, "sqlite_errorname", None) == "SQLITE_FULL"
        kind = "spool_full" if full else "writer_failed"
        logger.error(
            "Trajectory journal %s write failed: %s (%s)",
            self.path,
            kind,
            type(error).__name__,
        )
        with self._cond:
            self.enabled = False
            dropped = [row for row in self._queue if row.kind != "capture_end"]
            self._bytes -= sum(row.size for row in dropped)
            self._queue = deque(row for row in self._queue if row.kind == "capture_end")
        try:
            if full:
                self._journal.allow_overrun()
            self._journal.write([gap(kind, error)])
        except Exception as gap_error:
            logger.error(
                "Could not record the gap in %s (%s)",
                self.path,
                type(gap_error).__name__,
            )


def open_writer(
    spool: Path, conversation_hex: str, start: dict[str, Any], *, resumed: bool
) -> JournalWriter | None:
    """Open the conversation's capture: reopen an unfinished one, or start one.

    Returns None when another writer holds it. ``start`` is the data of a new
    capture's ``capture_start`` row.
    """
    folder = spool / conversation_hex
    existed = folder.is_dir()
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    deadline = time.monotonic() + _OPEN_SECONDS
    while (folder_fd := lock(folder, directory=True)) is None:
        if time.monotonic() > deadline:
            return None
        time.sleep(0.01)
    try:
        lost = False
        for path in sorted(folder.glob("*.sqlite3")):
            try:
                seq, kind = last_row(path)
            except sqlite3.Error:
                lost = lost or path.exists()
                continue
            if kind == "capture_end":
                continue
            fd = lock(path.with_suffix(".lock"))
            if fd is None:
                return None
            first = [gap("unclean_reopen")] if seq else [_start_row(start, path.stem)]
            return _start(spool, path, fd, first)
        capture_id = uuid.uuid4().hex
        fd = lock(folder / f"{capture_id}.lock")
        assert fd is not None
        first = [_start_row(start, capture_id)]
        if lost or (resumed and not existed):
            first.append(gap("spool_lost"))
        return _start(spool, folder / f"{capture_id}.sqlite3", fd, first)
    finally:
        os.close(folder_fd)


def _start_row(start: dict[str, Any], capture_id: str) -> Row:
    return Row("capture_start", {**start, "capture_id": capture_id})


def _start(spool: Path, path: Path, fd: int, first: list[Row]) -> JournalWriter:
    try:
        try:
            budget = int(os.environ.get(SPOOL_MAX_BYTES_ENV, _DEFAULT_SPOOL_MAX_BYTES))
        except ValueError:
            budget = _DEFAULT_SPOOL_MAX_BYTES
        remaining = budget - spool_bytes(spool)
        size = path.stat().st_size if path.exists() else 0
        journal = Journal(path, max_bytes=size + max(remaining, _MIN_JOURNAL_BYTES))
    except BaseException:
        os.close(fd)
        raise
    writer = JournalWriter(journal, fd, path.stem)
    for row in first:
        writer.submit(row)
    if remaining < _MIN_JOURNAL_BYTES:
        writer.fail("spool_full", None)
    return writer


@contextmanager
def _read(path: Path) -> Iterator[sqlite3.Connection]:
    uri = f"{path.absolute().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as db:
        yield db


def last_row(path: Path) -> tuple[int, str | None]:
    """Return the last ``seq`` and its kind; ``(0, None)`` for an empty journal."""
    with _read(path) as db:
        found = db.execute(
            "SELECT seq, kind FROM rows ORDER BY seq DESC LIMIT 1"
        ).fetchone()
    return (found[0], found[1]) if found else (0, None)


def progress(path: Path, after: int) -> tuple[int, bool, bool]:
    """Return the last seq, whether a run ended after ``after``, and if closed."""
    with _read(path) as db:
        last = db.execute(
            "SELECT seq, kind FROM rows ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        boundary = db.execute(
            "SELECT 1 FROM rows WHERE seq > ? AND kind IN ('run_end', 'capture_end')"
            " LIMIT 1",
            (after,),
        ).fetchone()
    if last is None:
        return 0, False, False
    return last[0], boundary is not None, last[1] == "capture_end"


def iter_rows(path: Path, first: int = 1) -> Iterator[bytes]:
    """Yield encoded rows from ``first`` on, without the trailing newline."""
    with _read(path) as db:
        for (body,) in db.execute(
            "SELECT body FROM rows WHERE seq >= ? ORDER BY seq", (first,)
        ):
            yield body


def read_rows(path: Path, first: int, *, max_rows: int, max_bytes: int) -> list[bytes]:
    """Return the rows of one upload: at most ``max_rows`` and ``max_bytes``."""
    rows: list[bytes] = []
    total = 0
    with _read(path) as db:
        for (body,) in db.execute(
            "SELECT body FROM rows WHERE seq >= ? ORDER BY seq LIMIT ?",
            (first, max_rows),
        ):
            if rows and total + len(body) + 1 > max_bytes:
                break
            rows.append(body)
            total += len(body) + 1
    return rows


def spool_bytes(spool: Path) -> int:
    total = 0
    for path in spool.glob("*/*"):
        with suppress(OSError):
            total += path.stat().st_size
    return total
