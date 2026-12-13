import inspect
from collections.abc import Callable
from contextlib import AbstractContextManager
from functools import wraps
from typing import Any, cast
from uuid import uuid4

from openhands.sdk.llm.utils.provider_usage import ProviderUsage
from openhands.sdk.trajectory.capture import capture_model_attempt


class LLMRequest:
    """Identify retries of one SDK call independently of provider response IDs."""

    def __init__(self, usage_id: str) -> None:
        self.usage_id = usage_id
        self.id = uuid4().hex
        self.number = 0
        self.attempt_id: str | None = None
        self.provider_usage: ProviderUsage | None = None

    def _begin(self) -> AbstractContextManager[None]:
        self.number += 1
        self.provider_usage = None
        self.attempt_id = uuid4().hex
        return capture_model_attempt(
            self.usage_id, self.id, self.number, self.attempt_id
        )

    def attempt[**P, R](self, fn: Callable[P, R]) -> Callable[P, R]:
        if inspect.iscoroutinefunction(fn):

            @wraps(fn)
            async def run_async(*args: P.args, **kwargs: P.kwargs) -> Any:
                with self._begin():
                    return await fn(*args, **kwargs)

            return cast(Callable[P, R], run_async)

        @wraps(fn)
        def run(*args: P.args, **kwargs: P.kwargs) -> R:
            with self._begin():
                return fn(*args, **kwargs)

        return run
