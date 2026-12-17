"""Tests for LLM completion functionality, configuration, and metrics tracking."""

import asyncio
import json
from collections.abc import Sequence
from typing import Any, ClassVar
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from litellm import ChatCompletionMessageToolCall, CustomStreamWrapper
from litellm.types.llms.openai import ResponseAPIUsage, ResponsesAPIResponse
from litellm.types.utils import (
    Choices,
    Delta,
    Function,
    Message as LiteLLMMessage,
    ModelResponse,
    ModelResponseStream,
    PromptTokensDetailsWrapper,
    StreamingChoices,
    Usage,
)
from openai.types.responses import ResponseOutputMessage, ResponseOutputText
from pydantic import SecretStr

import openhands.sdk.llm.llm as llm_module
from openhands.sdk.agent import Agent
from openhands.sdk.conversation import LocalConversation
from openhands.sdk.llm import (
    LLM,
    Message,
    TextContent,
)
from openhands.sdk.llm.exceptions import FunctionCallValidationError
from openhands.sdk.tool.schema import Action
from openhands.sdk.tool.tool import ToolDefinition


def create_mock_response(content: str = "Test response", response_id: str = "test-id"):
    """Helper function to create properly structured mock responses."""
    return ModelResponse(
        id=response_id,
        choices=[
            Choices(
                finish_reason="stop",
                index=0,
                message=LiteLLMMessage(content=content, role="assistant"),
            )
        ],
        created=1234567890,
        model="gpt-4o",
        object="chat.completion",
        system_fingerprint="test",
        usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )


@pytest.mark.parametrize("non_native", [False, True])
def test_opaque_provider_metadata_does_not_reject_valid_chat_text(non_native):
    # LiteLLM accepts opaque provider values at runtime despite its annotation.
    provider_fields: dict[str, Any] = {"provider_specific_fields": ["extra"]}
    message = LiteLLMMessage(role="assistant", content="hello", **provider_fields)
    if non_native:
        response = create_mock_response("hello")
        response.choices[0].message = message
        llm = LLM(model="gpt-4o", native_tool_calling=False)
        response = llm.post_response_prompt_mock(response, nonfncall_msgs=[], tools=[])
        assert response.choices[0].message.provider_specific_fields == ["extra"]
        message = response.choices[0].message
    assert Message.from_llm_chat_message(message).content == [TextContent(text="hello")]


# Helper tool classes for testing
class _ArgsBasic(Action):
    """Basic action for testing."""

    param: str


class _MockTool(ToolDefinition[_ArgsBasic, None]):
    """Mock tool for LLM completion testing."""

    name: ClassVar[str] = "test_tool"

    @classmethod
    def create(cls, conv_state=None, **params) -> Sequence["_MockTool"]:
        return [cls(description="A test tool", action_type=_ArgsBasic)]


@pytest.fixture
def default_config():
    return LLM(
        model="gpt-4o",
        api_key=SecretStr("test_key"),
        usage_id="test-llm",
        num_retries=2,
        retry_min_wait=1,
        retry_max_wait=2,
    )


async def test_litellm_modify_params_is_process_wide_and_calls_overlap(monkeypatch):
    active_calls = 0
    peak_active_calls = 0
    both_active = asyncio.Event()

    async def completion(**kwargs):
        nonlocal active_calls, peak_active_calls
        active_calls += 1
        peak_active_calls = max(peak_active_calls, active_calls)
        if active_calls == 2:
            both_active.set()
        try:
            await asyncio.wait_for(both_active.wait(), timeout=1)
            assert llm_module.litellm.modify_params is True
            return create_mock_response()
        finally:
            active_calls -= 1

    monkeypatch.setattr(llm_module, "litellm_acompletion", completion)
    first = LLM(model="gpt-4o", api_key="test")
    second = LLM(model="gpt-4o", api_key="test")
    messages = [Message(role="user", content=[TextContent(text="Hello")])]

    await asyncio.gather(
        first.acompletion(messages),
        second.acompletion(messages),
    )

    assert peak_active_calls == 2
    assert llm_module.litellm.modify_params is True


@pytest.mark.parametrize(
    "reasoning,provider_fields",
    [(None, None), ("", {}), ("reasoning", {"signature": "provider-signature"})],
)
def test_prompt_mock_preserves_reasoning_metadata(reasoning, provider_fields):
    raw_response = create_mock_response()
    raw_response.choices[0].message = LiteLLMMessage(
        role="assistant",
        content="<function=test_tool><parameter=param>value</parameter></function>",
        reasoning_content=reasoning,
        provider_specific_fields=provider_fields,
    )
    llm = LLM(model="gpt-4o", native_tool_calling=False, num_retries=0)
    with patch("openhands.sdk.llm.llm.litellm_completion", return_value=raw_response):
        result = llm.completion(
            messages=[Message(role="user", content=[TextContent(text="Run tool")])],
            tools=list(_MockTool.create()),
        )

    assert result.message.tool_calls
    assert result.message.tool_calls[0].name == "test_tool"
    assert result.message.reasoning_content == (reasoning or None)
    assert result.raw_response is raw_response
    output = raw_response.choices[0].message.model_dump()
    assert output.get("reasoning_content") == (reasoning or None)
    assert output.get("provider_specific_fields") == (provider_fields or None)


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_llm_completion_basic(mock_completion):
    """Test basic LLM completion functionality."""
    mock_response = create_mock_response("Test response")
    mock_completion.return_value = mock_response
    # Create LLM after the patch is applied

    llm = LLM(
        usage_id="test-llm",
        model="gpt-4o",
        api_key=SecretStr("test_key"),
        num_retries=2,
        retry_min_wait=1,
        retry_max_wait=2,
    )

    # Test completion
    messages = [Message(role="user", content=[TextContent(text="Hello")])]
    response = llm.completion(messages=messages)

    # Check that response is a LLMResponse with expected properties
    assert response.raw_response == mock_response
    assert response.message.role == "assistant"
    assert isinstance(response.message.content[0], TextContent)
    assert response.message.content[0].text == "Test response"
    assert response.metrics.model_name == "gpt-4o"
    mock_completion.assert_called_once()
    _, kwargs = mock_completion.call_args
    assert kwargs["model"] == "gpt-4o"
    assert kwargs["custom_llm_provider"] == "openai"

    # Additionally, verify the pre-check helper recognizes provider-style tools
    # (use an empty list of tools here just to exercise the path)
    cc_tools = []
    assert not llm.should_mock_tool_calls(cc_tools)


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_llm_streaming_without_callback_degrades(mock_completion, default_config):
    """Streaming requested without an on_token callback degrades to a plain
    non-streaming completion instead of crashing the run (#4014)."""
    llm = default_config
    mock_completion.return_value = create_mock_response("Test response")

    messages = [Message(role="user", content=[TextContent(text="Hello")])]

    response = llm.completion(messages=messages, stream=True)

    # No stream kwarg is forwarded to litellm — the call ran non-streaming.
    assert mock_completion.call_args.kwargs.get("stream") in (None, False)
    assert isinstance(response.message.content[0], TextContent)
    assert response.message.content[0].text == "Test response"


