"""Integration test for LLM log_completions feature.

This test verifies that log_completions doesn't produce Pydantic
serialization warnings when used with real LLM responses.
"""

import json
import os
import tempfile
import warnings
from collections.abc import Sequence
from typing import Any, ClassVar
from unittest.mock import patch

import pytest
from litellm.types.llms.openai import ResponseAPIUsage, ResponsesAPIResponse
from openai.types.responses.response_output_message import ResponseOutputMessage
from openai.types.responses.response_output_text import ResponseOutputText
from pydantic import SecretStr

from openhands.sdk.llm import LLM, Message, TextContent
from openhands.sdk.tool.schema import Action
from openhands.sdk.tool.tool import ToolDefinition

# Import common test utilities
from tests.conftest import create_mock_litellm_response


def test_llm_log_completions_integration_no_warnings():
    """Test that LLM with log_completions enabled doesn't produce warnings.

    This is an end-to-end test that creates an actual LLM instance with
    log_completions enabled and verifies no serialization warnings are raised.
    """
    with tempfile.TemporaryDirectory() as temp_dir:
        # Create LLM with log_completions enabled
        llm = LLM(
            model="gpt-4o",
            api_key=SecretStr("test-key"),
            usage_id="test-log-completions-llm",
            log_completions_to_file=True,
            log_completions_folder=temp_dir,
            num_retries=0,
        )

        # Create a realistic mock response
        mock_response = create_mock_litellm_response(
            content="This is a test response with realistic structure.",
            response_id="integration-test-id",
            model="gpt-4o",
            prompt_tokens=100,
            completion_tokens=50,
            finish_reason="stop",
        )

        # Mock the litellm completion call
        with patch("openhands.sdk.llm.llm.litellm_completion") as mock_completion:
            mock_completion.return_value = mock_response

            # Capture any warnings
            with warnings.catch_warnings(record=True) as w:
                warnings.simplefilter("always")

                # Make a completion call
                messages = [
                    Message(
                        role="user",
                        content=[TextContent(text="Test message")],
                    )
                ]
                llm.completion(messages)

                # Check for Pydantic serialization warnings
                pydantic_warnings = [
                    warning
                    for warning in w
                    if "PydanticSerializationUnexpectedValue" in str(warning.message)
                    or "Circular reference detected" in str(warning.message)
                ]

                warning_messages = [str(pw.message) for pw in pydantic_warnings]
                assert len(pydantic_warnings) == 0, (
                    f"Got unexpected serialization warnings: {warning_messages}"
                )

        # Verify that a log file was created
        log_files = os.listdir(temp_dir)
        assert len(log_files) == 1, f"Expected 1 log file, got {len(log_files)}"

        # Verify the log file is valid JSON and contains expected data
        log_path = os.path.join(temp_dir, log_files[0])
        with open(log_path) as f:
            log_data = json.loads(f.read())

        assert "response" in log_data
        assert "cost" in log_data
        assert "timestamp" in log_data
        assert "latency_sec" in log_data


