import asyncio
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress

from openhands.sdk import LLM


TITLE_PROVIDER_TIMEOUT_SECONDS = 30
_TITLE_QUEUE_WAIT_SECONDS = TITLE_PROVIDER_TIMEOUT_SECONDS


class TitleExecutor(ThreadPoolExecutor):
    def __init__(self, max_workers: int = 4) -> None:
        super().__init__(max_workers, thread_name_prefix="conversation-title")
        self._slots = asyncio.BoundedSemaphore(max_workers)
        self._max_waiting = max_workers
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
    timeout = TITLE_PROVIDER_TIMEOUT_SECONDS
    if llm.timeout is not None:
        timeout = min(llm.timeout, timeout)
    return llm.model_copy(
        update={"timeout": timeout, "num_retries": 1, "fallback_strategy": None}
    )