@patch("openhands.sdk.llm.llm.litellm_completion")
@patch("openhands.sdk.llm.llm.litellm.stream_chunk_builder")
def test_llm_completion_streaming_with_callback(mock_stream_builder, mock_completion):
    """Test that streaming with on_token callback works correctly."""

    # Create stream chunks
    chunk1 = ModelResponse(
        id="chatcmpl-test",
        choices=[
            StreamingChoices(
                finish_reason=None,
                index=0,
                delta=Delta(content="Hello", role="assistant"),
            )
        ],
        created=1234567890,
        model="gpt-4o",
        object="chat.completion.chunk",
    )

    chunk2 = ModelResponse(
        id="chatcmpl-test",
        choices=[
            StreamingChoices(
                finish_reason=None,
                index=0,
                delta=Delta(content=" world!", role=None),
            )
        ],
        created=1234567890,
        model="gpt-4o",
        object="chat.completion.chunk",
    )

    chunk3 = ModelResponse(
        id="chatcmpl-test",
        choices=[
            StreamingChoices(
                finish_reason="stop",
                index=0,
                delta=Delta(content=None, role=None),
            )
        ],
        created=1234567890,
        model="gpt-4o",
        object="chat.completion.chunk",
    )

    # Create a mock stream wrapper
    mock_stream = MagicMock(spec=CustomStreamWrapper)
    mock_stream.__iter__.return_value = iter([chunk1, chunk2, chunk3])
    mock_completion.return_value = mock_stream

    # Mock the stream builder to return a complete response
    final_response = create_mock_response("Hello world!")
    mock_stream_builder.return_value = final_response

    # Create LLM
    llm = LLM(
        usage_id="test-llm",
        model="gpt-4o",
        api_key=SecretStr("test_key"),
        num_retries=2,
        retry_min_wait=1,
        retry_max_wait=2,
    )

    # Track chunks received by callback
    received_chunks = []

    def on_token(chunk):
        received_chunks.append(chunk)

    messages = [Message(role="user", content=[TextContent(text="Hello")])]
    response = llm.completion(messages=messages, stream=True, on_token=on_token)

    # Verify callback was invoked for each chunk
    assert len(received_chunks) == 3
    assert received_chunks[0] == chunk1
    assert received_chunks[1] == chunk2
    assert received_chunks[2] == chunk3

    # Verify stream builder was called to assemble final response
    mock_stream_builder.assert_called_once()

    # Verify final response
    assert response.message.role == "assistant"
    assert isinstance(response.message.content[0], TextContent)
    assert response.message.content[0].text == "Hello world!"