def test_llm_log_completions_with_tool_calls():
    """Test log_completions with tool calls in the response.

    Tool calls add additional complexity to the response structure,
    so we want to ensure they serialize correctly too.
    """
    from litellm.types.utils import (
        ChatCompletionMessageToolCall,
        Choices,
        Function,
        Message as LiteLLMMessage,
        ModelResponse,
        Usage,
    )

    with tempfile.TemporaryDirectory() as temp_dir:
        # Create LLM with log_completions enabled
        llm = LLM(
            model="gpt-4o",
            api_key=SecretStr("test-key"),
            usage_id="test-tool-calls-llm",
            log_completions_to_file=True,
            log_completions_folder=temp_dir,
            num_retries=0,
        )

        # Create a response with tool calls
        tool_call = ChatCompletionMessageToolCall(
            id="call_1",
            function=Function(name="test_function", arguments='{"param": "value"}'),
            type="function",
        )
        message = LiteLLMMessage(
            role="assistant",
            content=None,
            tool_calls=[tool_call],
        )
        choice = Choices(
            finish_reason="tool_calls",
            index=0,
            message=message,
        )
        usage = Usage(
            prompt_tokens=100,
            completion_tokens=50,
            total_tokens=150,
        )
        mock_response = ModelResponse(
            id="tool-call-test-id",
            choices=[choice],
            created=1234567890,
            model="gpt-4o",
            object="chat.completion",
            usage=usage,
        )

        # Mock the litellm completion call
        with patch("openhands.sdk.llm.llm.litellm_completion") as mock_completion:
            mock_completion.return_value = mock_response

            # Capture any warnings
            with warnings.catch_warnings(record=True) as w:
                warnings.simplefilter("always")

                # Make a completion call
                messages = [
                    Message(
                        role="user",
                        content=[TextContent(text="Call a tool")],
                    )
                ]
                llm.completion(messages)

                # Check for Pydantic serialization warnings
                pydantic_warnings = [
                    warning
                    for warning in w
                    if "PydanticSerializationUnexpectedValue" in str(warning.message)
                    or "Circular reference detected" in str(warning.message)
                ]

                warning_messages = [str(pw.message) for pw in pydantic_warnings]
                assert len(pydantic_warnings) == 0, (
                    f"Got unexpected serialization warnings: {warning_messages}"
                )

        # Verify that a log file was created
        log_files = os.listdir(temp_dir)
        assert len(log_files) == 1

        # Verify the log contains tool call information
        log_path = os.path.join(temp_dir, log_files[0])
        with open(log_path) as f:
            log_data = json.loads(f.read())

        assert "response" in log_data
        assert log_data["response"]["choices"][0]["message"]["tool_calls"] is not None


def _read_only_log(log_dir: str) -> str:
    log_files = os.listdir(log_dir)
    assert len(log_files) == 1, f"Expected 1 log file, got {log_files}"
    with open(os.path.join(log_dir, log_files[0]), encoding="utf-8") as f:
        return f.read()


def _completion_with_provider_auth_header(
    log_dir: str,
    *,
    extra_headers: dict[str, str],
    fail: bool = False,
    error_message: str = "provider failed",
    completion_kwargs: dict[str, Any] | None = None,
    provider_metadata_api_key: str | None = None,
) -> dict[str, Any]:
    """Run one completion whose provider adds ``Authorization`` in place.

    Some LiteLLM provider handlers (e.g. DeepSeek) write the bearer token into
    the caller's ``extra_headers`` dict during the call.
    """
    llm = LLM(
        model="gpt-4o",
        api_key=SecretStr("test-key"),
        usage_id="test-log-completions-headers",
        log_completions_to_file=True,
        log_completions_folder=log_dir,
        extra_headers=extra_headers,
        num_retries=0,
    )

    received_kwargs: dict[str, Any] = {}

    def provider(**kwargs):
        received_kwargs.update(kwargs)
        kwargs["extra_headers"]["Authorization"] = "Bearer provider-secret"
        if provider_metadata_api_key is not None:
            metadata = kwargs["metadata"]
            assert isinstance(metadata, dict)
            metadata["api_key"] = provider_metadata_api_key
        if fail:
            raise ValueError(error_message)
        return create_mock_litellm_response(content="ok")

    messages = [
        Message(
            role="system", content=[TextContent(text="You are a helpful assistant.")]
        ),
        Message(role="user", content=[TextContent(text="hi")]),
    ]
    with patch("openhands.sdk.llm.llm.litellm_completion", side_effect=provider):
        if fail:
            with pytest.raises(Exception):
                llm.completion(messages, **(completion_kwargs or {}))
        else:
            llm.completion(messages, **(completion_kwargs or {}))
    return received_kwargs


