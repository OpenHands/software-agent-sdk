import asyncio
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import suppress


try:
    from os import process_cpu_count
except ImportError:
    from os import cpu_count as process_cpu_count


class TitleExecutor(ThreadPoolExecutor):
    def __init__(self, max_workers: int | None = None) -> None:
        if max_workers is None:
            # Match the shared executor's default capacity.
            max_workers = min(32, (process_cpu_count() or 1) + 4)
        super().__init__(max_workers, thread_name_prefix="conversation-title")
        self._slots = asyncio.BoundedSemaphore(max_workers)

    async def try_submit[R](
        self, call: Callable[[], R], *, allow_queue: bool = False
    ) -> Future[R] | None:
        if not allow_queue and self._slots.locked():
            return None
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