@patch("openhands.sdk.llm.llm.litellm_completion")
@patch("openhands.sdk.llm.llm.litellm.stream_chunk_builder")
def test_llm_completion_streaming_with_tools(mock_stream_builder, mock_completion):
    """Test streaming completion with tool calls."""

    # Create stream chunks with tool call
    chunk1 = ModelResponse(
        id="chatcmpl-test",
        choices=[
            StreamingChoices(
                finish_reason=None,
                index=0,
                delta=Delta(
                    role="assistant",
                    content=None,
                    tool_calls=[
                        {
                            "index": 0,
                            "id": "call_123",
                            "type": "function",
                            "function": {"name": "test_tool", "arguments": ""},
                        }
                    ],
                ),
            )
        ],
        created=1234567890,
        model="gpt-4o",
        object="chat.completion.chunk",
    )

    chunk2 = ModelResponse(
        id="chatcmpl-test",
        choices=[
            StreamingChoices(
                finish_reason=None,
                index=0,
                delta=Delta(
                    content=None,
                    tool_calls=[
                        {
                            "index": 0,
                            "function": {"arguments": '{"param": "value"}'},
                        }
                    ],
                ),
            )
        ],
        created=1234567890,
        model="gpt-4o",
        object="chat.completion.chunk",
    )

    chunk3 = ModelResponse(
        id="chatcmpl-test",
        choices=[
            StreamingChoices(
                finish_reason="tool_calls",
                index=0,
                delta=Delta(content=None),
            )
        ],
        created=1234567890,
        model="gpt-4o",
        object="chat.completion.chunk",
    )

    # Create mock stream
    mock_stream = MagicMock(spec=CustomStreamWrapper)
    mock_stream.__iter__.return_value = iter([chunk1, chunk2, chunk3])
    mock_completion.return_value = mock_stream

    # Mock final response with tool call
    final_response = create_mock_response("I'll use the tool")
    final_response.choices[0].message.tool_calls = [  # type: ignore
        ChatCompletionMessageToolCall(
            id="call_123",
            type="function",
            function=Function(
                name="test_tool",
                arguments='{"param": "value"}',
            ),
        )
    ]
    mock_stream_builder.return_value = final_response

    llm = LLM(
        usage_id="test-llm",
        model="gpt-4o",
        api_key=SecretStr("test_key"),
    )

    received_chunks = []

    def on_token(chunk):
        received_chunks.append(chunk)

    messages = [Message(role="user", content=[TextContent(text="Use test_tool")])]
    tools = list(_MockTool.create())

    response = llm.completion(
        messages=messages, tools=tools, stream=True, on_token=on_token
    )

    # Verify chunks were received
    assert len(received_chunks) == 3

    # Verify final response has tool call
    assert response.message.tool_calls is not None
    assert len(response.message.tool_calls) == 1
    assert response.message.tool_calls[0].name == "test_tool"


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_llm_completion_with_tools(mock_completion):
    """Test LLM completion with tools."""
    mock_response = create_mock_response("I'll use the tool")
    mock_response.choices[0].message.tool_calls = [  # type: ignore
        ChatCompletionMessageToolCall(
            id="call_123",
            type="function",
            function=Function(
                name="test_tool",
                arguments='{"param": "value"}',
            ),
        )
    ]
    mock_completion.return_value = mock_response

    # Create LLM after the patch is applied
    llm = LLM(
        usage_id="test-llm",
        model="gpt-4o",
        api_key=SecretStr("test_key"),
        num_retries=2,
        retry_min_wait=1,
        retry_max_wait=2,
    )

    # Test completion with tools
    messages = [Message(role="user", content=[TextContent(text="Use the test tool")])]

    tools_list = list(_MockTool.create())

    response = llm.completion(messages=messages, tools=tools_list)

    # Check that response is a LLMResponse with expected properties
    assert response.raw_response == mock_response
    assert response.message.role == "assistant"
    assert isinstance(response.message.content[0], TextContent)
    assert response.message.content[0].text == "I'll use the tool"
    assert response.message.tool_calls is not None
    assert len(response.message.tool_calls) == 1
    assert response.message.tool_calls[0].id == "call_123"
    assert response.message.tool_calls[0].name == "test_tool"
    mock_completion.assert_called_once()


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_llm_completion_error_handling(mock_completion):
    """Test LLM completion error handling."""
    # Mock an exception
    mock_completion.side_effect = Exception("Test error")

    # Create LLM after the patch is applied
    llm = LLM(
        usage_id="test-llm",
        model="gpt-4o",
        api_key=SecretStr("test_key"),
        num_retries=2,
        retry_min_wait=1,
        retry_max_wait=2,
    )

    messages = [Message(role="user", content=[TextContent(text="Hello")])]

    # Should propagate the exception
    with pytest.raises(Exception, match="Test error"):
        llm.completion(messages=messages)


def test_llm_token_counting_basic(default_config):
    """Test basic token counting functionality."""
    llm = default_config

    # Test with simple messages
    messages = [
        Message(role="user", content=[TextContent(text="Hello")]),
        Message(role="assistant", content=[TextContent(text="Hi there!")]),
    ]

    # Token counting should return a non-negative integer
    token_count = llm.get_token_count(messages)
    assert isinstance(token_count, int)
    assert token_count >= 0


def test_llm_model_info_initialization(default_config):
    """Test model info initialization."""
    llm = default_config

    # Model info initialization should complete without errors
    llm._init_model_info_and_caps()

    # Model info might be None for unknown models, which is fine
    assert llm.model_info is None or isinstance(llm.model_info, dict)


def test_llm_feature_detection(default_config):
    """Test various feature detection methods."""
    llm = default_config

    # All feature detection methods should return booleans
    assert isinstance(llm.vision_is_active(), bool)
    assert isinstance(llm.native_tool_calling, bool)
    assert isinstance(llm.is_caching_prompt_active(), bool)


def test_llm_cost_tracking(default_config):
    """Test cost tracking functionality."""
    llm = default_config

    initial_cost = llm.metrics.accumulated_cost

    # Add some cost
    llm.metrics.add_cost(1.5)

    assert llm.metrics.accumulated_cost == initial_cost + 1.5
    assert len(llm.metrics.costs) >= 1


def test_llm_latency_tracking(default_config):
    """Test latency tracking functionality."""
    llm = default_config

    initial_count = len(llm.metrics.response_latencies)

    # Add some latency
    llm.metrics.add_response_latency(0.5, "test-response")

    assert len(llm.metrics.response_latencies) == initial_count + 1
    assert llm.metrics.response_latencies[-1].latency == 0.5