@pytest.mark.parametrize("fail", [False, True], ids=["response", "error"])
def test_log_completions_omit_provider_added_auth_header(fail):
    with tempfile.TemporaryDirectory() as temp_dir:
        _completion_with_provider_auth_header(
            temp_dir, extra_headers={"X-Trace-Id": "trace-1"}, fail=fail
        )
        raw = _read_only_log(temp_dir)

    logged_headers = json.loads(raw)["kwargs"]["extra_headers"]
    assert "provider-secret" not in raw
    assert "Authorization" not in logged_headers
    assert logged_headers["X-Trace-Id"] == "trace-1"


def test_log_completions_redact_caller_credential_headers():
    with tempfile.TemporaryDirectory() as temp_dir:
        _completion_with_provider_auth_header(
            temp_dir,
            extra_headers={
                "X-Trace-Id": "trace-1",
                "api-key": "caller-api-key",
                "Proxy-Authorization": "Basic caller-proxy-secret",
            },
        )
        raw = _read_only_log(temp_dir)

    logged_headers = json.loads(raw)["kwargs"]["extra_headers"]
    assert "caller-api-key" not in raw
    assert "caller-proxy-secret" not in raw
    assert logged_headers["api-key"] == "<redacted>"
    assert logged_headers["Proxy-Authorization"] == "<redacted>"
    assert logged_headers["X-Trace-Id"] == "trace-1"


@pytest.mark.parametrize("fail", [False, True], ids=["response", "error"])
@pytest.mark.parametrize("credential_type", [str, SecretStr], ids=["str", "SecretStr"])
def test_log_completions_redact_credential_options_without_changing_request(
    credential_type: type[str] | type[SecretStr], fail: bool
):
    api_key = credential_type("caller-secret")
    aws_secret_access_key = credential_type("aws-secret")
    with tempfile.TemporaryDirectory() as temp_dir:
        received_kwargs = _completion_with_provider_auth_header(
            temp_dir,
            extra_headers={"X-Trace-Id": "trace-1"},
            fail=fail,
            completion_kwargs={
                "api_key": api_key,
                "aws_secret_access_key": aws_secret_access_key,
                "max_completion_tokens": 42,
            },
        )
        raw = _read_only_log(temp_dir)

    logged_kwargs = json.loads(raw)["kwargs"]
    assert received_kwargs["api_key"] == api_key
    assert received_kwargs["aws_secret_access_key"] == aws_secret_access_key
    assert received_kwargs["max_completion_tokens"] == 42
    assert "caller-secret" not in raw
    assert "aws-secret" not in raw
    assert logged_kwargs["api_key"] == "<redacted>"
    assert logged_kwargs["aws_secret_access_key"] == "<redacted>"
    assert logged_kwargs["max_completion_tokens"] == 42
    assert logged_kwargs["extra_headers"]["X-Trace-Id"] == "trace-1"


def test_log_completions_redact_and_detach_nested_request_credentials():
    metadata = {
        "api_key": "caller-nested-secret",
        "trace_id": "trace-2",
        "nested": [{"access_token": "list-secret"}],
        "wrapped": SecretStr("wrapped-secret"),
    }
    with tempfile.TemporaryDirectory() as temp_dir:
        received_kwargs = _completion_with_provider_auth_header(
            temp_dir,
            extra_headers={"X-Trace-Id": "trace-1"},
            completion_kwargs={"metadata": metadata},
            provider_metadata_api_key="provider-nested-secret",
        )
        raw = _read_only_log(temp_dir)

    logged_metadata = json.loads(raw)["kwargs"]["metadata"]
    assert received_kwargs["metadata"] is metadata
    assert metadata["api_key"] == "provider-nested-secret"
    assert metadata["nested"][0]["access_token"] == "list-secret"
    for secret in (
        "caller-nested-secret",
        "provider-nested-secret",
        "list-secret",
        "wrapped-secret",
    ):
        assert secret not in raw
    assert logged_metadata["api_key"] == "<redacted>"
    assert logged_metadata["nested"] == [{"access_token": "<redacted>"}]
    assert logged_metadata["trace_id"] == "trace-2"


