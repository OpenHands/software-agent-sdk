import pytest

from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.event.error_classification import (
    ErrorClassification,
    FailureKind,
    classify_error,
)
from openhands.sdk.event.llm_convertible import AgentErrorEvent


@pytest.mark.parametrize(
    ("code", "detail", "kind"),
    [
        ("OpenAIError", "Incorrect API key provided", "auth"),
        ("APIError", "This request requires more credits", "quota"),
        ("OpenAIError", "Error code: 429", "rate_limit"),
        ("MaxBudgetReached", "", "quota"),
        ("OpenRouterException", "", "transient"),
        (
            "LLMBadRequestError",
            "LLM Provider NOT provided",
            "config",
        ),
        ("LLMTimeoutError", "LLM hard timeout after 300 seconds", "config"),
        ("LLMTimeoutError", "litellm.Timeout: Connection timed out.", "transient"),
        (
            "LLMTimeoutError",
            "litellm.Timeout: APITimeoutError - Request timed out. The model did "
            "not return a complete response within the LLM timeout of 300s "
            "(gave up after 2 attempts, 608s in total).",
            "config",
        ),
        (
            "NoCondensationAvailableException",
            "Streaming requires an on_token callback",
            "internal",
        ),
        (
            "PydanticSerializationError",
            "surrogates not allowed",
            "internal",
        ),
        ("UnexpectedProviderError", "", "unknown"),
        # Run-limit is a known product outcome, not a diagnostic.
        ("MaxIterationsReached", "Agent reached maximum iterations", "agent_action"),
        ("ConversationOwnershipLostError", "", "agent_action"),
        # Context-window errors are recoverable via condensation.
        ("LLMContextWindowExceedError", "", "agent_action"),
        ("LLMMalformedConversationHistoryError", "", "agent_action"),
    ],
)
def test_conversation_error_classifies_sensitive_detail_without_serializing_it(
    code: str, detail: str, kind: str
) -> None:
    event = ConversationErrorEvent(source="environment", code=code, detail=detail)

    assert event.classification is not None
    assert event.classification.kind == kind
    if detail:
        assert detail not in event.classification.model_dump_json()


@pytest.mark.parametrize(
    ("code", "detail", "expected_kind"),
    [
        # Code-based classification must win over incidental detail wording.
        ("KeyError", "'timeout_seconds'", "internal"),
        ("AssertionError", "Tool result not found for call id abc123", "internal"),
        ("TypeError", "connection error during call", "internal"),
        ("AttributeError", "model not found in registry", "internal"),
        # Bare "429" inside a request id must NOT be classified as rate_limit.
        ("HTTPStatusError", "Connection reset for request req_814295af", "transient"),
        # "not found" inside a transient message must not be CONFIG when the
        # code is a known transient wrapper — but for an unknown code, the
        # detail-based "model not found" is CONFIG.
        ("UnexpectedError", "model not found", "config"),
    ],
)
def test_code_based_classification_takes_priority_over_detail(
    code: str, detail: str, expected_kind: str
) -> None:
    assert classify_error(code, detail).kind == expected_kind


def test_agent_error_event_defaults_to_unknown() -> None:
    """Without an explicit classification, AgentErrorEvent is UNKNOWN (diagnostic)."""
    event = AgentErrorEvent(
        error="something went wrong",
        tool_name="bash",
        tool_call_id="call-1",
    )
    assert event.classification is not None
    assert event.classification.kind == FailureKind.UNKNOWN
    assert event.classification.retryable is False


def test_agent_error_event_preserves_explicit_classification() -> None:
    """An explicitly-provided classification is not overwritten by the validator."""
    explicit = ErrorClassification(
        kind=FailureKind.AGENT_ACTION, retryable=True, user_action="retry"
    )
    event = AgentErrorEvent(
        error="validation failed",
        tool_name="bash",
        tool_call_id="call-1",
        classification=explicit,
    )
    assert event.classification is explicit


# A Cloudflare block page: HTTP 403 with an HTML body instead of provider JSON.
CLOUDFLARE_BLOCK_PAGE = (
    '<!DOCTYPE html>\n<html lang="en">\n<head>\n'
    "<title>Attention Required! | Cloudflare</title>\n</head>\n<body>\n"
    "<h1>Sorry, you have been blocked</h1>\n"
    "<p>You are unable to access apinex.bond</p>\n"
    "<p>Access denied</p>\n"
    "<p>Unauthorized</p>\n"
    "</body>\n</html>"
)


@pytest.mark.parametrize("code", ["PermissionDeniedError", "APIError", "OpenAIError"])
def test_html_block_page_detail_is_transient_not_auth(code: str) -> None:
    """#20948: gateway HTML is retried, and never sends users to key settings."""
    event = ConversationErrorEvent(
        source="environment", code=code, detail=CLOUDFLARE_BLOCK_PAGE
    )

    classification = event.model_dump(mode="json")["classification"]
    assert classification["kind"] == "transient"
    assert classification["retryable"] is True
    assert classification["user_action"] == "retry"


def test_genuine_auth_code_still_wins_over_html_detail() -> None:
    """A real 401 keeps its auth classification, whatever the body looks like."""
    event = ConversationErrorEvent(
        source="environment",
        code="LLMAuthenticationError",
        detail=CLOUDFLARE_BLOCK_PAGE,
    )

    classification = event.model_dump(mode="json")["classification"]
    assert classification["kind"] == "auth"
    assert classification["retryable"] is False
    assert classification["user_action"] == "settings"


def test_exhausted_llm_timeout_points_to_settings_not_retry():
    """#6249: retrying a call that used the whole LLM timeout repeats it."""
    event = ConversationErrorEvent(
        source="environment",
        code="LLMTimeoutError",
        detail="litellm.Timeout: LLM hard timeout after 300 seconds",
    )

    classification = event.model_dump(mode="json")["classification"]
    assert classification["kind"] == "config"
    assert classification["retryable"] is False
    assert classification["user_action"] == "settings"
    assert classify_error(
        "LLMTimeoutError", "litellm.Timeout: Request timed out."
    ) == ErrorClassification(
        kind=FailureKind.TRANSIENT, retryable=True, user_action="retry"
    )