def test_llm_token_usage_tracking(default_config):
    """Test token usage tracking functionality."""
    llm = default_config

    initial_count = len(llm.metrics.token_usages)

    # Add some token usage
    llm.metrics.add_token_usage(
        prompt_tokens=10,
        completion_tokens=5,
        cache_read_tokens=2,
        cache_write_tokens=1,
        context_window=4096,
        response_id="test-response",
    )

    assert len(llm.metrics.token_usages) == initial_count + 1

    # Check accumulated token usage
    accumulated = llm.metrics.accumulated_token_usage
    assert accumulated.prompt_tokens >= 10
    assert accumulated.completion_tokens >= 5


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_llm_completion_with_custom_params(mock_completion, default_config):
    """Test LLM completion with custom parameters."""
    mock_response = create_mock_response("Custom response")
    mock_completion.return_value = mock_response

    # Create config with custom parameters
    custom_config = LLM(
        usage_id="test-llm",
        model="gpt-4o",
        api_key=SecretStr("test_key"),
        temperature=0.8,
        max_output_tokens=500,
        top_p=0.9,
    )

    llm = custom_config

    messages = [
        Message(role="user", content=[TextContent(text="Hello with custom params")])
    ]
    response = llm.completion(messages=messages)

    # Check that response is a LLMResponse with expected properties
    assert response.raw_response == mock_response
    assert response.message.role == "assistant"
    assert isinstance(response.message.content[0], TextContent)
    assert response.message.content[0].text == "Custom response"
    mock_completion.assert_called_once()

    # Verify that custom parameters were used in the call
    call_kwargs = mock_completion.call_args[1]
    assert call_kwargs.get("temperature") == 0.8
    assert call_kwargs.get("max_completion_tokens") == 500
    assert call_kwargs.get("top_p") == 0.9


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_llm_completion_non_function_call_mode(mock_completion):
    """Test LLM completion with non-function call mode (prompt-based tool calling)."""
    # Create a mock response that looks like a non-function call response
    # but contains tool usage in text format
    mock_response = create_mock_response(
        "I'll help you with that.\n"
        "<function=test_tool>\n"
        "<parameter=param>test_value</parameter>\n"
        "</function>"
    )
    mock_completion.return_value = mock_response

    # Create LLM with native_tool_calling explicitly set to False
    # This forces the LLM to use prompt-based tool calling instead of native FC
    llm = LLM(
        usage_id="test-llm",
        model="gpt-4o",
        api_key=SecretStr("test_key"),
        # This is the key setting for non-function call mode
        native_tool_calling=False,
        num_retries=2,
        retry_min_wait=1,
        retry_max_wait=2,
    )

    # Verify that function calling is not active
    assert not llm.native_tool_calling

    # Test completion with tools - this should trigger the non-function call path
    messages = [
        Message(
            role="user",
            content=[TextContent(text="Use the test tool with param 'test_value'")],
        )
    ]

    tools = list(_MockTool.create())

    # Verify that tools should be mocked (non-function call path)
    cc_tools = [t.to_openai_tool(add_security_risk_prediction=False) for t in tools]
    assert llm.should_mock_tool_calls(cc_tools)

    # Call completion - this should go through the prompt-based tool calling path
    response = llm.completion(messages=messages, tools=tools)

    # Verify the response
    assert response is not None
    mock_completion.assert_called_once()
    # And that post-response conversion produced a tool_call
    # Access message through LLMResponse interface
    msg = response.message
    # Guard for optional attribute: treat None as failure explicitly
    assert getattr(msg, "tool_calls", None) is not None, (
        "Expected tool_calls after post-mock"
    )
    # At this point, tool_calls should be non-None; assert explicitly
    assert msg.tool_calls is not None
    tc = msg.tool_calls[0]

    assert tc.name == "test_tool"
    # Ensure function-call markup was stripped from assistant content
    if msg.content:
        for content_item in msg.content:
            if isinstance(content_item, TextContent):
                assert "<function=" not in content_item.text

    # Verify that the call was made without native tools parameter
    # (since we're using prompt-based tool calling)
    call_kwargs = mock_completion.call_args[1]
    # In non-function call mode, tools should not be passed to the underlying LLM
    assert call_kwargs.get("tools") is None

    # Verify that the messages were modified for prompt-based tool calling
    call_messages = mock_completion.call_args[1]["messages"]
    # The messages should be different from the original due to prompt modification
    assert len(call_messages) >= len(messages)


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_llm_completion_function_call_vs_non_function_call_mode(mock_completion):
    """Test the difference between function call mode and non-function call mode."""
    mock_response = create_mock_response("Test response")
    mock_completion.return_value = mock_response

    tools = list(_MockTool.create())
    messages = [Message(role="user", content=[TextContent(text="Use the test tool")])]

    # Test with native function calling enabled (default behavior for gpt-4o)
    llm_native = LLM(
        usage_id="test-llm",
        model="gpt-4o",
        api_key=SecretStr("test_key"),
        native_tool_calling=True,  # Explicitly enable native function calling
        num_retries=2,
        retry_min_wait=1,
        retry_max_wait=2,
    )

    # Verify function calling is active
    assert llm_native.native_tool_calling
    # Should not mock tools when native function calling is active

    # Test with native function calling disabled
    llm_non_native = LLM(
        usage_id="test-llm",
        model="gpt-4o",
        api_key=SecretStr("test_key"),
        native_tool_calling=False,  # Explicitly disable native function calling
        num_retries=2,
        retry_min_wait=1,
        retry_max_wait=2,
    )

    # Verify function calling is not active
    assert not llm_non_native.native_tool_calling

    # Call both and verify different behavior
    mock_completion.reset_mock()
    response_native = llm_native.completion(messages=messages, tools=tools)
    native_call_kwargs = mock_completion.call_args[1]

    mock_completion.reset_mock()
    response_non_native = llm_non_native.completion(messages=messages, tools=tools)
    non_native_call_kwargs = mock_completion.call_args[1]

    # Both should return LLMResponse responses
    assert response_native.raw_response == mock_response
    assert response_native.message.role == "assistant"
    assert response_non_native.raw_response == mock_response
    assert response_non_native.message.role == "assistant"

    # But the underlying calls should be different:
    # Native mode should pass tools to the LLM
    assert isinstance(native_call_kwargs.get("tools"), list)
    assert native_call_kwargs["tools"][0]["type"] == "function"
    assert native_call_kwargs["tools"][0]["function"]["name"] == "test_tool"

    # Non-native mode should not pass tools (they're handled via prompts)
    assert non_native_call_kwargs.get("tools") is None


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_llm_streaming_preserves_cache_read_tokens(mock_completion):
    """Test that cache_read_tokens from prompt_tokens_details survive streaming.

    Regression test for: when streaming through a LiteLLM proxy, the proxy
    sends a final usage-only chunk (empty choices) with prompt_tokens_details
    including cached_tokens.  If the SDK doesn't request
    stream_options={"include_usage": True}, litellm's streaming handler
    silently discards this chunk and falls back to calculate_total_usage()
    which only keeps prompt_tokens/completion_tokens — losing
    prompt_tokens_details.cached_tokens entirely.

    This test creates realistic streaming chunks (as sent by a LiteLLM proxy)
    including a usage-only final chunk with cached_tokens=4000 and lets the
    real stream_chunk_builder reassemble them.  It verifies:
    1. stream_options={"include_usage": True} is passed to litellm_completion
    2. cache_read_tokens is correctly reported in the response metrics
    """
    # --- Simulate chunks as sent by a LiteLLM proxy ---
    content_chunk = ModelResponseStream(
        id="chatcmpl-test",
        choices=[
            StreamingChoices(
                finish_reason=None,
                index=0,
                delta=Delta(content="Hello world", role="assistant"),
            )
        ],
        created=1234567890,
        model="minimax/MiniMax-M2.5",
        object="chat.completion.chunk",
    )

    finish_chunk = ModelResponseStream(
        id="chatcmpl-test",
        choices=[
            StreamingChoices(
                finish_reason="stop",
                index=0,
                delta=Delta(content=None, role=None),
            )
        ],
        created=1234567890,
        model="minimax/MiniMax-M2.5",
        object="chat.completion.chunk",
    )

    # Final usage-only chunk (empty choices) — this is the chunk the proxy
    # sends when stream_options={"include_usage": True} is set upstream.
    usage_chunk = ModelResponseStream(
        id="chatcmpl-test",
        choices=[],
        created=1234567890,
        model="minimax/MiniMax-M2.5",
        object="chat.completion.chunk",
        usage=Usage(
            prompt_tokens=5000,
            completion_tokens=100,
            total_tokens=5100,
            prompt_tokens_details=PromptTokensDetailsWrapper(cached_tokens=4000),
        ),
    )

    mock_stream = MagicMock(spec=CustomStreamWrapper)
    mock_stream.__iter__.return_value = iter([content_chunk, finish_chunk, usage_chunk])
    mock_completion.return_value = mock_stream

    llm = LLM(
        usage_id="test-llm",
        model="minimax/MiniMax-M2.5",
        api_key=SecretStr("test_key"),
        num_retries=2,
        retry_min_wait=1,
        retry_max_wait=2,
    )

    received_chunks = []
    messages = [Message(role="user", content=[TextContent(text="Hello")])]
    response = llm.completion(
        messages=messages, stream=True, on_token=received_chunks.append
    )

    # The usage-only chunk must reach the SDK (not be discarded)
    assert len(received_chunks) == 3

    # stream_chunk_builder must preserve prompt_tokens_details.
    # ModelResponse stores 'usage' as an extra (dynamic) field, so pyright
    # cannot see it statically — cast to Any for attribute access.
    raw_resp: Any = response.raw_response
    assert raw_resp.usage is not None
    assert raw_resp.usage.prompt_tokens == 5000
    assert raw_resp.usage.completion_tokens == 100
    assert raw_resp.usage.prompt_tokens_details is not None
    assert raw_resp.usage.prompt_tokens_details.cached_tokens == 4000

    # Telemetry must record cache_read_tokens from prompt_tokens_details
    acc = response.metrics.accumulated_token_usage
    assert acc is not None
    assert acc.cache_read_tokens == 4000

    # Verify stream_options={"include_usage": True} was passed to litellm
    call_kwargs = mock_completion.call_args
    assert call_kwargs is not None
    actual_stream_options = call_kwargs.kwargs.get("stream_options") or call_kwargs[
        1
    ].get("stream_options")
    assert actual_stream_options == {"include_usage": True}, (
        f"Expected stream_options={{include_usage: True}}, got {actual_stream_options}"
    )


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_completion_retries_without_caching_on_prompt_cache_too_small(
    mock_completion,
):
    """When Vertex AI rejects caching due to small content, retry without cache."""
    from litellm.exceptions import BadRequestError

    # First call raises the "cache too small" error, second succeeds
    cache_error = BadRequestError(
        (
            "Vertex_aiException BadRequestError - "
            '{"error":{"code":400,'
            '"message":"The cached content is of 1171 tokens. '
            'The minimum token count to start caching is 4096.",'
            '"status":"INVALID_ARGUMENT"}}'
        ),
        model="gemini-3.5-flash",
        llm_provider="vertex_ai",
    )
    mock_response = create_mock_response("Retry succeeded")
    mock_completion.side_effect = [cache_error, mock_response]

    llm = LLM(
        model="claude-sonnet-4-20250514",
        api_key=SecretStr("test_key"),
        usage_id="test-llm",
        caching_prompt=True,
        num_retries=2,
        retry_min_wait=1,
        retry_max_wait=2,
    )

    messages = [Message(role="user", content=[TextContent(text="Hello")])]
    # Pass a kwarg via **kwargs to verify _caller_kwargs preservation on retry.
    response = llm.completion(messages=messages, metadata={"trace": "sync"})

    # Should succeed after retry without caching
    assert response.raw_response == mock_response
    # Two calls: first with cache (fails), second without cache (succeeds)
    assert mock_completion.call_count == 2

    # The first call SHOULD have cache_control markers
    first_call_kwargs = mock_completion.call_args_list[0].kwargs
    first_messages = first_call_kwargs.get("messages", [])
    first_has_cache = any(
        "cache_control" in str(block)
        for msg in first_messages
        for block in (
            msg.get("content", []) if isinstance(msg.get("content"), list) else []
        )
    )
    assert first_has_cache, "First call should include cache_control markers"

    # The second call should NOT have cache_control markers
    second_call_kwargs = mock_completion.call_args_list[1].kwargs
    second_messages = second_call_kwargs.get("messages", [])
    second_has_cache = any(
        "cache_control" in str(block)
        for msg in second_messages
        for block in (
            msg.get("content", []) if isinstance(msg.get("content"), list) else []
        )
    )
    assert not second_has_cache, "Retry should not include cache_control markers"

    # Caller kwargs preserved on the retry — without _caller_kwargs the retry
    # would silently drop them.
    assert second_call_kwargs.get("metadata") == {"trace": "sync"}


