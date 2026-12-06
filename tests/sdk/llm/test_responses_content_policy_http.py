import pytest

from openhands.sdk.llm import FallbackStrategy, Message, TextContent
from openhands.sdk.llm.exceptions import (
    LLMBadRequestError,
    LLMContentPolicyViolationError,
    LLMError,
    LLMServiceUnavailableError,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("use_async", [False, True], ids=["sync", "async"])
@pytest.mark.parametrize(
    "error_fields,stream,expected_error,expected_requests,with_fallback",
    [
        pytest.param(
            {"code": "cyber_policy"},
            True,
            LLMContentPolicyViolationError,
            1,
            False,
            id="cyber-policy",
        ),
        pytest.param(
            {"code": "content_policy_violation", "type": "invalid_request_error"},
            True,
            LLMContentPolicyViolationError,
            1,
            False,
            id="typed-content-policy",
        ),
        pytest.param(
            {"code": "content_policy_violation"},
            True,
            LLMBadRequestError,
            1,
            False,
            id="code-only-content-policy",
        ),
        pytest.param(
            {"code": "server_error"},
            True,
            LLMServiceUnavailableError,
            3,
            False,
            id="server-error",
        ),
        pytest.param(
            {"code": "content_policy_violation", "type": "invalid_request_error"},
            False,
            LLMContentPolicyViolationError,
            1,
            False,
            id="http-400-content-policy",
        ),
        pytest.param(
            {"code": "cyber_policy"},
            True,
            LLMContentPolicyViolationError,
            1,
            True,
            id="cyber-policy-with-fallback",
        ),
    ],
)
async def test_responses_failure_classification(
    responses_provider,
    use_async,
    error_fields,
    stream,
    expected_error,
    expected_requests,
    with_fallback,
):
    llm, replies, requests = responses_provider
    replies.append(
        {
            "status": "failed",
            "error": {"message": "Synthetic provider failure.", **error_fields},
        }
    )
    if with_fallback:
        strategy = FallbackStrategy(fallback_llms=["backup"])
        strategy._resolved = [llm]
        llm = llm.model_copy(update={"fallback_strategy": strategy})
    messages = [
        Message(role="system", content=[TextContent(text="You are a test assistant.")]),
        Message(role="user", content=[TextContent(text="Hello.")]),
    ]

    with pytest.raises(LLMError) as caught:
        if use_async:
            await llm.aresponses(messages, stream=stream, on_token=lambda _: None)
        else:
            llm.responses(messages, stream=stream, on_token=lambda _: None)

    assert (type(caught.value), len(requests)) == (expected_error, expected_requests)
    assert all(
        path == "/v1/responses" and request.get("stream", False) == stream
        for path, request in requests
    )
