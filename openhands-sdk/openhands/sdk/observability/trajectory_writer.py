import os
from collections import deque
from collections.abc import Callable, Iterator, Sequence
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from math import inf
from threading import Condition, Thread
from time import monotonic

from openhands.sdk.logger import get_logger
from openhands.sdk.observability.trajectory_journal import Journal, JournalEntry


_BATCH_RECORDS = 32
_BATCH_SECONDS = 0.05
_PENDING_BYTES = 16 * 1024 * 1024
_PENDING_RECORDS = 128
_IDLE_SECONDS = 1.0
_SQLITE_BUSY_SECONDS = 1.5
_STALL_SECONDS = 2.0
_CAPACITY_WAIT_SECONDS = 5.0
_CLOSE_WAIT_SECONDS = 10.0
_MAX_PENDING_BATCHES = 1 + (_PENDING_RECORDS + _BATCH_RECORDS - 1) // _BATCH_RECORDS
# Include an in-flight partial batch, two store writes and completion per batch,
# and the teardown of the previous and final sessions.
_MAX_WAIT_SECONDS = _STALL_SECONDS * (3 * _MAX_PENDING_BATCHES + 2)
_SERVER_SHUTDOWNS: dict[int, dict[str, float]] = {}
logger = get_logger(__name__)


@contextmanager
def server_shutdown_scope() -> Iterator[None]:
    pid = os.getpid()
    previous = _SERVER_SHUTDOWNS.get(pid)
    _SERVER_SHUTDOWNS[pid] = {}
    try:
        yield
    finally:
        if previous is None:
            del _SERVER_SHUTDOWNS[pid]
        else:
            _SERVER_SHUTDOWNS[pid] = previous


def begin_server_shutdown() -> None:
    # The signal handler can interrupt code that holds a writer lock.
    shutdown = _SERVER_SHUTDOWNS.get(os.getpid())
    if shutdown is not None:
        shutdown.setdefault("deadline", monotonic() + _CLOSE_WAIT_SECONDS)


@dataclass(frozen=True)
class CaptureWrite:
    shadow: JournalEntry | None
    witness: JournalEntry | None

    @property
    def size(self) -> int:
        return sum(entry.size for entry in (self.shadow, self.witness) if entry)


class JournalSessions(ExitStack):
    def __init__(self, write_finished: Callable[[], None]) -> None:
        super().__init__()
        self._write_finished = write_finished
        self._writers: dict[Journal, Callable[[Sequence[JournalEntry]], list[int]]] = {}

    def write(self, journal: Journal, entries: Sequence[JournalEntry]) -> None:
        if not entries:
            return
        try:
            if journal not in self._writers:
                self._writers[journal] = self.enter_context(
                    journal.batch_writer(timeout=_SQLITE_BUSY_SECONDS)
                )
            self._writers[journal](entries)
        finally:
            self._write_finished()