@pytest.mark.asyncio
@patch("openhands.sdk.llm.llm.litellm_acompletion", new_callable=AsyncMock)
async def test_acompletion_retries_without_caching_on_prompt_cache_too_small(
    mock_acompletion,
):
    """Async version of the sync prompt-cache-too-small retry test.

    When Vertex AI rejects caching due to small content, acompletion() should
    retry without prompt caching while preserving caller kwargs. Mirrors
    test_completion_retries_without_caching_on_prompt_cache_too_small.
    """
    from litellm.exceptions import BadRequestError

    cache_error = BadRequestError(
        (
            "Vertex_aiException BadRequestError - "
            '{"error":{"code":400,'
            '"message":"The cached content is of 1171 tokens. '
            'The minimum token count to start caching is 4096.",'
            '"status":"INVALID_ARGUMENT"}}'
        ),
        model="gemini-3.5-flash",
        llm_provider="vertex_ai",
    )
    mock_response = create_mock_response("Retry succeeded")
    mock_acompletion.side_effect = [cache_error, mock_response]

    llm = LLM(
        model="claude-sonnet-4-20250514",
        api_key=SecretStr("test_key"),
        usage_id="test-llm",
        caching_prompt=True,
        num_retries=2,
        retry_min_wait=1,
        retry_max_wait=2,
    )

    messages = [Message(role="user", content=[TextContent(text="Hello")])]
    # Pass a kwarg via **kwargs to verify _caller_kwargs preservation on retry.
    response = await llm.acompletion(messages=messages, metadata={"trace": "abc"})

    # Should succeed after retry without caching
    assert response.raw_response == mock_response
    # Two calls: first with cache (fails), second without cache (succeeds)
    assert mock_acompletion.call_count == 2

    # The first call SHOULD have cache_control markers
    first_call_kwargs = mock_acompletion.call_args_list[0].kwargs
    first_messages = first_call_kwargs.get("messages", [])
    first_has_cache = any(
        "cache_control" in str(block)
        for msg in first_messages
        for block in (
            msg.get("content", []) if isinstance(msg.get("content"), list) else []
        )
    )
    assert first_has_cache, "First call should include cache_control markers"

    # The second call should NOT have cache_control markers
    second_call_kwargs = mock_acompletion.call_args_list[1].kwargs
    second_messages = second_call_kwargs.get("messages", [])
    second_has_cache = any(
        "cache_control" in str(block)
        for msg in second_messages
        for block in (
            msg.get("content", []) if isinstance(msg.get("content"), list) else []
        )
    )
    assert not second_has_cache, "Retry should not include cache_control markers"

    # Caller kwargs preserved on the retry — without _caller_kwargs the retry
    # would silently drop them.
    assert second_call_kwargs.get("metadata") == {"trace": "abc"}


