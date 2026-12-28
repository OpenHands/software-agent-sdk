import httpx
import pytest
from litellm.exceptions import (
    AuthenticationError,
    BadRequestError,
    ContentPolicyViolationError,
    InternalServerError,
    PermissionDeniedError,
)

from openhands.sdk import LLM
from openhands.sdk.llm.exceptions import (
    LLMAuthenticationError,
    LLMBadRequestError,
    LLMContentPolicyViolationError,
    LLMContextWindowExceedError,
    LLMMalformedConversationHistoryError,
    LLMServiceUnavailableError,
    map_provider_exception,
)


MODEL = "test-model"
PROVIDER = "test-provider"

# A Cloudflare block page: HTTP 403 with an HTML body instead of provider JSON.
CLOUDFLARE_BLOCK_PAGE = (
    '<!DOCTYPE html>\n<html lang="en">\n<head>\n'
    "<title>Attention Required! | Cloudflare</title>\n</head>\n<body>\n"
    "<h1>Sorry, you have been blocked</h1>\n"
    "<p>You are unable to access apinex.bond</p>\n"
    "<p>Access denied</p>\n"
    "</body>\n</html>"
)

GATEWAY_REQUEST = httpx.Request("POST", "http://127.0.0.1:31415/v1/chat/completions")


def test_map_auth_error_from_bad_request():
    e = BadRequestError("Invalid API key provided", MODEL, PROVIDER)
    mapped = map_provider_exception(e)
    assert isinstance(mapped, LLMAuthenticationError)


def test_map_auth_error_from_openai_error():
    # OpenAIError has odd behavior; create a BadRequestError that wraps an
    # auth-like message instead, as providers commonly route auth issues
    # through BadRequestError in LiteLLM
    e = BadRequestError("status 401 Unauthorized: missing API key", MODEL, PROVIDER)
    mapped = map_provider_exception(e)
    assert isinstance(mapped, LLMAuthenticationError)


def test_map_typed_authentication_error_without_pattern_match():
    # Typed 401 from litellm whose message text doesn't contain any of the
    # auth heuristic patterns — should still map via the isinstance check.
    e = AuthenticationError("Bearer token expired", PROVIDER, MODEL)
    mapped = map_provider_exception(e)
    assert isinstance(mapped, LLMAuthenticationError)


def test_map_typed_permission_denied_error():
    response = httpx.Response(
        status_code=403,
        request=httpx.Request("POST", "https://example.test"),
    )
    e = PermissionDeniedError("Region not allowed", PROVIDER, MODEL, response)
    mapped = map_provider_exception(e)
    assert isinstance(mapped, LLMAuthenticationError)


def test_map_html_block_page_is_upstream_failure_not_auth():
    """#20948: a Cloudflare 403 page must not become an API-key verdict."""
    response = httpx.Response(
        status_code=403,
        headers={"content-type": "text/html; charset=UTF-8"},
        text=CLOUDFLARE_BLOCK_PAGE,
        request=GATEWAY_REQUEST,
    )
    e = PermissionDeniedError(CLOUDFLARE_BLOCK_PAGE, PROVIDER, MODEL, response)
    mapped = map_provider_exception(e)

    assert isinstance(mapped, LLMServiceUnavailableError)
    assert not isinstance(mapped, LLMAuthenticationError)
    # The upstream's own words are what the user needs to see.
    assert "Cloudflare" in str(mapped)
    assert "blocked" in str(mapped)


def test_map_html_block_page_from_bad_request_is_upstream_failure():
    # A flattened 400 whose HTML body contains auth-looking wording.
    response = httpx.Response(
        status_code=403,
        headers={"content-type": "text/html"},
        text=CLOUDFLARE_BLOCK_PAGE,
        request=GATEWAY_REQUEST,
    )
    e = BadRequestError(
        f"OpenAIException - {CLOUDFLARE_BLOCK_PAGE}",
        PROVIDER,
        MODEL,
        response=response,
    )
    mapped = map_provider_exception(e)

    assert isinstance(mapped, LLMServiceUnavailableError)
    assert not isinstance(mapped, LLMAuthenticationError)


def test_map_html_block_page_detail_is_truncated():
    body = CLOUDFLARE_BLOCK_PAGE.replace("</body>", f"<p>{'x' * 5000}</p></body>")
    e = PermissionDeniedError(
        body,
        PROVIDER,
        MODEL,
        httpx.Response(
            status_code=403,
            headers={"content-type": "text/html"},
            text=body,
            request=GATEWAY_REQUEST,
        ),
    )
    mapped = map_provider_exception(e)

    assert isinstance(mapped, LLMServiceUnavailableError)
    assert len(str(mapped)) < 1200
    assert str(mapped).endswith("(truncated)")
    assert "Cloudflare" in str(mapped)


