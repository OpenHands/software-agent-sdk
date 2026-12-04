from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from threading import BoundedSemaphore

from openhands.sdk import LLM


_TITLE_PROVIDER_TIMEOUT_SECONDS = 10


class TitleExecutor(ThreadPoolExecutor):
    def __init__(self, max_workers: int = 4) -> None:
        super().__init__(max_workers, thread_name_prefix="conversation-title")
        self._slots = BoundedSemaphore(max_workers)

    def try_submit[R](self, call: Callable[[], R]) -> Future[R] | None:
        if not self._slots.acquire(blocking=False):
            return None

        try:
            worker = self.submit(call)
        except BaseException:
            self._slots.release()
            raise

        worker.add_done_callback(lambda _: self._slots.release())
        return worker


def bound_title_llm(llm: LLM | None) -> LLM | None:
    if llm is None:
        return None
    timeout = _TITLE_PROVIDER_TIMEOUT_SECONDS
    if llm.timeout is not None:
        timeout = min(llm.timeout, timeout)
    return llm.model_copy(
        update={"timeout": timeout, "num_retries": 1, "fallback_strategy": None}
    )
