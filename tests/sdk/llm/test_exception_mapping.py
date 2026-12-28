import httpx
import pytest
from litellm.exceptions import (
    APIError,
    AuthenticationError,
    BadGatewayError,
    BadRequestError,
    ContentPolicyViolationError,
    InternalServerError,
    ModelNotMappedError,
    NotFoundError,
    OpenAIError as LiteLLMOpenAIError,
    PermissionDeniedError,
    UnprocessableEntityError,
)
from litellm.llms.anthropic.common_utils import AnthropicError
from openai import (
    APIConnectionError as OpenAIAPIConnectionError,
    APITimeoutError as OpenAIAPITimeoutError,
    NotFoundError as OpenAINotFoundError,
    OpenAIError as OpenAISDKError,
    PermissionDeniedError as OpenAIPermissionDeniedError,
)

from openhands.sdk import LLM
from openhands.sdk.llm.exceptions import (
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
    map_provider_exception,
)


MODEL = "test-model"
PROVIDER = "test-provider"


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
    e = PermissionDeniedError(
        "Region not allowed; sk-secret", PROVIDER, MODEL, response
    )
    mapped = map_provider_exception(e)
    assert isinstance(mapped, LLMAuthenticationError)
    assert "Region not allowed" not in str(mapped)
    assert "sk-secret" not in str(mapped)
    assert "credentials" in str(mapped).lower()
    assert "permissions" in str(mapped).lower()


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


def _http_request() -> httpx.Request:
    return httpx.Request("POST", "https://example.test/v1/chat/completions")


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(
            NotFoundError(
                "The model `missing-model` does not exist; sk-secret",
                MODEL,
                PROVIDER,
            ),
            id="litellm_not_found",
        ),
        pytest.param(
            OpenAINotFoundError(
                "The model `missing-model` does not exist; sk-secret",
                response=httpx.Response(404, request=_http_request()),
                body=None,
            ),
            id="openai_not_found",
        ),
        pytest.param(
            APIError(
                status_code=404,
                message="model not found: sk-secret",
                llm_provider=PROVIDER,
                model=MODEL,
            ),
            id="api_error_404",
        ),
        pytest.param(
            BadRequestError(
                "model not found: sk-secret",
                MODEL,
                PROVIDER,
                response=httpx.Response(404, request=_http_request()),
            ),
            id="bad_request_status_404",
        ),
        pytest.param(
            AnthropicError(status_code=404, message="missing model sk-secret"),
            id="base_llm_exception_404",
        ),
        pytest.param(
            ModelNotMappedError("unmapped model sk-secret"),
            id="model_not_mapped",
        ),
    ],
)
def test_map_not_found_errors_to_llm_not_found_error(error: Exception):
    mapped = map_provider_exception(error)
    assert type(mapped) is LLMNotFoundError
    assert isinstance(mapped, LLMBadRequestError)
    assert "not found" in str(mapped).lower()
    assert "configuration" in str(mapped).lower()
    assert "sk-secret" not in str(mapped)
    assert map_provider_exception(mapped) is mapped


