from __future__ import annotations

from collections.abc import Callable, Generator
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from litellm.exceptions import (
    APIConnectionError,
    BadGatewayError,
    InternalServerError,
    RateLimitError,
    ServiceUnavailableError,
    Timeout as LiteLLMTimeout,
)
from pydantic import BaseModel, Field, PrivateAttr

from openhands.sdk.llm.exceptions import LLMNoResponseError
from openhands.sdk.llm.exceptions.classifier import (
    is_budget_exceeded_error,
    is_transient_http_error,
    is_transient_proxy_auth_error,
)
from openhands.sdk.llm.llm_profile_store import LLMProfileStore
from openhands.sdk.logger import get_logger


if TYPE_CHECKING:
    from openhands.sdk.llm.llm import LLM
    from openhands.sdk.llm.llm_response import LLMResponse
    from openhands.sdk.llm.utils.metrics import Metrics
    from openhands.sdk.utils.cipher import Cipher

logger = get_logger(__name__)

# Exceptions that trigger fallback to alternate LLMs (after retries exhausted).
_LLM_FALLBACK_EXCEPTIONS: Final[tuple[type[Exception], ...]] = (
    APIConnectionError,
    BadGatewayError,
    RateLimitError,
    ServiceUnavailableError,
    LiteLLMTimeout,
    InternalServerError,
    LLMNoResponseError,
)


class FallbackStrategy(BaseModel):
    """Encapsulates fallback behavior for LLM calls.

    When the primary LLM fails with a transient error (after retries),
    this strategy tries alternate LLMs loaded from LLMProfileStore profiles.
    Fallback is per-call: each new request starts with the primary model.
    """

    fallback_llms: list[str] = Field(
        description="Ordered list of LLM profile names to try on transient failure."
    )
    profile_store_dir: str | Path | None = Field(
        default=None,
        description="Path to directory containing profiles. "
        "If not specified, defaults to `.openhands/profiles`.",
    )

    # Private: lazily resolved LLM instances, per cipher they were decrypted
    # with. Conversations with different ciphers can share a strategy (they
    # share the LLM), and each must only get what its own cipher decrypts.
    _resolved: dict[Cipher | None, list[Any]] = PrivateAttr(default_factory=dict)

    def should_fallback(self, error: Exception) -> bool:
        """Whether this error type is eligible for fallback."""
        return (
            isinstance(error, _LLM_FALLBACK_EXCEPTIONS)
            or is_transient_http_error(error)
            # LiteLLM proxy cache-miss 401s recover on retry (#18951)
            or is_transient_proxy_auth_error(error)
        ) and not is_budget_exceeded_error(error)

    def try_fallback(
        self,
        primary_model: str,
        primary_error: Exception,
        primary_metrics: Metrics,
        call_fn: Callable[[Any], LLMResponse],
        *,
        primary: LLM | None = None,
        cipher: Cipher | None = None,
    ) -> LLMResponse | None:
        """Try fallback models in the caller's role and session.

        Args:
            primary_model: The primary model name (for logging).
            primary_error: The error from the primary model.
            primary_metrics: The primary LLM's metrics for legacy direct callers.
            call_fn: A callable that takes an LLM instance and returns an LLMResponse.
            primary: The caller whose usage ID and aggregate accounting are kept.
            cipher: Decrypts fallback profiles stored encrypted at rest. An LLM
                passes the cipher of the conversation making the call.

        Returns:
            LLMResponse from the first successful fallback, or None if all fail.
        """
        total = len(self.fallback_llms)
        tried = 0
        for i, fb in enumerate(self._iter_fallbacks(cipher)):
            tried += 1
            remaining = total - i - 1
            logger.warning(
                f"[Fallback Strategy]Primary LLM ({primary_model}) failed with "
                f"{type(primary_error).__name__}, "
                f"trying fallback {i + 1}/{total} ({fb.model}); "
                f"{remaining} fallback(s) remaining"
            )
            try:
                fallback = fb.model_copy(
                    update={
                        "usage_id": primary.usage_id
                        if primary is not None
                        else fb.usage_id,
                        "fallback_strategy": None,
                    }
                )
                metrics_before = (
                    fallback.metrics.deep_copy() if primary is None else None
                )
                if primary is not None:
                    fallback._session = primary.session
                    fallback._registry_session = primary._registered_session()
                result = call_fn(fallback)
                if metrics_before is not None:
                    primary_metrics.merge(fallback.metrics.diff(metrics_before))
                logger.info(f"[Fallback Strategy] Fallback LLM ({fb.model}) succeeded")
                return result
            except Exception as fb_error:
                # A budget applies across models; another fallback cannot bypass it.
                if is_budget_exceeded_error(fb_error):
                    raise
                logger.warning(
                    "[Fallback Strategy]"
                    f"Fallback {i + 1} ({fb.model}) failed: "
                    f"{type(fb_error).__name__}: {fb_error}"
                )
                continue

        if tried > 0:
            logger.error(
                "[Fallback Strategy] All fallback LLMs failed; re-raising primary error"
            )
        return None

    def _iter_fallbacks(self, cipher: Cipher | None = None) -> Generator[Any]:
        """Yield fallback LLM instances, resolving lazily from profiles.

        Profiles are loaded one at a time, decrypted with ``cipher``, and
        appended to that cipher's ``_resolved`` list progressively.  On
        subsequent calls the already-cached instances are yielded first, then
        resolution continues for any remaining profiles that were not yet
        loaded.
        """
        resolved = self._resolved.setdefault(cipher, [])

        # Yield already-cached instances
        yield from resolved

        # Continue resolving profiles that haven't been loaded yet
        remaining_names = self.fallback_llms[len(resolved) :]
        if not remaining_names:
            return
        store = LLMProfileStore(self.profile_store_dir, cipher=cipher)
        for name in remaining_names:
            try:
                fb = store.load(name)
                resolved.append(fb)
                yield fb
            except (FileNotFoundError, ValueError) as exc:
                logger.error(
                    "[Fallback Strategy] Failed to load "
                    f"fallback profile '{name}': {exc}"
                )
