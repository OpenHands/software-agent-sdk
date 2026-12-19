from __future__ import annotations

from typing import Final, Protocol, runtime_checkable

from litellm.exceptions import (
    APIConnectionError,
    BadRequestError,
    InternalServerError,
    ModelNotMappedError,
    RateLimitError,
    ServiceUnavailableError,
    Timeout as LiteLLMTimeout,
)
from openai import (
    APIConnectionError as OpenAIAPIConnectionError,
    APITimeoutError as OpenAIAPITimeoutError,
    NotFoundError as OpenAINotFoundError,
    OpenAIError as OpenAISDKError,
    PermissionDeniedError as OpenAIPermissionDeniedError,
)

from .classifier import (
    is_content_policy_violation,
    is_context_window_exceeded,
    looks_like_auth_error,
    looks_like_malformed_conversation_history_error,
)
from .types import (
    LLMAuthenticationError,
    LLMBadRequestError,
    LLMContentPolicyViolationError,
    LLMContextWindowExceedError,
    LLMError,
    LLMMalformedConversationHistoryError,
    LLMNotFoundError,
    LLMProviderError,
    LLMRateLimitError,
    LLMServiceUnavailableError,
    LLMTimeoutError,
)


_AUTH_ERROR_MESSAGE: Final[str] = (
    "Authentication with the LLM provider failed. Check your API key or credentials."
)
_PERMISSION_DENIED_MESSAGE: Final[str] = (
    "Access to the model was denied. Check your credentials and model permissions."
)
_RATE_LIMIT_MESSAGE: Final[str] = (
    "The LLM provider rate limit was exceeded. Please wait and try again later."
)
_TIMEOUT_MESSAGE: Final[str] = "The LLM request timed out. Please try again later."
_SERVICE_UNAVAILABLE_MESSAGE: Final[str] = (
    "The LLM service is temporarily unavailable. Please try again later."
)
_BAD_REQUEST_MESSAGE: Final[str] = (
    "The LLM provider rejected the request. Check your model and request configuration."
)


@runtime_checkable
class _HasStatusCode(Protocol):
    @property
    def status_code(self) -> object: ...


def _is_provider_exception(exception: Exception) -> bool:
    if isinstance(exception, OpenAISDKError):
        return True
    return any(
        cls.__module__ == "litellm" or cls.__module__.startswith("litellm.")
        for cls in type(exception).__mro__
    )


def _extract_status_code(exception: Exception) -> int | None:
    if isinstance(exception, _HasStatusCode):
        status = exception.status_code
        if isinstance(status, int) and not isinstance(status, bool):
            return status
    return None


def _map_provider_status(status: int) -> LLMError:
    if status == 401:
        return LLMAuthenticationError(_AUTH_ERROR_MESSAGE)
    if status == 403:
        return LLMAuthenticationError(_PERMISSION_DENIED_MESSAGE)
    if status == 404:
        return LLMNotFoundError()
    if status in (408, 504):
        return LLMTimeoutError(_TIMEOUT_MESSAGE)
    if status == 429:
        return LLMRateLimitError(_RATE_LIMIT_MESSAGE)
    if 400 <= status < 500:
        return LLMBadRequestError(_BAD_REQUEST_MESSAGE)
    if 500 <= status < 600:
        return LLMServiceUnavailableError(_SERVICE_UNAVAILABLE_MESSAGE)
    return LLMProviderError()


def map_provider_exception(exception: Exception) -> Exception:
    """
    Map provider/LiteLLM exceptions to SDK-typed exceptions.

    Returns original exception if it is not a recognized provider error.
    """
    if isinstance(exception, LLMError):
        return exception

    # Context window exceeded first (highest priority among normal retries)
    if is_context_window_exceeded(exception):
        return LLMContextWindowExceedError(str(exception))

    # Malformed prompt history is distinct from context-window exhaustion even
    # though the recovery path still uses condensation.
    if looks_like_malformed_conversation_history_error(exception):
        return LLMMalformedConversationHistoryError(str(exception))

    # Permission-denied (403) maps to authentication with an actionable,
    # sanitized message rather than exposing raw provider payloads.
    if isinstance(exception, OpenAIPermissionDeniedError) or (
        _is_provider_exception(exception) and _extract_status_code(exception) == 403
    ):
        return LLMAuthenticationError(_PERMISSION_DENIED_MESSAGE)

    # Auth-like errors often appear as BadRequest/OpenAIError with specific text
    if looks_like_auth_error(exception):
        return LLMAuthenticationError(str(exception))

    if isinstance(exception, RateLimitError):
        return LLMRateLimitError(str(exception))

    if isinstance(exception, LiteLLMTimeout):
        return LLMTimeoutError(str(exception))

    if isinstance(exception, OpenAIAPITimeoutError):
        return LLMTimeoutError(_TIMEOUT_MESSAGE)

    # Connectivity and service-side availability issues → service unavailable
    if isinstance(
        exception, (APIConnectionError, ServiceUnavailableError, InternalServerError)
    ):
        return LLMServiceUnavailableError(str(exception))

    if isinstance(exception, OpenAIAPIConnectionError):
        return LLMServiceUnavailableError(_SERVICE_UNAVAILABLE_MESSAGE)

    # Content-policy blocks are deterministic 4xx; distinguish them from generic
    # bad requests so the agent can recover softly instead of hard-erroring.
    if is_content_policy_violation(exception):
        return LLMContentPolicyViolationError(str(exception))

    # Provider not-found errors (HTTP 404 or unmapped model) → LLMNotFoundError
    if isinstance(exception, (OpenAINotFoundError, ModelNotMappedError)):
        return LLMNotFoundError()

    # Generic client-side 4xx errors
    if isinstance(exception, BadRequestError):
        # Temporary SGLang fallback until the LiteLLM fix ships and is verified:
        # https://github.com/BerriAI/litellm/pull/48837 (issue #48836).
        # Remove this branch once our LiteLLM dependency includes that fix.
        if "Requested token count exceeds the model's maximum context length" in str(
            exception
        ):
            return LLMContextWindowExceedError(str(exception))
        # Preserve status-based classification when a provider wraps a non-400
        # status (e.g., 401 or 404) inside BadRequestError.
        status = _extract_status_code(exception)
        if status in (401, 404):
            return _map_provider_status(status)
        return LLMBadRequestError(str(exception))

    # Unmapped provider/LiteLLM errors: classify by HTTP status when present,
    # otherwise fall back to LLMProviderError so vendor class names and raw
    # payloads never reach users.
    if _is_provider_exception(exception):
        status = _extract_status_code(exception)
        if status is not None:
            return _map_provider_status(status)
        return LLMProviderError()

    # Non-provider exception: let caller re-raise original
    return exception