# ---------------------------------------------------------------------------
# Streaming path tolerance: the SDK must accept any iterable of
# ``ModelResponseStream`` chunks, not only ``litellm.CustomStreamWrapper``.
# Third-party litellm wrappers (e.g. lmnr's instrumentor in versions inside the
# pinned range) can swap the container type for streaming calls, which used to
# trip the assert in ``_transport_call`` / ``_atransport_call`` (issue #3972).
# ---------------------------------------------------------------------------


def _make_streaming_chunks(text: str = "Hello world!"):
    """Build the three-chunk ``ModelResponseStream`` sequence used in tests."""
    chunks = [
        ModelResponseStream(
            id="chatcmpl-test",
            choices=[
                StreamingChoices(
                    finish_reason=None,
                    index=0,
                    delta=Delta(content="Hello", role="assistant"),
                )
            ],
            created=1234567890,
            model="gpt-4o",
            object="chat.completion.chunk",
        ),
        ModelResponseStream(
            id="chatcmpl-test",
            choices=[
                StreamingChoices(
                    finish_reason=None,
                    index=0,
                    delta=Delta(content=" world!", role=None),
                )
            ],
            created=1234567890,
            model="gpt-4o",
            object="chat.completion.chunk",
        ),
        ModelResponseStream(
            id="chatcmpl-test",
            choices=[
                StreamingChoices(
                    finish_reason="stop",
                    index=0,
                    delta=Delta(content=None, role=None),
                )
            ],
            created=1234567890,
            model="gpt-4o",
            object="chat.completion.chunk",
        ),
    ]
    assert "".join((c.choices[0].delta.content or "") for c in chunks) == text
    return chunks


