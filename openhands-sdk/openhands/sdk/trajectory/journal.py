"""One SQLite journal per capture, written by one thread (see README.md)."""

import hashlib
import itertools
import json
import math
import os
import shutil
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
_DEFAULT_SPOOL_MAX_BYTES = 1024**3
_MIN_FREE_FRACTION = 0.05
_MIN_FREE_BYTES = 1024**3
_CHECK_BYTES = 4 * 1024 * 1024
_QUEUE_BYTES = 64 * 1024 * 1024
_BATCH_BYTES = 8 * 1024 * 1024
_BATCH_ROWS = 1000
_CLOSE_SECONDS = 10.0
_LOCK_SECONDS = 1.0
_KEPT_KINDS = frozenset({"capture_start", "capture_gap", "capture_end"})
_RESTARTABLE = frozenset({"spool_full", "writer_failed", "queue_overflow"})
_RESTART_SECONDS = 30.0
_MAX_RESTART_SECONDS = 3600.0
_LINK_KEYS = (
    "conversation_id",
    "attempt_id",
    "action_id",
    "tool_call_id",
    "child_conversation_id",
    "event_index",
    "event_seq",
    "offset",
    "count",
)
_NOT_CAPTURED = ".not_captured"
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
    """Encode ``value`` as canonical JSON; non-finite floats become null."""
    try:
        return _dumps(value, default=_fallback)
    except ValueError:
        return _dumps(_finite(value), default=_fallback)


def _dumps(value: Any, **kwargs: Any) -> bytes:
    text = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
        **kwargs,
    )
    # A lone surrogate becomes its JSON escape instead of failing.
    return text.encode("utf-8", "backslashreplace")


def dump(model: BaseModel) -> Any:
    """Return a model as JSON data, the way events are persisted."""
    return model.model_dump(mode="json", exclude_none=True, warnings=False)


def _fallback(value: object) -> Any:
    if isinstance(value, BaseModel):
        return dump(value)
    return f"<{type(value).__name__}>"


