from __future__ import annotations

import threading
import weakref
from collections.abc import Callable, Generator, Mapping
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal

from litellm.exceptions import (
    APIConnectionError,
    AuthenticationError,
    BadGatewayError,
    BadRequestError,
    BudgetExceededError,
    ContentPolicyViolationError,
    ContextWindowExceededError,
    InternalServerError,
    PermissionDeniedError,
    RateLimitError,
    ServiceUnavailableError,
    Timeout as LiteLLMTimeout,
)
from pydantic import BaseModel, Field, PrivateAttr

from openhands.sdk.llm.exceptions import (
    LLMAuthenticationError,
    LLMBadRequestError,
    LLMContentPolicyViolationError,
    LLMContextWindowExceedError,
    LLMMalformedConversationHistoryError,
    LLMNoResponseError,
    LLMRateLimitError,
    LLMServiceUnavailableError,
    LLMTimeoutError,
)
from openhands.sdk.llm.exceptions.classifier import (
    is_content_policy_violation,
    is_context_window_exceeded,
    is_quota_exhaustion_error,
    is_transient_http_error,
    looks_like_auth_error,
    looks_like_malformed_conversation_history_error,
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

# Already-mapped SDK exceptions that still represent a retryable transient
# provider failure and are eligible for fallback.
_SDK_FALLBACK_EXCEPTIONS: Final[tuple[type[Exception], ...]] = (
    LLMRateLimitError,
    LLMTimeoutError,
    LLMServiceUnavailableError,
    LLMNoResponseError,
)

# Deterministic failures: re-sending or trying another model must not obscure
# a configuration, auth, request, or policy problem.
_NON_FALLBACK_EXCEPTIONS: Final[tuple[type[Exception], ...]] = (
    LLMAuthenticationError,
    LLMBadRequestError,
    LLMContentPolicyViolationError,
    LLMContextWindowExceedError,
    LLMMalformedConversationHistoryError,
    AuthenticationError,
    PermissionDeniedError,
    BadRequestError,
    ContentPolicyViolationError,
    ContextWindowExceededError,
    BudgetExceededError,
)


FallbackMode = Literal["retry_primary", "sticky_session"]


class FallbackSessionState:
    """Per-conversation fallback pins for sticky fallback sessions.

    Shared by a conversation's LLM calls through ``LLMCallContext``. It is
    mutable runtime state, so it must never live on a shared ``LLM`` or
    ``FallbackStrategy`` instance.
    """

    def __init__(self, pins: Mapping[str, str] | None = None) -> None:
        self._lock = threading.Lock()
        self._pins: dict[str, str] = dict(pins or {})

    def pinned_profile(self, usage_id: str) -> str | None:
        with self._lock:
            return self._pins.get(usage_id)

    def pin(self, usage_id: str, profile_name: str) -> None:
        with self._lock:
            self._pins[usage_id] = profile_name

    def clear(self, usage_id: str | None = None) -> None:
        with self._lock:
            if usage_id is None:
                self._pins.clear()
            else:
                self._pins.pop(usage_id, None)

    def snapshot(self) -> dict[str, str]:
        with self._lock:
            return dict(self._pins)


class FallbackStrategy(BaseModel):
    """Encapsulates fallback behavior for LLM calls.

    When the primary LLM fails with a retryable transient error (after retries),
    this strategy tries alternate LLMs loaded from LLMProfileStore profiles.
    By default fallback is per-call: each new request starts with the primary.
    With ``mode="sticky_session"`` the first successful fallback is pinned for
    the rest of the conversation/session owned by the caller's
    ``FallbackSessionState``.
    """

    fallback_llms: list[str] = Field(
        description=(
            "Ordered list of LLM profile names to try on retryable transient failure."
        )
    )
    profile_store_dir: str | Path | None = Field(
        default=None,
        description="Path to directory containing profiles. "
        "If not specified, uses the profile store the LLM was loaded from, "
        "or `.openhands/profiles`.",
    )

    mode: FallbackMode = Field(
        default="retry_primary",
        description=(
            "Fallback persistence policy. 'retry_primary' tries the primary on "
            "each call; 'sticky_session' pins the first successful fallback for "
            "the rest of the conversation/session."
        ),
    )

    # Private: lazily resolved LLM instances, per cipher they were decrypted
    # with. Conversations with different ciphers can share a strategy (they
    # share the LLM), and each must only get what its own cipher decrypts.
    _resolved: dict[Cipher | None, list[Any]] = PrivateAttr(default_factory=dict)

    def should_fallback(self, error: Exception) -> bool:
        """Whether this error type is eligible for fallback.

        Only retryable transient provider failures qualify. Quota/budget
        exhaustion, authentication, bad-request, content-policy, context-window,
        and malformed-history errors never do.
        """
        if is_quota_exhaustion_error(error):
            return False
        if isinstance(error, _NON_FALLBACK_EXCEPTIONS):
            return False
        if (
            is_content_policy_violation(error)
            or is_context_window_exceeded(error)
            or looks_like_auth_error(error)
            or looks_like_malformed_conversation_history_error(error)
        ):
            return False
        return (
            isinstance(error, _LLM_FALLBACK_EXCEPTIONS)
            or isinstance(error, _SDK_FALLBACK_EXCEPTIONS)
            or is_transient_http_error(error)
        )

    def prepare_fallback(self, fallback: LLM, primary: LLM | None = None) -> LLM:
        """Build the fallback invocation copy for a primary call."""
        prepared = fallback.model_copy(
            update={
                "usage_id": primary.usage_id
                if primary is not None
                else fallback.usage_id,
                "fallback_strategy": None,
            }
        )
        if primary is not None:
            prepared._session = primary.session
            prepared._registry_session = primary._registered_session()
        return prepared

    def fallback_for_profile(
        self,
        profile_name: str,
        *,
        cipher: Cipher | None = None,
        profile_store: LLMProfileStore | None = None,
    ) -> LLM | None:
        """Resolve one named fallback profile (cached when already loaded)."""
        if profile_name not in self.fallback_llms:
            return None
        for name, fallback in zip(
            self.fallback_llms,
            self._iter_fallbacks(cipher, profile_store=profile_store),
        ):
            if name == profile_name:
                return fallback
        return None

    def try_fallback(
        self,
        primary_model: str,
        primary_error: Exception,
        primary_metrics: Metrics,
        call_fn: Callable[[Any], LLMResponse],
        *,
        primary: LLM | None = None,
        cipher: Cipher | None = None,
        profile_store: LLMProfileStore | None = None,
        on_event: Callable[[Any], None] | None = None,
        session_state: FallbackSessionState | None = None,
        start_index: int = 0,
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
            profile_store: The profile store to resolve fallback names from
                when the strategy does not pin ``profile_store_dir``.
            on_event: Optional callback receiving ``LLMFallbackEvent`` objects
                describing each attempt and final exhaustion.
            session_state: Optional conversation-owned fallback pin state used
                by ``sticky_session`` mode.
            start_index: First fallback index to try. Used when continuing a
                sticky fallback chain after the pinned profile fails.

        Returns:
            LLMResponse from the first successful fallback, or None if all fail.
        """
        primary_provider = (
            primary._infer_litellm_provider() if primary is not None else None
        )
        usage_id = primary.usage_id if primary is not None else "default"
        primary_error_type = type(primary_error).__name__
        total = len(self.fallback_llms)
        tried = 0
        for i, fb in enumerate(
            self._iter_fallbacks(cipher, profile_store=profile_store)
        ):
            if i < start_index:
                continue
            tried += 1
            remaining = total - i - 1
            fb_provider = fb._infer_litellm_provider()
            profile_name = (
                self.fallback_llms[i] if i < len(self.fallback_llms) else None
            )
            logger.warning(
                "[Fallback Strategy] Primary LLM (%s) failed with %s; "
                "trying fallback %d/%d (%s, provider=%s); %d fallback(s) remaining",
                primary_model,
                primary_error_type,
                i + 1,
                total,
                fb.model,
                fb_provider or "unknown",
                remaining,
            )
            try:
                fallback = self.prepare_fallback(fb, primary)
                metrics_before = (
                    fallback.metrics.deep_copy() if primary is None else None
                )
                result = call_fn(fallback)
                if metrics_before is not None:
                    primary_metrics.merge(fallback.metrics.diff(metrics_before))
                logger.info(
                    "[Fallback Strategy] Fallback %d/%d (%s, provider=%s) succeeded",
                    i + 1,
                    total,
                    fb.model,
                    fb_provider or "unknown",
                )
                pinned_for_session = False
                if (
                    self.mode == "sticky_session"
                    and session_state is not None
                    and profile_name
                ):
                    session_state.pin(usage_id, profile_name)
                    pinned_for_session = True
                _emit_fallback_event(
                    on_event,
                    usage_id=usage_id,
                    primary_model=primary_model,
                    primary_provider=primary_provider,
                    fallback_model=fb.model,
                    fallback_provider=fb_provider,
                    fallback_profile=profile_name,
                    attempt=i + 1,
                    total_fallbacks=total,
                    outcome="succeeded",
                    primary_error_type=primary_error_type,
                    error_type=None,
                    pinned_for_session=pinned_for_session,
                )
                return result
            except Exception as fb_error:
                fb_error_type = type(fb_error).__name__
                _emit_fallback_event(
                    on_event,
                    usage_id=usage_id,
                    primary_model=primary_model,
                    primary_provider=primary_provider,
                    fallback_model=fb.model,
                    fallback_provider=fb_provider,
                    fallback_profile=profile_name,
                    attempt=i + 1,
                    total_fallbacks=total,
                    outcome="failed",
                    primary_error_type=primary_error_type,
                    error_type=fb_error_type,
                )
                # A deterministic error from a fallback (including a budget
                # denial) is not something another model should hide.
                if not self.should_fallback(fb_error):
                    logger.warning(
                        "[Fallback Strategy] Fallback %d/%d (%s, provider=%s) "
                        "failed with non-retryable %s; stopping fallback chain",
                        i + 1,
                        total,
                        fb.model,
                        fb_provider or "unknown",
                        fb_error_type,
                    )
                    raise
                logger.warning(
                    "[Fallback Strategy] Fallback %d/%d (%s, provider=%s) "
                    "failed with %s; trying next",
                    i + 1,
                    total,
                    fb.model,
                    fb_provider or "unknown",
                    fb_error_type,
                )
                continue

        if total > 0:
            logger.error(
                "[Fallback Strategy] All %d configured fallback(s) exhausted "
                "after %d attempt(s); re-raising primary error",
                total,
                tried,
            )
            _emit_fallback_event(
                on_event,
                usage_id=usage_id,
                primary_model=primary_model,
                primary_provider=primary_provider,
                fallback_model=None,
                fallback_provider=None,
                fallback_profile=None,
                attempt=tried,
                total_fallbacks=total,
                outcome="exhausted",
                primary_error_type=primary_error_type,
                error_type=primary_error_type,
            )
        return None

    def _fallback_store(
        self,
        *,
        cipher: Cipher | None = None,
        profile_store: LLMProfileStore | None = None,
    ) -> LLMProfileStore:
        if self.profile_store_dir is not None:
            return LLMProfileStore(self.profile_store_dir, cipher=cipher)
        # Prefer the store the primary profile was loaded from, then the
        # calling conversation's store. The cipher stays bound when the caller
        # supplied none, matching the primary profile's decryption context.
        store = _bound_profile_store(self) or profile_store
        if store is not None:
            return store.with_cipher(cipher) if cipher is not None else store
        return LLMProfileStore(None, cipher=cipher)

    def _iter_fallbacks(
        self,
        cipher: Cipher | None = None,
        *,
        profile_store: LLMProfileStore | None = None,
    ) -> Generator[Any]:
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
        store = self._fallback_store(cipher=cipher, profile_store=profile_store)
        for name in remaining_names:
            try:
                fb = store.load(name)
                resolved.append(fb)
                yield fb
            except (FileNotFoundError, ValueError) as exc:
                logger.error(
                    "[Fallback Strategy] Failed to load fallback profile %r (%s)",
                    name,
                    type(exc).__name__,
                )


# Runtime binding from a loaded profile's fallback strategy to the profile
# store that loaded it. Kept outside the model so it never changes serialized
# configuration or equality, while still letting a standalone
# ``store.load(name).completion(...)`` resolve fallbacks from the same store.
_BOUND_PROFILE_STORES: dict[
    int, tuple[weakref.ReferenceType[FallbackStrategy], LLMProfileStore]
] = {}
_BOUND_PROFILE_STORES_LOCK = threading.Lock()


def bind_fallback_profile_store(
    strategy: FallbackStrategy, store: LLMProfileStore
) -> None:
    """Bind ``strategy`` to the profile store that loaded its primary LLM."""
    with _BOUND_PROFILE_STORES_LOCK:
        if len(_BOUND_PROFILE_STORES) >= 256:
            stale = [
                key
                for key, (ref, _store) in _BOUND_PROFILE_STORES.items()
                if ref() is None
            ]
            for key in stale:
                _BOUND_PROFILE_STORES.pop(key, None)
        try:
            _BOUND_PROFILE_STORES[id(strategy)] = (weakref.ref(strategy), store)
        except TypeError:
            # A subclass that cannot be weak-referenced simply relies on the
            # explicit/profile-store-dir/default resolution paths.
            pass


def _bound_profile_store(strategy: FallbackStrategy) -> LLMProfileStore | None:
    with _BOUND_PROFILE_STORES_LOCK:
        entry = _BOUND_PROFILE_STORES.get(id(strategy))
        if entry is None:
            return None
        ref, store = entry
        if ref() is strategy:
            return store
        _BOUND_PROFILE_STORES.pop(id(strategy), None)
        return None


def _emit_fallback_event(
    callback: Callable[[Any], None] | None,
    **fields: Any,
) -> None:
    if callback is None:
        return
    try:
        from openhands.sdk.event.llm_fallback import LLMFallbackEvent

        callback(LLMFallbackEvent(**fields))
    except Exception:
        logger.warning("Failed to emit LLM fallback event", exc_info=True)