class TrajectoryWriter:
    def __init__(
        self,
        write: Callable[[JournalSessions, list[CaptureWrite]], None],
        checkpoint_failure: Callable[[str], None] | None = None,
    ) -> None:
        self._write = write
        self._checkpoint_failure = checkpoint_failure
        self._pid = os.getpid()
        self._server_shutdown = _SERVER_SHUTDOWNS.get(self._pid, {})
        self._condition = Condition()
        self._queue: deque[tuple[float, CaptureWrite]] = deque()
        self._thread: Thread | None = None
        self._stop_callbacks: list[Callable[[], None]] = []
        self._submitted = 0
        self._finished = 0
        self._progress = 0
        self._pending_bytes = 0
        self._flush_through = 0
        self._failure: str | None = None
        self._closed = False
        self._shutdown: dict[str, float] = {}

    @property
    def shutdown_deadline(self) -> float:
        return min(
            self._shutdown.get("deadline", inf),
            self._server_shutdown.get("deadline", inf),
        )

    def begin_shutdown(self) -> float:
        if os.getpid() != self._pid:
            return monotonic()
        # Set the first deadline even if a waiter currently holds the condition.
        self._shutdown.setdefault("deadline", monotonic() + _CLOSE_WAIT_SECONDS)
        if self._condition.acquire(blocking=False):
            try:
                self._condition.notify_all()
            finally:
                self._condition.release()
        return self.shutdown_deadline

    def submit(self, entry: CaptureWrite) -> int:
        if os.getpid() != self._pid:
            raise RuntimeError("Trajectory writer belongs to another process")
        size = entry.size
        with self._condition:
            if self._full(size):
                self._flush_through = self._submitted
                self._condition.notify_all()
                self._wait_for(
                    lambda: self._closed or not self._full(size),
                    "queue capacity",
                    _CAPACITY_WAIT_SECONDS,
                )
            if self._failure is not None or self._closed:
                raise RuntimeError("Trajectory writer is unavailable")
            if self._expire_shutdown():
                raise RuntimeError("Trajectory writer is unavailable")
            self._start_worker()
            self._queue.append((monotonic(), entry))
            self._submitted += 1
            self._pending_bytes += size
            self._condition.notify_all()
            return self._submitted

    def _full(self, size: int) -> bool:
        pending = self._submitted - self._finished
        return pending >= _PENDING_RECORDS or (
            pending > 0 and self._pending_bytes + size > _PENDING_BYTES
        )

    def flush(self, through: int | None = None) -> bool:
        if os.getpid() != self._pid:
            return False
        with self._condition:
            through = self._submitted if through is None else through
            self._flush_through = max(self._flush_through, through)
            self._condition.notify_all()
            self._wait_for(
                lambda: self._finished >= through, "flush", _MAX_WAIT_SECONDS
            )
            return self._failure is None

    def close(self, *, incomplete: bool = False) -> bool:
        if os.getpid() != self._pid:
            return False
        deadline = self.begin_shutdown()
        self._closed = True
        if not self._condition.acquire(timeout=max(0.0, deadline - monotonic())):
            return False
        try:
            if incomplete:
                self._fail("TimeoutError", "timed out waiting for capture close")
            self._condition.notify_all()
            self._wait_for(lambda: self._thread is None, "close", _CLOSE_WAIT_SECONDS)
            return self._failure is None
        finally:
            self._condition.release()

    def after_stop(self, callback: Callable[[], None]) -> None:
        if os.getpid() != self._pid:
            return
        with self._condition:
            if not self._closed and self._failure is None:
                raise RuntimeError("Trajectory writer is still open")
            if self._thread is not None:
                self._stop_callbacks.append(callback)
                return
        callback()

    def _wait_for(
        self, ready: Callable[[], bool], operation: str, max_wait: float
    ) -> None:
        now = monotonic()
        deadline = now + max_wait
        stall_deadline = now + _STALL_SECONDS
        progress = self._progress
        while self._failure is None and not ready():
            now = monotonic()
            if self._progress != progress:
                progress = self._progress
                stall_deadline = now + _STALL_SECONDS
            shutdown = self.shutdown_deadline
            timeout = min(stall_deadline, deadline, shutdown) - now
            if timeout <= 0 or not self._condition.wait_for(
                lambda: (
                    self._failure is not None
                    or ready()
                    or self._progress != progress
                    or self.shutdown_deadline != shutdown
                ),
                timeout=timeout,
            ):
                self._fail("TimeoutError", f"timed out waiting for {operation}")
                return

    def _expire_shutdown(self) -> bool:
        if (
            self._shutdown or self._server_shutdown
        ) and monotonic() >= self.shutdown_deadline:
            self._fail("TimeoutError", "timed out draining before shutdown")
            return True
        return False

    def _start_worker(self) -> None:
        if self._thread is None:
            thread = Thread(target=self._run, name="trajectory-writer", daemon=True)
            thread.start()
            self._thread = thread

    def _mark_progress(self) -> None:
        with self._condition:
            self._progress += 1
            self._condition.notify_all()

    def _fail(self, error_type: str, reason: str) -> None:
        if self._failure is not None:
            return
        self._failure = error_type
        self._queue.clear()
        self._pending_bytes = 0
        self._condition.notify_all()
        logger.error("Trajectory writer %s", reason)
        if self._checkpoint_failure is not None:
            self._start_worker()

    def _run(self) -> None:
        callbacks: list[Callable[[], None]] = []
        try:
            while True:
                with JournalSessions(self._mark_progress) as sessions:
                    while (batch := self._next_batch()) is not None:
                        self._write(sessions, batch)
                        with self._condition:
                            if self._failure is not None or self._expire_shutdown():
                                break
                            self._finished += len(batch)
                            self._pending_bytes -= sum(entry.size for entry in batch)
                            self._progress += 1
                            self._condition.notify_all()
                with self._condition:
                    failure = self._failure
                    if failure is not None:
                        break
                    if not self._queue:
                        callbacks = self._stopped()
                        break
                    self._progress += 1
                    self._condition.notify_all()
        except BaseException as error:
            with self._condition:
                self._fail(type(error).__name__, f"failed ({type(error).__name__})")
                failure = self._failure
        if failure is not None:
            try:
                if self._checkpoint_failure is not None:
                    self._checkpoint_failure(failure)
            except BaseException as error:
                logger.error(
                    "Trajectory writer failure checkpoint failed (%s)",
                    type(error).__name__,
                )
            with self._condition:
                callbacks = self._stopped()
        for callback in callbacks:
            try:
                callback()
            except Exception as error:
                logger.error(
                    "Trajectory writer cleanup failed (%s)", type(error).__name__
                )

    def _stopped(self) -> list[Callable[[], None]]:
        self._thread = None
        callbacks, self._stop_callbacks = self._stop_callbacks, []
        self._condition.notify_all()
        return callbacks

    def _next_batch(self) -> list[CaptureWrite] | None:
        with self._condition:
            self._condition.wait_for(
                lambda: self._failure is not None or self._closed or bool(self._queue),
                timeout=_IDLE_SECONDS,
            )
            if not self._queue:
                return None
            self._condition.wait_for(
                lambda: (
                    self._failure is not None
                    or self._closed
                    or self._finished < self._flush_through
                    or len(self._queue) >= _BATCH_RECORDS
                ),
                timeout=max(0.0, self._queue[0][0] + _BATCH_SECONDS - monotonic()),
            )
            if self._failure is not None or self._expire_shutdown():
                return None
            return [
                self._queue.popleft()[1]
                for _ in range(min(len(self._queue), _BATCH_RECORDS))
            ]
