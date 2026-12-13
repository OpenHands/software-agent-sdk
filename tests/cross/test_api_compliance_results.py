from unittest.mock import patch

import pytest
from litellm.exceptions import BadRequestError, Timeout
from pydantic import SecretStr

from openhands.sdk import LLM
from tests.integration.api_compliance.result import APIResponse, PatternResults
from tests.integration.tests.a01_unmatched_tool_use import UnmatchedToolUseTest


@pytest.mark.parametrize(
    (
        "transport_error",
        "expected_response",
        "expected_error_type",
        "expected_message",
        "rejected_count",
    ),
    [
        pytest.param(
            Timeout("provider timed out", "gpt-4o-mini", "openai"),
            APIResponse.TIMEOUT,
            "LLMTimeoutError",
            "provider timed out",
            0,
            id="provider-timeout",
        ),
        pytest.param(
            BadRequestError("malformed history", "gpt-4o-mini", "openai"),
            APIResponse.REJECTED,
            "LLMBadRequestError",
            "malformed history",
            1,
            id="malformed-history",
        ),
    ],
)
def test_api_compliance_classifies_provider_errors(
    transport_error: Exception,
    expected_response: APIResponse,
    expected_error_type: str,
    expected_message: str,
    rejected_count: int,
) -> None:
    llm = LLM(model="gpt-4o-mini", api_key=SecretStr("test-key"), num_retries=0)
    compliance_test = UnmatchedToolUseTest()

    with (
        patch.object(compliance_test, "get_tool_definitions", return_value=[]),
        patch.object(LLM, "_transport_call", side_effect=transport_error),
    ):
        result = compliance_test.run_test(llm, model_id="test-model")

    assert result.response_type == expected_response
    assert result.error_type == expected_error_type
    assert result.error_message is not None
    assert expected_message in result.error_message
    results = PatternResults(
        pattern_name=compliance_test.pattern_name,
        pattern_description=compliance_test.pattern_description,
        results=[result],
    )
    assert results.rejected_count == rejected_count