@patch("openhands.sdk.llm.llm.litellm_completion")
@patch("openhands.sdk.llm.llm.litellm.stream_chunk_builder")
def test_streaming_accepts_plain_iterator(mock_stream_builder, mock_completion):
    """A sync iterator (no ``CustomStreamWrapper``) must still drive streaming.

    Regression test for issue #3972: ``_transport_call`` used to assert
    ``isinstance(ret, CustomStreamWrapper)``; when lmnr's litellm
    instrumentation replaced the wrapper with a plain generator, the assert
    failed before any chunk could be processed.
    """
    chunks = _make_streaming_chunks()
    mock_completion.return_value = iter(chunks)
    mock_stream_builder.return_value = create_mock_response("Hello world!")

    llm = LLM(
        usage_id="test-llm",
        model="gpt-4o",
        api_key=SecretStr("test_key"),
        num_retries=2,
        retry_min_wait=1,
        retry_max_wait=2,
    )

    received: list[ModelResponseStream] = []
    response = llm.completion(
        messages=[Message(role="user", content=[TextContent(text="Hi")])],
        stream=True,
        on_token=received.append,
    )

    assert received == chunks
    mock_stream_builder.assert_called_once()
    assert response.message.role == "assistant"


@pytest.mark.asyncio
@patch("openhands.sdk.llm.llm.litellm_acompletion", new_callable=AsyncMock)
@patch("openhands.sdk.llm.llm.litellm.stream_chunk_builder")
async def test_streaming_accepts_async_generator(mock_stream_builder, mock_acompletion):
    """An async generator (not ``CustomStreamWrapper``) must still drive streaming.

    Mirrors the lmnr wrapper's exact behavior from issue #3972: the wrapped
    call returns ``process_streaming_coroutine()`` -- an ``async_generator``
    object -- instead of ``CustomStreamWrapper``. The SDK must iterate it
    transparently.
    """

    async def _chunks():
        for chunk in _make_streaming_chunks():
            yield chunk

    mock_acompletion.return_value = _chunks()
    mock_stream_builder.return_value = create_mock_response("Hello world!")

    llm = LLM(
        usage_id="test-llm",
        model="gpt-4o",
        api_key=SecretStr("test_key"),
        num_retries=2,
        retry_min_wait=1,
        retry_max_wait=2,
    )

    received: list[ModelResponseStream] = []
    response = await llm.acompletion(
        messages=[Message(role="user", content=[TextContent(text="Hi")])],
        stream=True,
        on_token=received.append,
    )

    assert len(received) == 3
    mock_stream_builder.assert_called_once()
    assert response.message.role == "assistant"


@pytest.mark.asyncio
@patch("openhands.sdk.llm.llm.litellm_acompletion", new_callable=AsyncMock)
@patch("openhands.sdk.llm.llm.litellm.stream_chunk_builder")
async def test_streaming_accepts_sync_generator_in_async_path(
    mock_stream_builder, mock_acompletion
):
    """A sync generator returned from the async transport path must work.

    Regression test for Engel's review comment on PR #3975: lmnr 0.7.47's
    litellm wrapper wraps ``litellm.completion`` (sync) and the resulting
    sync generator propagates back through ``litellm_acompletion``. The
    awaited value is therefore a plain ``generator`` (no ``__aiter__``)
    rather than an async generator. ``_atransport_call`` must detect this
    at runtime and iterate via plain ``for`` instead of ``async for``.
    """
    chunks = _make_streaming_chunks()

    def _return_sync_generator(*args, **kwargs):
        # ``await litellm_acompletion(...)`` evaluates to this value in
        # the lmnr-async case — a plain sync generator.
        return (c for c in chunks)

    mock_acompletion.side_effect = _return_sync_generator
    mock_stream_builder.return_value = create_mock_response("Hello world!")

    llm = LLM(
        usage_id="test-llm",
        model="gpt-4o",
        api_key=SecretStr("test_key"),
        num_retries=2,
        retry_min_wait=1,
        retry_max_wait=2,
    )

    received: list[ModelResponseStream] = []
    response = await llm.acompletion(
        messages=[Message(role="user", content=[TextContent(text="Hi")])],
        stream=True,
        on_token=received.append,
    )

    assert received == chunks
    mock_stream_builder.assert_called_once()
    assert response.message.role == "assistant"


def _priced_chat_response(
    *,
    content: str | None = None,
    tool_calls: list[ChatCompletionMessageToolCall] | None = None,
    response_id: str = "resp-1",
    prompt_tokens: int = 100,
    completion_tokens: int = 20,
) -> ModelResponse:
    return ModelResponse(
        id=response_id,
        model="gpt-4o",
        object="chat.completion",
        created=1,
        choices=[
            Choices(
                index=0,
                finish_reason="tool_calls" if tool_calls else "stop",
                message=LiteLLMMessage(
                    role="assistant",
                    content=content,
                    tool_calls=tool_calls,
                ),
            )
        ],
        usage=Usage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        ),
    )


def _priced_llm(
    *,
    native_tool_calling: bool,
    model: str = "gpt-4o",
    log_completions_to_file: bool = False,
) -> LLM:
    return LLM(
        model=model,
        api_key=SecretStr("x"),
        native_tool_calling=native_tool_calling,
        num_retries=0,
        input_cost_per_token=0.001,
        output_cost_per_token=0.002,
        log_completions_to_file=log_completions_to_file,
    )


