from __future__ import annotations

from collections.abc import Collection
from typing import Final

from litellm.exceptions import (
    APIConnectionError,
    APIError,
    AuthenticationError,
    BadRequestError,
    BudgetExceededError,
    ContentPolicyViolationError,
    ContextWindowExceededError,
    InternalServerError,
    OpenAIError,
    PermissionDeniedError,
)
from openai import APIError as OpenAIAPIError, RateLimitError as OpenAIRateLimitError

from .types import (
    LLMContextWindowExceedError,
    LLMMalformedConversationHistoryError,
    LLMRateLimitError,
)


# Minimal, provider-agnostic context-window detection
LONG_PROMPT_PATTERNS: Final[list[str]] = [
    "contextwindowexceedederror",
    "prompt is too long",
    "input length and `max_tokens` exceed context limit",
    "please reduce the length of",
    "exceeds the available context size",
    "context length exceeded",
    "input exceeds the context window",
    "context window exceeds limit",  # Minimax provider
]

# These indicate malformed tool-use/tool-result history being sent to the
# provider. They are tracked separately from true context-window errors so the
# logs and agent control flow can preserve that distinction while still routing
# into condensation-based recovery.
MALFORMED_HISTORY_PATTERNS: Final[list[str]] = [
    "tool_use ids were found without `tool_result` blocks immediately after",
    # Anthropic backtick variant
    "`tool_use` ids were found without `tool_result` blocks immediately after",
    (
        "each `tool_use` block must have a corresponding `tool_result` block "
        "in the next message"
    ),
    "each tool_use must have a single result",
    "found multiple `tool_result` blocks with id:",
    "unexpected `tool_use_id` found in `tool_result` blocks",
    (
        "each `tool_result` block must have a corresponding `tool_use` block "
        "in the previous message"
    ),
    # Moonshot / Kimi variant
    "must be followed by tool messages responding to each 'tool_call_id'",
    # OpenAI-compatible (OpenAI, DeepSeek): a tool result with no matching
    # tool call before it (unmatched, duplicate id, or out-of-order results).
    (
        "messages with role 'tool' must be a response to a preceding message "
        "with 'tool_calls'"
    ),
    # OpenAI-compatible providers may reject replayed assistant tool calls whose
    # arguments are not valid JSON.
    "failed to parse tool call arguments as json",
]

# Vertex AI (Gemini) rejects context-caching requests when the cached content
# is below the provider's minimum token threshold (currently 4096 tokens).
# Example error: "The cached content is of 1171 tokens. The minimum token
# count to start caching is 4096." — the `.lower()` comparison handles case
# variation across providers but won't match reworded messages; update this
# pattern if the API phrasing changes.
PROMPT_CACHE_TOO_SMALL_PATTERNS: Final[list[str]] = [
    "minimum token count to start caching",
]

# Deterministic "you have exhausted your allowance" outcomes. Unlike a transient
# 429, these will NOT recover by retrying until the limit resets or is raised,
# so retrying only burns backoff time. Callers (e.g. the LLM retry loop) use
# this to skip retries; budget denials also stop model fallback.
QUOTA_EXHAUSTION_PATTERNS: Final[list[str]] = [
    "usage_limit_reached",
    "insufficient_quota",
]

AUTH_PATTERNS: Final[list[str]] = [
    "invalid api key",
    "unauthorized",
    "missing api key",
    "invalid authentication",
    "access denied",
]

CONTENT_POLICY_PATTERNS: Final[list[str]] = [
    "content_policy",
    "content filtering policy",
    "output blocked by content filtering",
]

# An intermediary in front of the provider (reverse proxy, Cloudflare, a local
# aggregator) answers blocked requests with an HTML page instead of the
# provider's JSON. Page wording such as "Access denied" is about the gateway,
# not about the configured credential.
HTML_BODY_PATTERNS: Final[list[str]] = [
    "<!doctype html",
    "<html",
    "cloudflare",
    "attention required",
]


def is_context_window_exceeded(exception: Exception) -> bool:
    if isinstance(exception, (ContextWindowExceededError, LLMContextWindowExceedError)):
        return True

    # Check for litellm/openai exception types that may contain context window errors.
    # APIConnectionError can wrap provider-specific errors (e.g., Minimax) that include
    # context window messages in their error text.
    if not isinstance(
        exception,
        (BadRequestError, OpenAIError, APIConnectionError, InternalServerError),
    ):
        return False

    s = str(exception).lower()
    return any(p in s for p in LONG_PROMPT_PATTERNS)


def looks_like_malformed_conversation_history_error(exception: Exception) -> bool:
    if isinstance(exception, LLMMalformedConversationHistoryError):
        return True

    if not isinstance(
        exception,
        (BadRequestError, OpenAIError, APIConnectionError, InternalServerError),
    ):
        return False

    s = str(exception).lower()
    return any(p in s for p in MALFORMED_HISTORY_PATTERNS)