def test_handle_error_reports_html_block_page_as_upstream_failure():
    """The LLM error path maps the block page before the UI sees a code."""
    error = PermissionDeniedError(
        CLOUDFLARE_BLOCK_PAGE,
        "openai",
        "auto",
        httpx.Response(
            status_code=403,
            headers={"content-type": "text/html"},
            text=CLOUDFLARE_BLOCK_PAGE,
            request=GATEWAY_REQUEST,
        ),
    )
    llm = LLM(model="openai/auto", api_key="test-key", num_retries=0)

    with pytest.raises(LLMServiceUnavailableError) as caught:
        try:
            raise error
        except PermissionDeniedError as original:
            llm._handle_error(original, lambda _llm: pytest.fail("No fallback"))

    assert caught.value.__cause__ is error


def test_map_html_body_with_401_is_still_an_auth_error():
    e = AuthenticationError(
        CLOUDFLARE_BLOCK_PAGE,
        PROVIDER,
        MODEL,
        httpx.Response(
            status_code=401,
            headers={"content-type": "text/html"},
            text=CLOUDFLARE_BLOCK_PAGE,
            request=GATEWAY_REQUEST,
        ),
    )
    mapped = map_provider_exception(e)
    assert isinstance(mapped, LLMAuthenticationError)


def test_map_malformed_tool_history_bad_request():
    e = BadRequestError(
        (
            'AnthropicException - {"type":"error","error":{"type":'
            '"invalid_request_error","message":"messages.134: `tool_use` '
            "ids were found without `tool_result` blocks immediately after: "
            "toolu_01Aye4s5HrR2uXwXFYgtQi4H. Each `tool_use` block must have "
            'a corresponding `tool_result` block in the next message."}}'
        ),
        MODEL,
        PROVIDER,
    )
    mapped = map_provider_exception(e)
    assert isinstance(mapped, LLMMalformedConversationHistoryError)


def test_map_openai_tool_argument_parse_internal_server_error():
    e = InternalServerError(
        (
            "OpenAIException - Failed to parse tool call arguments as JSON: "
            "invalid string: missing closing quote"
        ),
        PROVIDER,
        MODEL,
    )
    mapped = map_provider_exception(e)
    assert isinstance(mapped, LLMMalformedConversationHistoryError)


def test_map_typed_content_policy_violation():
    e = ContentPolicyViolationError(
        "Output blocked by content filtering policy", MODEL, PROVIDER
    )
    mapped = map_provider_exception(e)
    assert isinstance(mapped, LLMContentPolicyViolationError)
    # Subtype of LLMBadRequestError keeps back-compat for existing handlers.
    assert isinstance(mapped, LLMBadRequestError)


def test_map_content_policy_violation_text_fallback():
    # Proxied/aliased providers may flatten the typed class to a plain 400.
    e = BadRequestError(
        "AnthropicException - Output blocked by content filtering policy",
        MODEL,
        PROVIDER,
    )
    mapped = map_provider_exception(e)
    assert isinstance(mapped, LLMContentPolicyViolationError)


def test_map_generic_bad_request():
    e = BadRequestError("Some client-side error not related to auth", MODEL, PROVIDER)
    mapped = map_provider_exception(e)
    assert isinstance(mapped, LLMBadRequestError)
    # A generic 400 must NOT be misclassified as content-policy.
    assert not isinstance(mapped, LLMContentPolicyViolationError)


def test_passthrough_unknown_exception():
    class MyCustom(Exception):
        pass

    e = MyCustom("random")
    mapped = map_provider_exception(e)
    assert mapped is e


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (
            "Requested token count exceeds the model's maximum context length "
            "of 131066 tokens. You requested a total of 140000 tokens.",
            LLMContextWindowExceedError,
        ),
        ("Invalid request: unsupported parameter", LLMBadRequestError),
        ("Requested token count is invalid", LLMBadRequestError),
    ],
)
async def test_sglang_context_error_mapping_preserves_cause(
    asynchronous: bool, message: str, expected: type[Exception]
):
    response = httpx.Response(
        400,
        request=httpx.Request("POST", "http://localhost/v1/chat/completions"),
        headers={"x-request-id": "sglang-request"},
        json={"error": {"message": message}},
    )
    error = BadRequestError(message, MODEL, "openai", response=response)
    assert type(map_provider_exception(error)) is expected
    llm = LLM(model="openai/test-model", api_key="test-key", num_retries=0)

    def unexpected_fallback(_llm: LLM):
        pytest.fail("No fallback configured")

    with pytest.raises(expected) as caught:
        try:
            raise error
        except BadRequestError as original:
            if asynchronous:
                await llm._ahandle_error(original, unexpected_fallback)
            else:
                llm._handle_error(original, unexpected_fallback)
    assert type(caught.value) is expected
    assert str(caught.value) == str(error)
    assert caught.value.__cause__ is error
    assert error.response is response
    assert error.status_code == 400
    assert error.model == MODEL
    assert error.llm_provider == "openai"
    assert error.response.headers["x-request-id"] == "sglang-request"


def test_sglang_wording_does_not_map_unrelated_exception_type():
    error = ValueError(
        "Requested token count exceeds the model's maximum context length"
    )
    assert map_provider_exception(error) is error
