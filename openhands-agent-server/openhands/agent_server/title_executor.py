import asyncio
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress

from openhands.sdk import LLM
from openhands.sdk.llm.llm import DEFAULT_LLM_TIMEOUT_SECONDS


try:
    from os import process_cpu_count
except ImportError:
    from os import cpu_count as process_cpu_count


_TITLE_MAX_ATTEMPTS = 2
_TITLE_RETRY_MAX_WAIT_SECONDS = 8
_TITLE_MAX_WAITING = 4
_TITLE_QUEUE_WAIT_SECONDS = 30
_TITLE_RESULT_GRACE_SECONDS = 2.0


class TitleExecutor(ThreadPoolExecutor):
    def __init__(self, max_workers: int | None = None) -> None:
        if max_workers is None:
            # Match the shared executor's default capacity.
            max_workers = min(32, (process_cpu_count() or 1) + 4)
        super().__init__(max_workers, thread_name_prefix="conversation-title")
        self._slots = asyncio.BoundedSemaphore(max_workers)
        self._max_waiting = min(max_workers, _TITLE_MAX_WAITING)
        self._waiting = 0

    async def try_submit[R](
        self, call: Callable[[], R], *, allow_queue: bool = False
    ) -> Future[R] | None:
        if self._slots.locked():
            if not allow_queue or self._waiting == self._max_waiting:
                return None
            self._waiting += 1
            try:
                async with asyncio.timeout(_TITLE_QUEUE_WAIT_SECONDS):
                    await self._slots.acquire()
            except TimeoutError:
                return None
            finally:
                self._waiting -= 1
        else:
            await self._slots.acquire()

        loop = asyncio.get_running_loop()
        try:
            worker = self.submit(call)
        except BaseException:
            self._slots.release()
            raise

        def release_slot(_: Future[R]) -> None:
            with suppress(RuntimeError):
                loop.call_soon_threadsafe(self._slots.release)

        worker.add_done_callback(release_slot)
        return worker


def prepare_title_llm(llm: LLM | None) -> tuple[LLM | None, float]:
    if llm is None:
        return None, _TITLE_RESULT_GRACE_SECONDS
    timeout = llm.timeout if llm.timeout is not None else DEFAULT_LLM_TIMEOUT_SECONDS
    attempts = min(llm.num_retries, _TITLE_MAX_ATTEMPTS)
    retry_max_wait = min(llm.retry_max_wait, _TITLE_RETRY_MAX_WAIT_SECONDS)
    result_wait_seconds = (
        max(1, attempts) * timeout
        + max(0, attempts - 1) * retry_max_wait
        + _TITLE_RESULT_GRACE_SECONDS
    )
    title_llm = llm.model_copy(
        update={
            "timeout": timeout,
            "num_retries": attempts,
            "retry_min_wait": min(llm.retry_min_wait, retry_max_wait),
            "retry_max_wait": retry_max_wait,
            "fallback_strategy": None,
        }
    )
    return title_llm, result_wait_seconds