@pytest.mark.parametrize(
    ("error", "expected_type", "action_hint"),
    [
        pytest.param(
            APIError(401, "invalid key sk-secret", PROVIDER, MODEL),
            LLMAuthenticationError,
            "credentials",
            id="api_error_401",
        ),
        pytest.param(
            BadRequestError(
                "invalid key sk-secret",
                MODEL,
                PROVIDER,
                response=httpx.Response(401, request=_http_request()),
            ),
            LLMAuthenticationError,
            "credentials",
            id="bad_request_status_401",
        ),
        pytest.param(
            APIError(403, "forbidden key sk-secret", PROVIDER, MODEL),
            LLMAuthenticationError,
            "permissions",
            id="api_error_403",
        ),
        pytest.param(
            OpenAIPermissionDeniedError(
                "forbidden key sk-secret",
                response=httpx.Response(403, request=_http_request()),
                body=None,
            ),
            LLMAuthenticationError,
            "permissions",
            id="openai_permission_denied",
        ),
        pytest.param(
            APIError(408, "request timeout sk-secret", PROVIDER, MODEL),
            LLMTimeoutError,
            "try again",
            id="api_error_408",
        ),
        pytest.param(
            APIError(504, "gateway timeout sk-secret", PROVIDER, MODEL),
            LLMTimeoutError,
            "try again",
            id="api_error_504",
        ),
        pytest.param(
            OpenAIAPITimeoutError(request=_http_request()),
            LLMTimeoutError,
            "try again",
            id="openai_timeout",
        ),
        pytest.param(
            APIError(429, "too many requests sk-secret", PROVIDER, MODEL),
            LLMRateLimitError,
            "try again",
            id="api_error_429",
        ),
        pytest.param(
            APIError(402, "payment required sk-secret", PROVIDER, MODEL),
            LLMBadRequestError,
            "configuration",
            id="api_error_402",
        ),
        pytest.param(
            APIError(418, "raw provider teapot sk-secret", PROVIDER, MODEL),
            LLMBadRequestError,
            "configuration",
            id="api_error_418",
        ),
        pytest.param(
            UnprocessableEntityError(
                "unprocessable sk-secret",
                MODEL,
                PROVIDER,
                httpx.Response(422, request=_http_request()),
            ),
            LLMBadRequestError,
            "configuration",
            id="unprocessable_entity_422",
        ),
        pytest.param(
            BadGatewayError("upstream 502 sk-secret", PROVIDER, MODEL),
            LLMServiceUnavailableError,
            "try again",
            id="bad_gateway_502",
        ),
        pytest.param(
            APIError(520, "cloudflare 520 sk-secret", PROVIDER, MODEL),
            LLMServiceUnavailableError,
            "try again",
            id="api_error_520",
        ),
        pytest.param(
            AnthropicError(status_code=503, message="overloaded sk-secret"),
            LLMServiceUnavailableError,
            "try again",
            id="base_llm_exception_503",
        ),
        pytest.param(
            OpenAIAPIConnectionError(
                message="raw socket sk-secret", request=_http_request()
            ),
            LLMServiceUnavailableError,
            "try again",
            id="openai_connection_error",
        ),
    ],
)
def test_map_status_carrying_provider_errors(
    error: Exception, expected_type: type[LLMError], action_hint: str
):
    mapped = map_provider_exception(error)
    assert type(mapped) is expected_type
    assert action_hint in str(mapped).lower()
    assert "sk-secret" not in str(mapped)
    assert map_provider_exception(mapped) is mapped


def test_map_unknown_provider_exceptions_to_llm_provider_error():
    class CustomVendorOpenAIError(OpenAISDKError):
        pass

    class BooleanStatusProviderError(OpenAISDKError):
        status_code = True

    samples: list[Exception] = [
        LiteLLMOpenAIError("raw vendor sk-secret"),
        OpenAISDKError("raw vendor sk-secret"),
        CustomVendorOpenAIError("raw vendor sk-secret"),
        BooleanStatusProviderError("raw vendor sk-secret"),
        APIError(
            status_code=200,
            message="Unable to get json response - raw sk-secret",
            llm_provider=PROVIDER,
            model=MODEL,
        ),
        APIError(
            status_code=999,
            message="unknown status sk-secret",
            llm_provider=PROVIDER,
            model=MODEL,
        ),
        AnthropicError(status_code=0, message="unknown status sk-secret"),
    ]
    for error in samples:
        mapped = map_provider_exception(error)
        assert type(mapped) is LLMProviderError
        assert "sk-secret" not in str(mapped)
        assert "configuration" in str(mapped).lower()
        assert "try again" in str(mapped).lower()


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize(
    ("error", "expected_type"),
    [
        pytest.param(
            NotFoundError("missing model sk-secret", MODEL, PROVIDER),
            LLMNotFoundError,
            id="not_found",
        ),
        pytest.param(
            PermissionDeniedError(
                "forbidden sk-secret",
                PROVIDER,
                MODEL,
                httpx.Response(403, request=_http_request()),
            ),
            LLMAuthenticationError,
            id="permission_denied",
        ),
        pytest.param(
            APIError(418, "raw payload sk-secret", PROVIDER, MODEL),
            LLMBadRequestError,
            id="status_418",
        ),
        pytest.param(
            OpenAISDKError("mystery vendor error sk-secret"),
            LLMProviderError,
            id="unknown_provider",
        ),
    ],
)
async def test_handle_error_preserves_cause_for_newly_mapped_provider_errors(
    asynchronous: bool, error: Exception, expected_type: type[LLMError]
):
    llm = LLM(model="openai/test-model", api_key="test-key", num_retries=0)

    def unexpected_fallback(_llm: LLM):
        pytest.fail("No fallback configured")

    with pytest.raises(expected_type) as caught:
        try:
            raise error
        except Exception as original:
            if asynchronous:
                await llm._ahandle_error(original, unexpected_fallback)
            else:
                llm._handle_error(original, unexpected_fallback)

    assert type(caught.value) is expected_type
    assert caught.value.__cause__ is error
    assert "sk-secret" not in str(caught.value)
    assert "sk-secret" in str(caught.value.__cause__)