@pytest.mark.parametrize(
    "bad_content",
    [
        pytest.param(
            "<function=no_such_tool><parameter=x>1</parameter></function>",
            id="unknown_tool",
        ),
        pytest.param(
            "<function=test_tool><parameter=bad_param>1</parameter></function>",
            id="invalid_parameter",
        ),
    ],
)
def test_non_native_malformed_tool_call_records_metrics_sync(bad_content: str):
    llm = _priced_llm(native_tool_calling=False)
    bad_response = _priced_chat_response(content=bad_content, response_id="bad-sync")
    messages = [
        Message(role="system", content=[TextContent(text="sys")]),
        Message(role="user", content=[TextContent(text="hi")]),
    ]

    with (
        patch("openhands.sdk.llm.llm.litellm_completion", return_value=bad_response),
        pytest.raises(FunctionCallValidationError),
    ):
        llm.completion(messages=messages, tools=list(_MockTool.create()))

    assert len(llm.metrics.token_usages) == 1
    assert llm.metrics.token_usages[0].prompt_tokens == 100
    assert llm.metrics.token_usages[0].completion_tokens == 20
    assert llm.metrics.accumulated_cost == pytest.approx(0.14)
    assert len(llm.metrics.response_latencies) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "bad_content",
    [
        pytest.param(
            "<function=no_such_tool><parameter=x>1</parameter></function>",
            id="unknown_tool",
        ),
        pytest.param(
            "<function=test_tool><parameter=bad_param>1</parameter></function>",
            id="invalid_parameter",
        ),
    ],
)
async def test_non_native_malformed_tool_call_records_metrics_async(bad_content: str):
    llm = _priced_llm(native_tool_calling=False)
    bad_response = _priced_chat_response(content=bad_content, response_id="bad-async")
    messages = [
        Message(role="system", content=[TextContent(text="sys")]),
        Message(role="user", content=[TextContent(text="hi")]),
    ]

    with (
        patch(
            "openhands.sdk.llm.llm.litellm_acompletion",
            new_callable=AsyncMock,
            return_value=bad_response,
        ),
        pytest.raises(FunctionCallValidationError),
    ):
        await llm.acompletion(messages=messages, tools=list(_MockTool.create()))

    assert len(llm.metrics.token_usages) == 1
    assert llm.metrics.token_usages[0].prompt_tokens == 100
    assert llm.metrics.token_usages[0].completion_tokens == 20
    assert llm.metrics.accumulated_cost == pytest.approx(0.14)
    assert len(llm.metrics.response_latencies) == 1


def test_non_native_valid_tool_call_records_metrics_once():
    llm = _priced_llm(native_tool_calling=False, log_completions_to_file=True)
    logged: list[dict[str, Any]] = []
    llm.telemetry.set_log_completions_callback(
        lambda _name, payload: logged.append(json.loads(payload))
    )
    good_response = _priced_chat_response(
        content="<function=test_tool><parameter=param>value</parameter></function>",
        response_id="good-non-native",
    )
    messages = [
        Message(role="system", content=[TextContent(text="sys")]),
        Message(role="user", content=[TextContent(text="hi")]),
    ]

    with patch("openhands.sdk.llm.llm.litellm_completion", return_value=good_response):
        result = llm.completion(messages=messages, tools=list(_MockTool.create()))

    assert result.message.tool_calls
    assert result.message.tool_calls[0].name == "test_tool"
    assert len(llm.metrics.token_usages) == 1
    assert llm.metrics.accumulated_cost == pytest.approx(0.14)
    assert len(llm.metrics.response_latencies) == 1
    assert len(logged) == 1
    assert "raw_response" in logged[0]


def test_native_tool_calling_and_responses_api_record_metrics_once():
    messages = [
        Message(role="system", content=[TextContent(text="sys")]),
        Message(role="user", content=[TextContent(text="hi")]),
    ]

    native_llm = _priced_llm(native_tool_calling=True)
    native_resp = _priced_chat_response(
        tool_calls=[
            ChatCompletionMessageToolCall(
                id="call-1",
                type="function",
                function=Function(name="test_tool", arguments='{"param": "ok"}'),
            )
        ],
        response_id="native-1",
    )
    with patch("openhands.sdk.llm.llm.litellm_completion", return_value=native_resp):
        native_llm.completion(messages=messages, tools=list(_MockTool.create()))

    assert len(native_llm.metrics.token_usages) == 1
    assert native_llm.metrics.accumulated_cost == pytest.approx(0.14)
    assert len(native_llm.metrics.response_latencies) == 1

    responses_llm = _priced_llm(native_tool_calling=True, model="gpt-5-mini")
    responses_resp = ResponsesAPIResponse(
        id="resp-api-1",
        created_at=1,
        output=[
            ResponseOutputMessage(
                id="m1",
                type="message",
                role="assistant",
                status="completed",
                content=[
                    ResponseOutputText(type="output_text", text="hello", annotations=[])
                ],
            )
        ],
        parallel_tool_calls=False,
        tool_choice="auto",
        top_p=None,
        tools=[],
        usage=ResponseAPIUsage(input_tokens=100, output_tokens=20, total_tokens=120),
        instructions="",
        status="completed",
    )
    with patch("openhands.sdk.llm.llm.litellm_responses", return_value=responses_resp):
        responses_llm.responses(messages=messages)

    assert len(responses_llm.metrics.token_usages) == 1
    assert responses_llm.metrics.accumulated_cost == pytest.approx(0.14)
    assert len(responses_llm.metrics.response_latencies) == 1


def test_conversation_records_malformed_and_valid_non_native_tool_calls(tmp_path):
    llm = _priced_llm(native_tool_calling=False)
    malformed = _priced_chat_response(
        content="<function=no_such_tool><parameter=x>1</parameter></function>",
        response_id="conv-bad",
    )
    finish = _priced_chat_response(
        content="<function=finish><parameter=message>done</parameter></function>",
        response_id="conv-good",
    )
    agent = Agent(llm=llm, tools=[])
    conversation = LocalConversation(
        agent=agent,
        workspace=tmp_path,
        visualizer=None,
        delete_on_close=False,
    )
    try:
        with patch(
            "openhands.sdk.llm.llm.litellm_completion",
            side_effect=[malformed, finish],
        ):
            conversation.send_message("hi")
            conversation.run()
        combined = conversation.conversation_stats.get_combined_metrics()
        assert len(combined.token_usages) == 2
        assert len(combined.response_latencies) == 2
        assert combined.accumulated_cost == pytest.approx(0.28)
    finally:
        conversation.close()