def is_prompt_cache_too_small(exception: Exception) -> bool:
    """Return True if the error indicates the prompt cache content is too small.

    Vertex AI (Gemini) requires a minimum number of tokens (currently 4096)
    to create a context cache. When the cached content is below this threshold,
    the API returns a 400 error. The SDK should detect this and retry without
    prompt caching markers.
    """
    if not isinstance(exception, (BadRequestError, OpenAIError)):
        return False
    s = str(exception).lower()
    return any(p in s for p in PROMPT_CACHE_TOO_SMALL_PATTERNS)


def _has_rate_limit_code(exception: BaseException, codes: Collection[str]) -> bool:
    if not isinstance(exception, (OpenAIRateLimitError, LLMRateLimitError)):
        return False
    # LiteLLM can replace the outer code/body while preserving the provider
    # exception as context; SDK mapping preserves LiteLLM as the explicit cause.
    current: BaseException | None = exception
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, OpenAIAPIError) and (
            current.code in codes or current.type in codes
        ):
            return True
        current = current.__cause__ or (
            None if current.__suppress_context__ else current.__context__
        )
    return False


def is_budget_exceeded_error(exception: BaseException) -> bool:
    """Recognize explicit budget denials before or after SDK error mapping."""
    if isinstance(exception, BudgetExceededError):
        return True
    if not isinstance(exception, (OpenAIRateLimitError, LLMRateLimitError)):
        return False
    message = str(exception).lower()
    return (
        _has_rate_limit_code(exception, ("budget_exceeded",))
        or "budget_exceeded" in message
        or "budget has been exceeded" in message
    )


def is_quota_exhaustion_error(exception: BaseException) -> bool:
    """Identify exhausted allowances that require a reset or limit increase."""
    s = str(exception).lower()
    return (
        is_budget_exceeded_error(exception)
        or _has_rate_limit_code(exception, QUOTA_EXHAUSTION_PATTERNS)
        or any(p in s for p in QUOTA_EXHAUSTION_PATTERNS)
    )


def _http_status(exception: BaseException) -> int | None:
    status = getattr(exception, "status_code", None)
    return status if isinstance(status, int) else None


def _error_text(exception: BaseException) -> str:
    """The exception message plus any response body it carries, lowercased.

    LiteLLM puts a non-JSON body into the exception message verbatim, but
    wrapping providers sometimes keep it only on the response, so read both.
    """
    parts = [str(exception)]
    response = getattr(exception, "response", None)
    if response is not None:
        try:
            body = response.text
        except Exception:
            # An unread or streaming response has no text to inspect.
            body = None
        if isinstance(body, str):
            parts.append(body)
    return "\n".join(parts).lower()


def is_html_error_body(exception: BaseException) -> bool:
    """True when the endpoint answered with HTML instead of provider JSON."""
    text = _error_text(exception)
    return any(p in text for p in HTML_BODY_PATTERNS)


def looks_like_auth_error(exception: Exception) -> bool:
    # An explicit 401 is authoritative: a credential rejection is still one
    # when the provider renders the body as HTML.
    if isinstance(exception, AuthenticationError) or _http_status(exception) == 401:
        return True
    # HTML from an intermediary is a gateway response, not a verdict on the
    # credential, even when the status is 403 or the page says "Access denied".
    if is_html_error_body(exception):
        return False
    # Trust the typed exception when the provider/LiteLLM raised an explicit
    # 403 — its message text may not contain the heuristic patterns below.
    if isinstance(exception, PermissionDeniedError):
        return True
    if not isinstance(exception, (BadRequestError, OpenAIError)):
        return False
    s = str(exception).lower()
    if any(p in s for p in AUTH_PATTERNS):
        return True
    # Some providers include explicit status codes in message text
    for code in ("status 401", "status 403"):
        if code in s:
            return True
    return False


def is_content_policy_violation(exception: Exception) -> bool:
    if isinstance(exception, ContentPolicyViolationError):
        return True
    if not isinstance(exception, (BadRequestError, OpenAIError)):
        return False
    s = str(exception).lower()
    return any(p in s for p in CONTENT_POLICY_PATTERNS)


def is_transient_http_error(exception: BaseException) -> bool:
    """Match provider HTTP failures eligible for retry and model fallback."""
    if not isinstance(exception, APIError):
        return False
    status = exception.status_code
    if status in (408, 409, 429) or (isinstance(status, int) and 500 <= status < 600):
        return True
    # LiteLLM wraps invalid provider HTTP bodies as APIError even for HTTP 200.
    message = str(exception)
    return (
        isinstance(status, int)
        and 200 <= status < 300
        and "Unable to get json response - " in message
        and "Original Response:" in message
    )
