import asyncio
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress

from openhands.sdk import LLM


_TITLE_PROVIDER_TIMEOUT_SECONDS = 60
_TITLE_MAX_ATTEMPTS = 2
_TITLE_RETRY_MAX_WAIT_SECONDS = 8
_TITLE_MAX_WAITING = 4
_TITLE_QUEUE_WAIT_SECONDS = 30
TITLE_RESULT_WAIT_SECONDS = (
    _TITLE_PROVIDER_TIMEOUT_SECONDS * _TITLE_MAX_ATTEMPTS
    + _TITLE_RETRY_MAX_WAIT_SECONDS
    + 2.0
)


class TitleExecutor(ThreadPoolExecutor):
    def __init__(self, max_workers: int = 8) -> None:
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


def bound_title_llm(llm: LLM | None) -> LLM | None:
    if llm is None:
        return None
    timeout = _TITLE_PROVIDER_TIMEOUT_SECONDS
    if llm.timeout is not None:
        timeout = min(llm.timeout, timeout)
    retry_max_wait = min(llm.retry_max_wait, _TITLE_RETRY_MAX_WAIT_SECONDS)
    return llm.model_copy(
        update={
            "timeout": timeout,
            "num_retries": min(llm.num_retries, _TITLE_MAX_ATTEMPTS),
            "retry_min_wait": min(llm.retry_min_wait, retry_max_wait),
            "retry_max_wait": retry_max_wait,
            "fallback_strategy": None,
        }
    )