@pytest.mark.parametrize(
    "error_message",
    [
        "provider failed: api_key='error-secret'",
        "provider failed: {'private_key': 'first-line\nerror-secret\nlast-line'}",
    ],
    ids=["api-key", "multiline"],
)
def test_log_completions_redact_credentials_in_provider_error(error_message):
    with tempfile.TemporaryDirectory() as temp_dir:
        _completion_with_provider_auth_header(
            temp_dir,
            extra_headers={"X-Trace-Id": "trace-1"},
            fail=True,
            error_message=error_message,
        )
        raw = _read_only_log(temp_dir)

    error = json.loads(raw)["error"]
    assert "error-secret" not in raw
    assert "<redacted>" in error["message"]
    assert "<redacted>" in error["repr"]
    assert "<redacted>" in error["traceback"]


class _LogCompletionsArgs(Action):
    param: str


class _LogCompletionsMockTool(ToolDefinition[_LogCompletionsArgs, None]):
    name: ClassVar[str] = "test_tool"

    @classmethod
    def create(cls, conv_state=None, **params) -> Sequence["_LogCompletionsMockTool"]:
        return [cls(description="A test tool", action_type=_LogCompletionsArgs)]


def test_log_completions_logs_openai_format_tool_schemas():
    """The chat-path log must carry the OpenAI-format tool schemas actually
    sent (full parameter properties), so offline analysis can reconstruct the
    request without the Tool classes."""
    with tempfile.TemporaryDirectory() as temp_dir:
        llm = LLM(
            model="gpt-4o",
            api_key=SecretStr("test-key"),
            usage_id="test-log-tools-llm",
            log_completions=True,
            log_completions_folder=temp_dir,
            num_retries=0,
        )
        mock_response = create_mock_litellm_response(
            content="ok",
            response_id="chat-tools-id",
            model="gpt-4o",
        )

        with patch(
            "openhands.sdk.llm.llm.litellm_completion", return_value=mock_response
        ):
            llm.completion(
                [Message(role="user", content=[TextContent(text="Call a tool")])],
                tools=list(_LogCompletionsMockTool.create()),
            )

        log_data = json.loads(_read_only_log(temp_dir))

    (log_tool,) = log_data["tools"]
    assert log_tool["type"] == "function"
    assert log_tool["function"]["name"] == "test_tool"
    assert "param" in log_tool["function"]["parameters"]["properties"]
    # The duplicate copy under kwargs is still stripped by Telemetry.
    assert "tools" not in log_data["kwargs"]


def test_log_completions_logs_responses_format_tool_schemas():
    """The Responses-path log must carry the finalized Responses ToolParam
    schemas (parameter properties at the top level)."""
    output = ResponseOutputMessage.model_construct(
        id="m1",
        type="message",
        role="assistant",
        status="completed",
        content=[ResponseOutputText(type="output_text", text="ok", annotations=[])],
    )
    mock_response = ResponsesAPIResponse(
        id="resp-tools-id",
        created_at=0,
        output=[output],
        parallel_tool_calls=False,
        tool_choice="auto",
        top_p=None,
        tools=[],
        usage=ResponseAPIUsage(input_tokens=10, output_tokens=5, total_tokens=15),
        status="completed",
    )

    with tempfile.TemporaryDirectory() as temp_dir:
        llm = LLM(
            model="gpt-5-mini",
            api_key=SecretStr("test-key"),
            usage_id="test-log-resp-tools-llm",
            log_completions=True,
            log_completions_folder=temp_dir,
            num_retries=0,
        )

        with patch(
            "openhands.sdk.llm.llm.litellm_responses", return_value=mock_response
        ):
            llm.responses(
                [Message(role="user", content=[TextContent(text="Call a tool")])],
                tools=list(_LogCompletionsMockTool.create()),
            )

        log_data = json.loads(_read_only_log(temp_dir))

    assert log_data["llm_path"] == "responses"
    (log_tool,) = log_data["tools"]
    assert log_tool["type"] == "function"
    assert log_tool["name"] == "test_tool"
    assert "param" in log_tool["parameters"]["properties"]
