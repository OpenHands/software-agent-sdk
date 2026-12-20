"""Classification of HTML gateway/block-page errors from LLM endpoints.

Regression tests for OpenHands/OpenHands#20948: a non-JSON HTML page returned
by an upstream or intermediary (for example a Cloudflare block page with HTTP
403) must not be reported as an authentication failure, while genuine 401s
and the existing auth heuristics keep their behavior.
"""

import httpx
import pytest
from litellm.exceptions import (
    APIError,
    AuthenticationError,
    BadRequestError,
    PermissionDeniedError,
)

from openhands.sdk.event.error_classification import (
    ErrorClassification,
    FailureKind,
    classify_error,
)
from openhands.sdk.llm.exceptions import (
    LLMAuthenticationError,
    LLMServiceUnavailableError,
    looks_like_auth_error,
    map_provider_exception,
)


MODEL = "test-model"
PROVIDER = "test-provider"

HTML_BLOCK_PAGE = (
    "<!DOCTYPE html>\n"
    "<html><head><title>Attention Required! | Cloudflare</title></head>"
    "<body><h1>Sorry, you have been blocked</h1>"
    "<p>Unauthorized. Access denied. The owner of this website has banned "
    "your IP.</p></body></html>"
)


def _html_response(status_code: int) -> httpx.Response:
    return httpx.Response(
        status_code,
        request=httpx.Request("POST", "https://llm.example.test/v1/chat/completions"),
        text=HTML_BLOCK_PAGE,
        headers={"content-type": "text/html; charset=UTF-8"},
    )


def test_looks_like_auth_error_rejects_html_block_page_permission_denied():
    e = PermissionDeniedError(
        "PermissionDeniedError - " + HTML_BLOCK_PAGE,
        PROVIDER,
        MODEL,
        _html_response(403),
    )

    assert looks_like_auth_error(e) is False
    mapped = map_provider_exception(e)
    assert isinstance(mapped, LLMServiceUnavailableError)
    assert not isinstance(mapped, LLMAuthenticationError)


def test_looks_like_auth_error_rejects_html_body_on_bad_request():
    e = BadRequestError(
        "BadRequestError: OpenAIException - " + HTML_BLOCK_PAGE,
        MODEL,
        PROVIDER,
    )

    assert looks_like_auth_error(e) is False
    mapped = map_provider_exception(e)
    assert isinstance(mapped, LLMServiceUnavailableError)


def test_html_api_error_maps_to_service_unavailable():
    e = APIError(
        status_code=403,
        message="APIError: OpenAIException - " + HTML_BLOCK_PAGE,
        llm_provider=PROVIDER,
        model=MODEL,
        body=HTML_BLOCK_PAGE,
    )

    assert looks_like_auth_error(e) is False
    mapped = map_provider_exception(e)
    assert isinstance(mapped, LLMServiceUnavailableError)


def test_typed_401_authentication_error_with_html_body_stays_auth():
    e = AuthenticationError(
        "AuthenticationError - " + HTML_BLOCK_PAGE,
        PROVIDER,
        MODEL,
        _html_response(401),
    )

    assert looks_like_auth_error(e) is True
    mapped = map_provider_exception(e)
    assert isinstance(mapped, LLMAuthenticationError)


def test_permission_denied_with_json_body_stays_auth():
    e = PermissionDeniedError(
        "Region not allowed",
        PROVIDER,
        MODEL,
        httpx.Response(
            403,
            request=httpx.Request("POST", "https://llm.example.test/v1/chat"),
            json={"error": {"message": "Region not allowed"}},
        ),
    )

    assert looks_like_auth_error(e) is True
    assert isinstance(map_provider_exception(e), LLMAuthenticationError)


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        pytest.param("Invalid API key provided", True, id="bad-request-auth"),
        pytest.param("status 401 Unauthorized: missing API key", True, id="status"),
        pytest.param("Something else", False, id="negative"),
    ],
)
def test_auth_text_patterns_preserved_without_html(message: str, expected: bool):
    assert looks_like_auth_error(BadRequestError(message, MODEL, PROVIDER)) is expected


def test_html_page_with_unauthorized_wording_stays_transient():
    detail = (
        "litellm.InternalServerError: InternalServerError: OpenAIException - "
        + HTML_BLOCK_PAGE
    )

    classification = classify_error("LLMServiceUnavailableError", detail)

    assert classification == ErrorClassification(
        kind=FailureKind.TRANSIENT, retryable=True, user_action="retry"
    )