def _finite(value: Any) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, dict):
        return {key: _finite(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_finite(item) for item in value]
    return value


def _walk(value: Any, copy: bool) -> tuple[Any, int]:
    """Return ``value``, its containers copied if ``copy``, and its size estimate."""
    if type(value) is str or isinstance(value, (str, bytes)):
        return value, len(value) + 2
    if isinstance(value, BaseModel):
        if copy:
            return _walk(dump(value), False)
        return value, _walk(vars(value), False)[1]
    if isinstance(value, dict):
        items: dict[Any, Any] = {}
        size = 2
        for key, item in value.items():
            item, item_size = _walk(item, copy)
            if copy:
                items[key] = item
            size += item_size + (len(key) if type(key) is str else 8) + 3
        return items if copy else value, size
    if isinstance(value, (list, tuple)):
        listed: list[Any] = []
        size = 2
        for item in value:
            item, item_size = _walk(item, copy)
            if copy:
                listed.append(item)
            size += item_size + 1
        return listed if copy else value, size
    return value, 8


class Payload:
    """A body the writer encodes once per capture, referenced by its sha256."""

    __slots__ = ("value", "size")

    def __init__(self, value: Any, *, owned: bool = False) -> None:
        try:
            self.value, self.size = _walk(value, copy=not owned)
        except Exception as error:
            self.value, self.size = error, 0

    @classmethod
    def collect(cls, parts: Sequence["Payload"]) -> "Payload":
        """Join payloads into one list payload; a failed part fails it."""
        joined = cls(None, owned=True)
        failed = [part.value for part in parts if isinstance(part.value, Exception)]
        joined.value = failed[0] if failed else [part.value for part in parts]
        joined.size = 2 + sum(part.size + 1 for part in parts)
        return joined

    def encode(self) -> bytes:
        if isinstance(self.value, Exception):
            raise self.value
        return canonical(self.value)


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


def gap(kind: str, error: BaseException | None = None, **data: Any) -> Row:
    error_type = type(error).__name__ if error is not None else None
    return Row("capture_gap", {"kind": kind, "error_type": error_type, **data})


def _replacement(row: Row, reason: str, error_type: str | None = None) -> Row:
    if row.kind == "attempt_end" and row.data.get("raw_response") is not None:
        data = {**row.data, "raw_response": None, "raw_response_omitted": reason}
        return Row(row.kind, data, row.run_id, row.id, row.time)
    data = {"kind": reason, "error_type": error_type, "row_kind": row.kind}
    for key in (
        "conversation_id",
        "attempt_id",
        "action_id",
        "tool_call_id",
        "child_conversation_id",
        "event_index",
        "event_seq",
        "offset",
        "count",
    ):
        if key in row.data:
            data[key] = row.data[key]
    return Row("capture_gap", data, row.run_id, row.id, row.time)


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


def lock(path: Path, *, create: bool = True) -> int | None:
    """Take an exclusive lock on ``path``; return its descriptor, or None if held."""
    if sys.platform == "win32":
        return None
    fd = os.open(path, os.O_RDWR | os.O_CREAT if create else os.O_RDONLY, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    except BaseException:
        os.close(fd)
        raise
    return fd


def _lock_folder(folder: Path) -> int | None:
    deadline = time.monotonic() + _LOCK_SECONDS
    while (fd := lock(folder, create=False)) is None:
        if time.monotonic() > deadline:
            return None
        time.sleep(0.01)
    return fd


class Journal:
    """The writable journal of one capture; holds its lock until closed."""

    def __init__(self, path: Path, lock_fd: int, *, reopen: bool = False) -> None:
        self.path = path
        self._lock_fd = lock_fd
        try:
            mode = "rw" if reopen else "rwc"
            self._db = sqlite3.connect(
                f"{path.absolute().as_uri()}?mode={mode}",
                uri=True,
                isolation_level=None,
                timeout=5.0,
            )
        except BaseException:
            os.close(lock_fd)
            raise
        try:
            self._db.execute("PRAGMA journal_mode = WAL")
            self._db.execute("PRAGMA synchronous = FULL")
            self._db.executescript(_SCHEMA)
            self._file = _file_id(path)
        except BaseException:
            self.close()
            raise

    def tail(self) -> tuple[int, str | None]:
        row = self._db.execute(
            "SELECT seq, kind FROM rows ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        return (row[0], row[1]) if row else (0, None)

    def moved(self) -> bool:
        """Whether the path no longer names this journal's file."""
        try:
            return _file_id(self.path) != self._file
        except FileNotFoundError:
            return True

    def write(self, rows: Sequence[Row]) -> None:
        db = self._db
        db.execute("BEGIN IMMEDIATE")
        try:
            seq, kind = self.tail()
            for row in rows:
                if db.execute("SELECT 1 FROM rows WHERE id = ?", (row.id,)).fetchone():
                    continue
                if kind == "capture_end":
                    raise ValueError("Cannot append to a closed trajectory journal")
                seq += 1
                kind, body, hashes = self._encode(seq, row)
                db.execute(
                    "INSERT INTO rows VALUES (?, ?, ?, ?)",
                    (seq, row.id, kind, body),
                )
                db.executemany(
                    "INSERT INTO payloads VALUES (?)", [(key,) for key in hashes]
                )
            db.execute("COMMIT")
        except BaseException:
            if db.in_transaction:
                db.execute("ROLLBACK")
            raise

    def _encode(self, seq: int, row: Row) -> tuple[str, bytes, list[str]]:
        bodies: dict[str, bytes] = {}

        def reference(value: object) -> dict[str, str]:
            if not isinstance(value, Payload):
                raise TypeError(f"Cannot encode {type(value).__name__}")
            body = value.encode()
            key = hashlib.sha256(body).hexdigest()
            bodies[key] = body
            return {"$payload": key}

        try:
            data = _dumps(row.data, default=reference)
        except Exception as error:
            return self._encode(
                seq, _replacement(row, "row_unencodable", type(error).__name__)
            )
        new = {key: body for key, body in bodies.items() if not self._stored(key)}
        payloads = b",".join(
            b'"%s":%s' % (key.encode(), body) for key, body in new.items()
        )
        body = _line(
            seq, row.id, row.kind, _timestamp(row.time), row.run_id, data, payloads
        )
        if len(body) + len(b"\n") > MAX_ROW_BYTES:
            return self._encode(seq, _replacement(row, "row_too_large"))
        return row.kind, body, list(new)

    def _stored(self, key: str) -> bool:
        found = self._db.execute("SELECT 1 FROM payloads WHERE hash = ?", (key,))
        return found.fetchone() is not None

    def close(self, *, release: bool = False) -> None:
        """Close the journal; ``release`` also deletes its lock file."""
        try:
            self._db.close()
        finally:
            if release:
                self.path.with_suffix(".lock").unlink(missing_ok=True)
            os.close(self._lock_fd)


def _file_id(path: Path) -> tuple[int, int]:
    stat = path.stat()
    return stat.st_dev, stat.st_ino


def _line(
    seq: int,
    row_id: str,
    kind: str,
    time: str,
    run_id: str | None,
    data: bytes,
    payloads: bytes = b"",
) -> bytes:
    return (
        b'{"v":1,"seq":%d,"id":%s,"kind":%s,"time":%s,"run_id":%s,"data":%s,'
        b'"payloads":{%s}}'
        % (
            seq,
            _dumps(row_id),
            _dumps(kind),
            _dumps(time),
            _dumps(run_id),
            data,
            payloads,
        )
    )


def rejected(body: bytes, status: int | None) -> bytes:
    """Replace an undeliverable row with a gap that keeps its linking IDs."""
    row = json.loads(body)
    data: dict[str, Any] = {
        "kind": "payload_unavailable" if status is None else "row_rejected",
        "error_type": None,
        "row_kind": row["kind"],
    }
    if status is not None:
        data["status"] = status
    for key in _LINK_KEYS:
        if type(value := row["data"].get(key)) in (str, int):
            data[key] = value
    row_id = hashlib.sha256(body).hexdigest()[:32]
    return _line(
        row["seq"], row_id, "capture_gap", row["time"], row["run_id"], _dumps(data)
    )


_CLOSING: set["JournalWriter"] = set()
_WRITER_ORDER = itertools.count()


class JournalWriter:
    """Owns one capture's journal; its thread opens it and drains a bounded queue."""

    def __init__(
        self,
        spool: Path,
        conversation_hex: str,
        start: dict[str, Any],
        *,
        resumed: bool,
    ) -> None:
        self.enabled = True
        self._spool = spool
        self._folder = spool / conversation_hex
        self._start = Row("capture_start", start)
        self._markers: dict[str, Path] = {}
        self._resumed = resumed
        try:
            self._max_bytes = int(os.environ[SPOOL_MAX_BYTES_ENV])
        except (KeyError, ValueError):
            self._max_bytes = _DEFAULT_SPOOL_MAX_BYTES
        self._unchecked = _CHECK_BYTES
        self._pid = os.getpid()
        self._order = next(_WRITER_ORDER)
        self._closing = False
        self._stopped: str | None = None
        self._restart_at = 0.0
        self._restarts = 0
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
            if self._bytes + row.size > _QUEUE_BYTES and (
                row.size > min(_QUEUE_BYTES, MAX_ROW_BYTES)
                or (
                    row.kind == "attempt_end"
                    and row.data.get("raw_response") is not None
                )
            ):
                row = _replacement(row, "row_queue_limit")
            overflow = self._bytes + row.size > _QUEUE_BYTES
            if overflow:
                self.enabled = False
                self._hold_restart("queue_overflow")
                row = gap("queue_overflow")
            self._push(row)
        if overflow:
            self._log_stop("queue_overflow", None)

    def fail(self, kind: str, error: BaseException | None) -> None:
        with self._cond:
            if not self.enabled or self._closing:
                return
            self.enabled = False
            self._stopped = None
            self._push(gap(kind, error))
        self._log_stop(kind, error)

    @property
    def restartable(self) -> bool:
        """Whether capture stopped for a reason that may have passed, and may retry."""
        return (
            not self.enabled
            and self._stopped is not None
            and not self._closing
            and time.monotonic() >= self._restart_at
        )

    def restart(self, initial: dict[str, Any]) -> None:
        """Continue in a new capture whose ``capture_start`` carries ``initial``."""
        with self._cond:
            if (
                not self.restartable
                or os.getpid() != self._pid
                or not self._thread.is_alive()
            ):
                return
            self._restarts += 1
            self._hold_restart(self._stopped)
            data = {
                key: self._start.data[key]
                for key in ("conversation_id", "sdk_version")
                if key in self._start.data
            }
            self.enabled = True
            self._push(Row("capture_start", {**data, **initial, "reason": "restart"}))

    def _drop_queued(self) -> None:
        dropped = [row for row in self._queue if row.kind not in _KEPT_KINDS]
        self._bytes -= sum(row.size for row in dropped)
        self._queue = deque(row for row in self._queue if row.kind in _KEPT_KINDS)

    def _hold_restart(self, kind: str | None) -> None:
        self._stopped = kind if kind in _RESTARTABLE else None
        delay = _RESTART_SECONDS * 2 ** min(self._restarts, 7)
        self._restart_at = time.monotonic() + min(delay, _MAX_RESTART_SECONDS)

    def close(self, summary: dict[str, Any] | None = None) -> None:
        with self._cond:
            if self._closing:
                return
            self._closing = True
            _CLOSING.add(self)
            if os.getpid() == self._pid:
                self._push(Row("capture_end", summary or {}))
        self._thread.join(_CLOSE_SECONDS)
        if self._thread.is_alive():
            logger.error(
                "Trajectory journal of %s was not written within %.0f s of closing",
                self._folder.name,
                _CLOSE_SECONDS,
            )
        else:
            _CLOSING.discard(self)

    def _log_stop(self, kind: str, error: BaseException | None) -> None:
        logger.error(
            "Trajectory capture of %s stopped: %s (%s)",
            self._folder.name,
            kind,
            type(error).__name__ if error is not None else "no error",
        )

    def _push(self, row: Row) -> None:
        self._queue.append(row)
        self._bytes += row.size
        self._cond.notify()

    def _run(self) -> None:
        journal = None
        try:
            journal = self._open()
        except Exception as error:
            logger.error(
                "Could not open the trajectory journal of %s (%s)",
                self._folder.name,
                type(error).__name__,
            )
        if journal is None:
            with self._cond:
                self.enabled = False
                self._queue.clear()
                self._bytes = 0
            with suppress(OSError):
                (self._folder / f"{uuid.uuid4().hex}{_NOT_CAPTURED}").touch()
            _CLOSING.discard(self)
            return
        try:
            owed: list[Row] = []
            while (batch := self._next_batch()) is not None:
                rows = batch
                if batch[0].kind == "capture_start" and batch[0] is not self._start:
                    journal, owed, rows = self._rotate(journal, owed, batch)
                if owed or rows:
                    journal, owed = self._write(journal, [*owed, *rows])
                with self._cond:
                    self._bytes -= sum(row.size for row in batch)
        finally:
            journal.close()
            _CLOSING.discard(self)

    def _open(self) -> Journal | None:
        """Wait for this process's closing writers, then lock and open a journal."""
        for writer in list(_CLOSING):
            if writer._order < self._order and writer._folder == self._folder:
                writer._thread.join(_CLOSE_SECONDS)
        existed = self._folder.is_dir()
        self._folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder_fd = _lock_folder(self._folder)
        if folder_fd is not None:
            try:
                journal = self._open_locked(lost=self._resumed and not existed)
            finally:
                os.close(folder_fd)
            if journal is not None:
                return journal
        logger.warning(
            "Trajectory of conversation %s is not captured for this load: "
            "another writer holds its journal",
            self._folder.name,
        )
        return None

    def _open_locked(self, *, lost: bool) -> Journal | None:
        for path in sorted(self._folder.glob("*.sqlite3")):
            try:
                _, kind = last_row(path)
            except sqlite3.Error as error:
                if not path.exists():
                    continue
                if not corrupt(error) or not set_aside(path, "corrupt"):
                    return None
                logger.error("Set aside the unreadable trajectory journal %s", path)
                lost = True
                continue
            if kind == "capture_end":
                continue
            fd = lock(path.with_suffix(".lock"))
            if fd is None:
                return None
            if not path.exists():
                try:
                    path.with_suffix(".lock").unlink(missing_ok=True)
                finally:
                    os.close(fd)
                continue
            journal = Journal(path, fd, reopen=True)
            if self._prepare(journal, lost, reopened=True):
                return journal
        journal = self._create()
        self._prepare(journal, lost, reopened=False)
        return journal

    def _prepare(self, journal: Journal, lost: bool, *, reopened: bool) -> bool:
        start = self._start
        try:
            seq, kind = journal.tail()
            if kind == "capture_end":
                journal.close()
                return False
            first = []
            if not seq:
                start.data["capture_id"] = journal.path.stem
                first.append(start)
            if reopened:
                checkpoint = {
                    k: v
                    for k, v in start.data.items()
                    if k.startswith("initial_")
                    or k in ("sdk_version", "configured_model")
                }
                first.append(gap("unclean_reopen", **checkpoint))
            self._queue_first(first, lost)
        except BaseException:
            journal.close()
            raise
        return True

    def _create(self) -> Journal:
        capture_id = uuid.uuid4().hex
        fd = lock(self._folder / f"{capture_id}.lock")
        assert fd is not None
        return Journal(self._folder / f"{capture_id}.sqlite3", fd)

    def _queue_first(self, rows: list[Row], lost: bool) -> None:
        markers = list(self._folder.glob(f"*{_NOT_CAPTURED}"))
        rows += [gap("spool_lost")] if lost else []
        for marker in [*markers, *_orphans(self._folder)]:
            row = (
                gap("load_not_captured")
                if marker.suffix == _NOT_CAPTURED
                else gap("journal_lost", lost_capture_id=marker.stem)
            )
            row.id = hashlib.sha256(os.fsencode(marker.name)).hexdigest()[:32]
            self._markers[row.id] = marker
            rows.append(row)
        for row in rows:
            row.time = self._start.time
        with self._cond:
            self._queue.extendleft(reversed(rows))
            self._bytes += sum(row.size for row in rows)

    def _next_batch(self) -> list[Row] | None:
        with self._cond:
            while not self._queue:
                if self._closing:
                    return None
                self._cond.wait()
            batch: list[Row] = []
            size = 0
            while self._queue and len(batch) < _BATCH_ROWS:
                head = self._queue[0]
                if batch and (
                    head.kind == "capture_start" or size + head.size > _BATCH_BYTES
                ):
                    break
                batch.append(row := self._queue.popleft())
                size += row.size
            return batch

    def _write(self, journal: Journal, rows: list[Row]) -> tuple[Journal, list[Row]]:
        """Write ``rows``; return the journal in use and the rows still owed."""
        kind, error = None, None
        try:
            if journal.moved():
                journal, rows = self._replace(journal, rows)
            if self.enabled and self._over_budget(rows):
                kind = "spool_full"
            else:
                self._commit(journal, rows)
        except Exception as failure:
            full = _error_name(failure) == "SQLITE_FULL"
            kind, error = "spool_full" if full else "writer_failed", failure
        if kind is None:
            return journal, []
        return journal, self._stop(journal, kind, error, rows)

    def _commit(self, journal: Journal, rows: list[Row]) -> None:
        deadline = time.monotonic() + 2.0
        for delay in (0.02, 0.1, None):
            try:
                journal.write(rows)
                break
            except sqlite3.OperationalError as error:
                name = _error_name(error)
                transient = not name or name.startswith(
                    ("SQLITE_BUSY", "SQLITE_LOCKED", "SQLITE_IOERR")
                )
                if (
                    delay is None
                    or journal.moved()
                    or time.monotonic() >= deadline
                    or not transient
                ):
                    raise
                time.sleep(delay)
        if self._markers:
            for row in rows:
                if marker := self._markers.pop(row.id, None):
                    with suppress(OSError):
                        marker.unlink(missing_ok=True)

    def _rotate(
        self, journal: Journal, owed: list[Row], batch: list[Row]
    ) -> tuple[Journal, list[Row], list[Row]]:
        """End this capture and go on in one that begins with ``batch[0]``."""
        start, rest = batch[0], batch[1:]
        summary = {
            key.removeprefix("initial_"): value
            for key, value in start.data.items()
            if key.startswith("initial_")
        }
        fresh = None
        try:
            if journal.moved():
                with self._cond:
                    self._stopped = None
                return journal, owed, rest
            self._unchecked = _CHECK_BYTES
            if not self.enabled or self._over_budget([]):
                raise _NotRestarted
            fresh = self._fresh_journal()
            self._commit(journal, [*owed, Row("capture_end", summary)])
        except Exception as error:
            if fresh is not None:
                _discard(fresh)
            if not isinstance(error, _NotRestarted):
                logger.warning(
                    "Could not restart the trajectory capture of %s (%s)",
                    self._folder.name,
                    type(error).__name__,
                )
            with self._cond:
                self.enabled = False
                self._drop_queued()
            return journal, owed, [row for row in rest if row.kind in _KEPT_KINDS]
        with suppress(sqlite3.Error, OSError):
            journal.close()
        start.data["capture_id"] = fresh.path.stem
        self._start = start
        with self._cond:
            self._stopped = None
        logger.warning(
            "Trajectory capture of %s goes on in %s", self._folder.name, fresh.path
        )
        return fresh, [], batch

    def _fresh_journal(self) -> Journal:
        self._folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        folder_fd = _lock_folder(self._folder)
        try:
            return self._create()
        finally:
            if folder_fd is not None:
                os.close(folder_fd)

    def _replace(self, lost: Journal, rows: list[Row]) -> tuple[Journal, list[Row]]:
        """Continue in a new capture whose first rows record the lost journal."""
        journal = self._fresh_journal()
        with suppress(sqlite3.Error, OSError):
            lost.close(release=True)
        logger.error(
            "Trajectory journal %s was removed or replaced; capture goes on in %s",
            lost.path,
            journal.path,
        )
        start = Row(
            "capture_start", {**self._start.data, "capture_id": journal.path.stem}
        )
        first = [start, gap("journal_lost", lost_capture_id=lost.path.stem)]
        return journal, [*first, *(row for row in rows if row.kind != "capture_start")]

    def _over_budget(self, rows: list[Row]) -> bool:
        incoming = sum(row.size for row in rows)
        self._unchecked += incoming
        if self._unchecked < _CHECK_BYTES:
            return False
        self._unchecked = 0
        disk = shutil.disk_usage(self._spool)
        floor = min(disk.total * _MIN_FREE_FRACTION, _MIN_FREE_BYTES)
        return (
            disk.free - incoming < floor
            or spool_bytes(self._spool) + incoming > self._max_bytes
        )

    def _stop(
        self,
        journal: Journal,
        kind: str,
        error: BaseException | None,
        rows: list[Row],
    ) -> list[Row]:
        """Record why ``rows`` were lost; return the rows owed before capture_end."""
        with self._cond:
            stopping, self.enabled = self.enabled, False
            if stopping:
                self._hold_restart(kind)
                self._drop_queued()
        if stopping:
            self._log_stop(kind, error)
        owed = [row for row in rows if row.kind in ("capture_start", "capture_gap")]
        end = [row for row in rows if row.kind == "capture_end"]
        if stopping or len(owed) + len(end) < len(rows):
            owed.append(gap(kind, error))
        try:
            self._commit(journal, [*owed, *end])
        except Exception as retry_error:
            logger.error(
                "Could not record the gap in %s (%s)%s",
                journal.path,
                type(retry_error).__name__,
                "; capture_end withheld" if end else "",
            )
            return [] if end else owed
        return []


class _NotRestarted(Exception):
    pass


def _discard(journal: Journal) -> None:
    with suppress(sqlite3.Error, OSError):
        journal.close(release=True)
    for suffix in ("", "-wal", "-shm"):
        with suppress(OSError):
            journal.path.with_name(f"{journal.path.name}{suffix}").unlink(
                missing_ok=True
            )


def corrupt(error: sqlite3.Error) -> bool:
    return _error_name(error).startswith(("SQLITE_NOTADB", "SQLITE_CORRUPT"))


def _error_name(error: BaseException) -> str:
    if isinstance(error, sqlite3.Error):
        with suppress(AttributeError):
            return error.sqlite_errorname
    return ""


def set_aside(path: Path, suffix: str, *, held_ok: bool = False) -> bool:
    """Rename a journal to ``*.<suffix>``, if no writer holds it or ``held_ok``."""
    try:
        fd = lock(path.with_suffix(".lock"))
    except FileNotFoundError:
        return False
    if fd is None and not held_ok:
        return False
    try:
        if not path.exists():
            return False
        target = f"{path.name}.{suffix}"
        if path.with_name(target).exists():
            target = f"{path.name}.{uuid.uuid4().hex}.{suffix}"
        for sidecar in ("", "-wal", "-shm"):
            with suppress(FileNotFoundError):
                path.with_name(path.name + sidecar).rename(
                    path.with_name(target + sidecar)
                )
        return True
    finally:
        if fd is not None:
            path.with_suffix(".lock").unlink(missing_ok=True)
            os.close(fd)


def _orphans(folder: Path) -> list[Path]:
    """Find unheld locks whose journals have disappeared."""
    found = []
    for path in folder.glob("*.lock"):
        try:
            fd = lock(path, create=False)
        except FileNotFoundError:
            continue
        if fd is None:
            continue
        try:
            if not path.with_suffix(".sqlite3").exists():
                found.append(path)
        finally:
            os.close(fd)
    return found


@contextmanager
def _read(path: Path) -> Iterator[sqlite3.Connection]:
    uri = f"{path.absolute().as_uri()}?mode=ro"
    with closing(sqlite3.connect(uri, uri=True, timeout=5.0)) as db:
        yield db


def last_row(path: Path) -> tuple[int, str | None]:
    """Return the last ``seq`` and its kind; ``(0, None)`` for an empty journal."""
    with _read(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name = 'rows'").fetchone():
            return 0, None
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


def iter_rows(path: Path) -> Iterator[bytes]:
    """Yield every encoded row, without the trailing newline."""
    with _read(path) as db:
        for (body,) in db.execute("SELECT body FROM rows ORDER BY seq"):
            yield body


def _references(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        if len(value) == 1 and isinstance(key := value.get("$payload"), str):
            yield key
        else:
            for item in value.values():
                yield from _references(item)
    elif isinstance(value, list):
        for item in value:
            yield from _references(item)


def _tables(db: sqlite3.Connection) -> set[str]:
    return {
        name
        for (name,) in db.execute(
            "SELECT name FROM sqlite_master WHERE name IN ('deferred','refusals')"
        )
    }


def _delivery(
    db: sqlite3.Connection, first: int
) -> tuple[dict[str, int], tuple[int, int] | None]:
    tables = _tables(db)
    refusal = None
    if "refusals" in tables:
        refusal = db.execute(
            "SELECT seq,status FROM refusals WHERE seq >= ? ORDER BY seq LIMIT 1",
            (first,),
        ).fetchone()
    if "deferred" not in tables:
        return {}, refusal
    # An offered body is delivered only when the receiver's head passes it.
    deferred = dict(
        db.execute(
            "SELECT hash, source FROM deferred WHERE offered IS NULL OR offered >= ?",
            (first,),
        )
    )
    return deferred, refusal


def retry_original(path: Path, seq: int) -> bool:
    """Send the row as written once Cloud refuses its gap or restored payloads."""
    uri = f"{path.absolute().as_uri()}?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        tables = _tables(db)
        forgotten = 0
        if "refusals" in tables:
            forgotten += db.execute("DELETE FROM refusals WHERE seq=?", (seq,)).rowcount
        if "deferred" in tables:
            forgotten += db.execute(
                "DELETE FROM deferred WHERE offered=?", (seq,)
            ).rowcount
        return forgotten > 0


def _save_delivery(
    path: Path,
    dropped: dict[str, int],
    offered: dict[str, int],
    lost: list[str],
    skipped: int | None,
    status: int | None,
) -> None:
    uri = f"{path.absolute().as_uri()}?mode=rw"
    with closing(sqlite3.connect(uri, uri=True)) as db, db:
        db.execute(
            "CREATE TABLE IF NOT EXISTS deferred "
            "(hash TEXT PRIMARY KEY, source INTEGER NOT NULL, offered INTEGER)"
        )
        if skipped is not None and status is not None:
            db.execute(
                "CREATE TABLE IF NOT EXISTS refusals "
                "(seq INTEGER PRIMARY KEY, status INTEGER NOT NULL)"
            )
            db.execute(
                "INSERT OR REPLACE INTO refusals VALUES (?,?)", (skipped, status)
            )
        db.executemany(
            "INSERT OR REPLACE INTO deferred VALUES (?, ?, NULL)", dropped.items()
        )
        db.executemany(
            "UPDATE deferred SET offered=? WHERE hash=?",
            ((seq, key) for key, seq in offered.items()),
        )
        db.executemany("DELETE FROM deferred WHERE hash=?", ((key,) for key in lost))


def _encoded_payloads(body: bytes, keys: list[str]) -> Iterator[tuple[str, bytes]]:
    # Payload hashes cover the stored JSON bytes, including key order and escapes.
    data = body.split(b',"data":', 1)[1].decode()
    decode = json.JSONDecoder().raw_decode
    _, end = decode(data)
    marker = ',"payloads":{'
    if not data.startswith(marker, end):
        raise ValueError("Missing trajectory payloads")
    index = end + len(marker)
    remaining = set(keys)
    while data[index] != "}":
        key, end = decode(data, index)
        index = end + 1
        _, end = decode(data, index)
        if key in remaining:
            encoded = data[index:end].encode()
            if hashlib.sha256(encoded).hexdigest() != key:
                raise ValueError("Invalid deferred trajectory payload")
            yield key, encoded
            remaining.remove(key)
            if not remaining:
                return
        index = end + (data[end] == ",")
    if remaining:
        raise ValueError("Missing deferred trajectory payload")


def _restore(
    db: sqlite3.Connection, body: bytes, needed: dict[str, int]
) -> bytes | None:
    row = json.loads(body)
    payloads = row["payloads"]
    size = len(body) + 1
    sources: dict[int, list[str]] = {}
    for key, source in needed.items():
        if key not in payloads:
            sources.setdefault(source, []).append(key)
    if not sources:
        return body
    extra = []
    for source, keys in sources.items():
        original = db.execute("SELECT body FROM rows WHERE seq=?", (source,)).fetchone()
        if original is None:
            raise ValueError("Missing deferred trajectory row")
        for key, encoded in _encoded_payloads(original[0], keys):
            addition = b'"%s":%s' % (key.encode(), encoded)
            size += len(addition) + bool(payloads or extra)
            if size > MAX_ROW_BYTES:
                return None
            extra.append(addition)
    return body[:-2] + (b"," if payloads else b"") + b",".join(extra) + b"}}"


def read_rows(
    path: Path, first: int, *, max_rows: int, max_bytes: int, refused: int | None = None
) -> list[bytes]:
    """Prepare a bounded upload and persist any changes in payload placement."""
    rows: list[bytes] = []
    total = 0
    skipped: int | None = None
    dropped: dict[str, int] = {}
    offered: dict[str, int] = {}
    lost: list[str] = []
    with _read(path) as db:
        deferred, refusal = _delivery(db, first)
        if refusal is not None and refusal[0] > first:
            max_rows = min(max_rows, refusal[0] - first)
        for seq, original in db.execute(
            "SELECT seq, body FROM rows WHERE seq >= ? ORDER BY seq LIMIT ?",
            (first, max_rows),
        ):
            if seq != first + len(rows):
                raise ValueError("Non-contiguous trajectory journal")
            # A segment may exist even if the receiver never advanced its head.
            if refusal is not None and refusal[0] == first:
                return [rejected(original, refusal[1])]
            needed: dict[str, int] = {}
            body: bytes | None = original
            if refused is not None:
                body = None
            elif deferred:
                data = json.loads(original)["data"]
                needed = {
                    key: deferred.pop(key)
                    for key in _references(data)
                    if key in deferred
                }
                if needed:
                    try:
                        body = _restore(db, original, needed)
                    except (ValueError, KeyError, IndexError, RecursionError):
                        body = None
                    else:
                        if body is None:
                            lost.extend(needed)
                            needed = {}
                            body = original
            if body is None:
                if not rows:
                    skipped = seq
                    dropped = {key: seq for key in json.loads(original)["payloads"]}
                    rows.append(rejected(original, refused))
                break
            if rows and total + len(body) + 1 > max_bytes:
                break
            rows.append(body)
            total += len(body) + 1
            for key in needed:
                offered[key] = seq
    if skipped is not None or offered or lost:
        _save_delivery(path, dropped, offered, lost, skipped, refused)
    return rows


def spool_bytes(spool: Path) -> int:
    total = 0
    for path in spool.glob("*/*"):
        with suppress(OSError):
            total += path.stat().st_size
    return total
