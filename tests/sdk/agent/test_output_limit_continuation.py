"""Unit tests for output-token-limit (finish_reason == 'length') continuation."""

from unittest.mock import MagicMock

from litellm.types.llms.openai import ResponsesAPIResponse
from litellm.types.utils import Choices, Message as LiteLLMMessage, ModelResponse
from openai.types.responses.response import IncompleteDetails

from openhands.sdk.agent import Agent
from openhands.sdk.agent.response_dispatch import LLMResponseType
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import MessageEvent
from openhands.sdk.llm import LLM, LLMResponse, Message, MessageToolCall, TextContent
from openhands.sdk.llm.utils.metrics import MetricsSnapshot, TokenUsage


def _chat_response(
    text: str = "partial output...",
    finish_reason: str = "length",
    tool_calls: list[MessageToolCall] | None = None,
    reasoning_content: str | None = None,
) -> LLMResponse:
    raw = ModelResponse(
        id="chatcmpl-test",
        choices=[
            Choices(
                finish_reason=finish_reason,
                index=0,
                message=LiteLLMMessage(role="assistant", content=text),
            )
        ],
        created=0,
        model="test-model",
        object="chat.completion",
    )
    return LLMResponse(
        message=Message(
            role="assistant",
            content=[TextContent(text=text)] if text else [],
            tool_calls=tool_calls,
            reasoning_content=reasoning_content,
        ),
        metrics=MetricsSnapshot(
            model_name="test-model",
            accumulated_cost=0.0,
            accumulated_token_usage=TokenUsage(),
        ),
        raw_response=raw,
    )


def _mock_conv_and_state() -> tuple[MagicMock, MagicMock]:
    state = MagicMock()
    state.execution_status = ConversationExecutionStatus.RUNNING
    state.transition = MagicMock()
    state.secret_registry.mask_secrets_in_output.side_effect = lambda s: s
    conv = MagicMock()
    conv.state = state
    return conv, state


def test_llm_response_finish_reason_and_is_truncated_chat() -> None:
    length_resp = _chat_response(finish_reason="length")
    assert length_resp.finish_reason == "length"
    assert length_resp.is_truncated is True

    stop_resp = _chat_response(finish_reason="stop")
    assert stop_resp.finish_reason == "stop"
    assert stop_resp.is_truncated is False


def test_llm_response_is_truncated_responses_api() -> None:
    raw = ResponsesAPIResponse(
        id="resp-trunc",
        created_at=0,
        error=None,
        incomplete_details=IncompleteDetails(reason="max_output_tokens"),
        instructions=None,
        metadata={},
        model="test-model",
        object="response",
        output=[],
        parallel_tool_calls=True,
        temperature=None,
        tool_choice="auto",
        tools=[],
        top_p=None,
        status="incomplete",
    )
    resp = LLMResponse(
        message=Message(role="assistant", content=[TextContent(text="cut off")]),
        metrics=MetricsSnapshot(
            model_name="test-model",
            accumulated_cost=0.0,
            accumulated_token_usage=TokenUsage(),
        ),
        raw_response=raw,
    )
    assert resp.finish_reason == "max_output_tokens"
    assert resp.is_truncated is True


def test_content_response_continues_on_length_up_to_cap() -> None:
    agent = Agent(llm=LLM(model="test-model", usage_id="test"), tools=[])
    conv, state = _mock_conv_and_state()
    events: list[object] = []

    # First two truncated responses must inject an output-limit nudge and keep running.
    for expected_count in (1, 2):
        resp = _chat_response(finish_reason="length")
        agent._handle_content_response(
            message=resp.message,
            llm_response=resp,
            conversation=conv,
            state=state,
            on_event=events.append,
        )
        assert agent._consecutive_truncations == expected_count
        state.transition.assert_not_called()
        assert isinstance(events[-1], MessageEvent)
        assert events[-1].source == "environment"
        part = events[-1].llm_message.content[0]
        assert isinstance(part, TextContent)
        assert "output token limit" in part.text

    # Third consecutive truncated response must stop cleanly and reset the counter.
    resp3 = _chat_response(finish_reason="length")
    agent._handle_content_response(
        message=resp3.message,
        llm_response=resp3,
        conversation=conv,
        state=state,
        on_event=events.append,
    )
    assert agent._consecutive_truncations == 0
    state.transition.assert_called_once_with(
        ConversationExecutionStatus.FINISHED, "agent replied with a message"
    )


