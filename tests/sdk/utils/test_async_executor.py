"""Tests for AsyncExecutor shutdown behaviour."""

import threading
import time

import anyio
from anyio.to_thread import run_sync

from openhands.sdk.utils.async_executor import AsyncExecutor


def _close_in_background(executor: AsyncExecutor, **kwargs) -> threading.Event:
    """Call close() off-thread so a hang fails the test instead of freezing it."""
    done = threading.Event()

    def run() -> None:
        executor.close(**kwargs)
        done.set()

    threading.Thread(target=run, daemon=True).start()
    return done


def test_close_returns_with_task_still_running():
    """close() must not wait for in-flight tasks to finish on their own."""
    executor = AsyncExecutor()
    executor.portal.start_task_soon(anyio.sleep_forever)
    time.sleep(0.1)

    done = _close_in_background(executor)

    assert done.wait(timeout=10), "close() blocked on a task that never finishes"


def test_close_gives_up_on_uncancellable_task():
    """A task that ignores cancellation must not block close() past the timeout."""

    async def blocked_in_worker_thread() -> None:
        # anyio cannot deliver cancellation until the worker thread returns.
        await run_sync(lambda: time.sleep(30))

    executor = AsyncExecutor()
    executor.portal.start_task_soon(blocked_in_worker_thread)
    time.sleep(0.1)

    done = _close_in_background(executor, timeout=1.0)

    assert done.wait(timeout=15), "close() blocked on an uncancellable task"


def test_close_is_idempotent():
    executor = AsyncExecutor()
    _ = executor.portal

    executor.close()
    executor.close()


def test_close_without_started_portal():
    """close() on a lazily-created executor that never started a portal."""
    AsyncExecutor().close()


def test_run_async_still_works_before_close():
    executor = AsyncExecutor()

    async def add(a: int, b: int) -> int:
        return a + b

    assert executor.run_async(add, 1, 2) == 3
    executor.close()


def test_run_async_timeout_fires_when_portal_loop_is_wedged():
    """run_async(timeout=...) must enforce a wall-clock bound even when the
    portal's event loop thread itself is blocked and cannot advance timers.
    """
    import pytest

    executor = AsyncExecutor()
    loop_blocked = threading.Event()
    release_loop = threading.Event()

    async def wedge_event_loop() -> None:
        loop_blocked.set()
        # Intentionally block the portal event-loop thread synchronously so
        # anyio.fail_after timers on that loop cannot fire.
        release_loop.wait(timeout=5.0)

    async def noop() -> str:
        return "ok"

    executor.portal.start_task_soon(wedge_event_loop)
    assert loop_blocked.wait(timeout=2.0)

    start = time.monotonic()
    try:
        with pytest.raises(TimeoutError):
            executor.run_async(noop, timeout=0.2)
        elapsed = time.monotonic() - start
        assert elapsed < 1.5, f"run_async blocked on wedged portal for {elapsed:.2f}s"
    finally:
        release_loop.set()
        executor.close(timeout=1.0)