def test_non_truncated_finish_resets_consecutive_truncation_counter() -> None:
    agent = Agent(llm=LLM(model="test-model", usage_id="test"), tools=[])
    conv, state = _mock_conv_and_state()
    events: list[object] = []

    resp1 = _chat_response(finish_reason="length")
    agent._handle_content_response(
        message=resp1.message,
        llm_response=resp1,
        conversation=conv,
        state=state,
        on_event=events.append,
    )
    assert agent._consecutive_truncations == 1

    # A normal non-truncated content response resets the counter and finishes.
    resp2 = _chat_response(text="All done.", finish_reason="stop")
    agent._handle_content_response(
        message=resp2.message,
        llm_response=resp2,
        conversation=conv,
        state=state,
        on_event=events.append,
    )
    assert agent._consecutive_truncations == 0
    state.transition.assert_called_once()


def test_reasoning_only_truncated_response_respects_continuation_cap() -> None:
    agent = Agent(llm=LLM(model="test-model", usage_id="test"), tools=[])
    conv, state = _mock_conv_and_state()
    events: list[object] = []

    for expected_count in (1, 2):
        resp = _chat_response(
            text="",
            finish_reason="length",
            reasoning_content="Deep chain of thought that hit the cap...",
        )
        agent._handle_no_content_response(
            message=resp.message,
            llm_response=resp,
            conversation=conv,
            state=state,
            on_event=events.append,
            response_type=LLMResponseType.REASONING_ONLY,
        )
        assert agent._consecutive_truncations == expected_count
        state.transition.assert_not_called()
        assert isinstance(events[-1], MessageEvent)
        part = events[-1].llm_message.content[0]
        assert isinstance(part, TextContent)
        assert "output token limit" in part.text

    # Third consecutive truncated no-content response stops cleanly.
    resp3 = _chat_response(
        text="",
        finish_reason="length",
        reasoning_content="Still truncated...",
    )
    agent._handle_no_content_response(
        message=resp3.message,
        llm_response=resp3,
        conversation=conv,
        state=state,
        on_event=events.append,
        response_type=LLMResponseType.REASONING_ONLY,
    )
    assert agent._consecutive_truncations == 0
    state.transition.assert_called_once_with(
        ConversationExecutionStatus.FINISHED,
        "agent hit output token limit repeatedly",
    )


def test_truncated_tool_call_accumulates_and_normal_tool_call_resets() -> None:
    agent = Agent(llm=LLM(model="test-model", usage_id="test"), tools=[])
    conv, state = _mock_conv_and_state()
    state.confirmation_policy = None
    events: list[object] = []

    # First truncated content turn -> count = 1.
    resp1 = _chat_response(finish_reason="length")
    agent._handle_content_response(
        message=resp1.message,
        llm_response=resp1,
        conversation=conv,
        state=state,
        on_event=events.append,
    )
    assert agent._consecutive_truncations == 1

    # A truncated tool-call turn increments rather than resetting -> count = 2.
    trunc_tc = _chat_response(
        text="",
        finish_reason="length",
        tool_calls=[
            MessageToolCall(
                id="tc-trunc", name="missing", arguments="{}", origin="completion"
            )
        ],
    )
    agent._get_action_event = MagicMock(return_value=None)  # type: ignore[method-assign]
    agent._handle_tool_calls(
        message=trunc_tc.message,
        llm_response=trunc_tc,
        conversation=conv,
        state=state,
        on_event=events.append,
    )
    assert agent._consecutive_truncations == 2

    # Next truncated content turn hits the cap and transitions to FINISHED.
    resp3 = _chat_response(finish_reason="length")
    agent._handle_content_response(
        message=resp3.message,
        llm_response=resp3,
        conversation=conv,
        state=state,
        on_event=events.append,
    )
    assert agent._consecutive_truncations == 0
    state.transition.assert_called_once()

    # Non-truncated tool call resets a prior truncation count.
    agent._consecutive_truncations = 1
    ok_tc = _chat_response(
        text="",
        finish_reason="tool_calls",
        tool_calls=[
            MessageToolCall(
                id="tc-ok", name="missing", arguments="{}", origin="completion"
            )
        ],
    )
    agent._handle_tool_calls(
        message=ok_tc.message,
        llm_response=ok_tc,
        conversation=conv,
        state=state,
        on_event=events.append,
    )
    assert agent._consecutive_truncations == 0
