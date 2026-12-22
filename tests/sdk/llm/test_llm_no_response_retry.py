from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from litellm.responses.streaming_iterator import (
    ResponsesAPIStreamingIterator,
    SyncResponsesAPIStreamingIterator,
)
from litellm.types.llms.openai import (
    ResponseAPIUsage,
    ResponseCompletedEvent,
    ResponsesAPIResponse,
    ResponsesAPIStreamEvents,
)
from litellm.types.utils import (
    Choices,
    Delta,
    Message as LiteLLMMessage,
    ModelResponse,
    ModelResponseStream,
    StreamingChoices,
    Usage,
)
from openai.types.responses import ResponseOutputMessage, ResponseOutputText
from pydantic import SecretStr

from openhands.sdk.llm import LLM, LLMResponse, Message, ReasoningItemModel, TextContent
from openhands.sdk.llm.exceptions import LLMNoResponseError


def create_mock_response(
    content: str = "ok", response_id: str = "r-1"
) -> ModelResponse:
    return ModelResponse(
        id=response_id,
        choices=[
            Choices(
                finish_reason="stop",
                index=0,
                message=LiteLLMMessage(content=content, role="assistant"),
            )
        ],
        created=1,
        model="gpt-4o",
        object="chat.completion",
        system_fingerprint="t",
        usage=Usage(prompt_tokens=1, completion_tokens=1, total_tokens=2),
    )


def create_empty_choices_response(response_id: str = "empty-1") -> ModelResponse:
    return ModelResponse(
        id=response_id,
        choices=[],  # triggers LLMNoResponseError inside retry boundary
        created=1,
        model="gpt-4o",
        object="chat.completion",
        usage=Usage(prompt_tokens=1, completion_tokens=0, total_tokens=1),
    )


def create_content_free_response(response_id: str = "empty-content-1") -> ModelResponse:
    """HTTP-200 response whose only choice has no content, tool calls or reasoning."""
    return ModelResponse(
        id=response_id,
        choices=[
            Choices(
                finish_reason="stop",
                index=0,
                message=LiteLLMMessage(content="", role="assistant"),
            )
        ],
        created=1,
        model="gpt-4o",
        object="chat.completion",
        usage=Usage(prompt_tokens=1, completion_tokens=0, total_tokens=1),
    )


def create_reasoning_only_response(
    reasoning: str = "Let me think about this...",
    *,
    finish_reason: str = "stop",
) -> ModelResponse:
    msg = LiteLLMMessage(content="", role="assistant")
    msg.reasoning_content = reasoning
    return ModelResponse(
        id="reasoning-1",
        choices=[Choices(finish_reason=finish_reason, index=0, message=msg)],
        created=1,
        model="gpt-4o",
        object="chat.completion",
        usage=Usage(
            prompt_tokens=1,
            completion_tokens=5,
            total_tokens=6,
            completion_tokens_details={"reasoning_tokens": 4},
        ),
    )


def create_stream_chunks(
    text: str, chunk_id: str = "chatcmpl-stream"
) -> list[ModelResponseStream]:
    """Chat-completion stream chunks whose reassembly carries ``text``."""
    deltas = [Delta(role="assistant", content="")]
    if text:
        deltas.append(Delta(content=text))
    deltas.append(Delta(content=""))
    return [
        ModelResponseStream(
            id=chunk_id,
            choices=[
                StreamingChoices(
                    index=0,
                    delta=delta,
                    finish_reason="stop" if i == len(deltas) - 1 else None,
                )
            ],
            created=1,
            model="gpt-4o",
        )
        for i, delta in enumerate(deltas)
    ]


def create_stream_reasoning_chunks(
    reasoning: str, chunk_id: str = "chatcmpl-stream-reasoning"
) -> list[ModelResponseStream]:
    deltas = [
        Delta(role="assistant", content="", reasoning_content=reasoning),
        Delta(content=""),
    ]
    return [
        ModelResponseStream(
            id=chunk_id,
            choices=[
                StreamingChoices(
                    index=0,
                    delta=delta,
                    finish_reason="stop" if i == len(deltas) - 1 else None,
                )
            ],
            created=1,
            model="gpt-4o",
        )
        for i, delta in enumerate(deltas)
    ]


@pytest.fixture
def base_llm() -> LLM:
    return LLM(
        usage_id="test-llm",
        model="gpt-4o",
        api_key=SecretStr("test_key"),
        num_retries=2,
        retry_min_wait=1,
        retry_max_wait=2,
        temperature=0.0,  # Explicitly set to test temperature bump behavior
    )


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_no_response_retries_then_succeeds(mock_completion, base_llm: LLM) -> None:
    mock_completion.side_effect = [
        create_empty_choices_response("empty-1"),
        create_mock_response("success"),
    ]

    resp = base_llm.completion(
        messages=[Message(role="user", content=[TextContent(text="hi")])]
    )

    assert isinstance(resp, LLMResponse)
    assert resp.message is not None
    assert mock_completion.call_count == 2  # initial + 1 retry


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_no_response_exhausts_retries_bubbles_llm_no_response(
    mock_completion, base_llm: LLM
) -> None:
    # Always return empty choices -> keeps raising LLMNoResponseError inside retry
    mock_completion.side_effect = [
        create_empty_choices_response("empty-1"),
        create_empty_choices_response("empty-2"),
    ]

    with pytest.raises(LLMNoResponseError):
        base_llm.completion(
            messages=[Message(role="user", content=[TextContent(text="hi")])]
        )

    # Tenacity runs function num_retries times total
    assert mock_completion.call_count == base_llm.num_retries


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_no_response_retry_bumps_temperature(mock_completion, base_llm: LLM) -> None:
    # Ensure we start at 0.0 to trigger bump to 1.0 on retry
    assert base_llm.temperature == 0.0

    mock_completion.side_effect = [
        create_empty_choices_response("empty-1"),
        create_mock_response("ok"),
    ]

    base_llm.completion(
        messages=[Message(role="user", content=[TextContent(text="hi")])]
    )

    # Verify that on the second call, temperature was bumped to 1.0 by RetryMixin
    assert mock_completion.call_count == 2
    # Grab kwargs from the second call
    _, second_kwargs = mock_completion.call_args_list[1]
    assert second_kwargs.get("temperature") == 1.0


# ------------------------------------------------------------------
# Content-free completion tests (#6085): HTTP-200 responses whose only
# choice has no text, no tool calls and no reasoning are retried.
# ------------------------------------------------------------------


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_content_free_response_retries_then_succeeds(
    mock_completion, base_llm: LLM
) -> None:
    mock_completion.side_effect = [
        create_content_free_response("empty-content-1"),
        create_mock_response("success"),
    ]

    resp = base_llm.completion(
        messages=[Message(role="user", content=[TextContent(text="hi")])]
    )

    assert isinstance(resp, LLMResponse)
    content = resp.message.content[0]
    assert isinstance(content, TextContent)
    assert content.text == "success"
    assert mock_completion.call_count == 2


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_content_free_response_exhausts_retries(mock_completion, base_llm: LLM) -> None:
    mock_completion.side_effect = [
        create_content_free_response("empty-content-1"),
        create_content_free_response("empty-content-2"),
    ]

    with pytest.raises(LLMNoResponseError):
        base_llm.completion(
            messages=[Message(role="user", content=[TextContent(text="hi")])]
        )

    assert mock_completion.call_count == base_llm.num_retries


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_length_capped_empty_response_is_not_retried(
    mock_completion, base_llm: LLM
) -> None:
    """An empty completion cut off by the token cap (finish_reason="length",
    e.g. the profile pre-flight ping with max_tokens=1) is deterministic and
    must be returned rather than retried."""
    capped = create_content_free_response("capped-1")
    capped.choices[0].finish_reason = "length"  # type: ignore[union-attr]
    mock_completion.return_value = capped

    resp = base_llm.completion(
        messages=[Message(role="user", content=[TextContent(text="hi")])],
        max_tokens=1,
    )

    assert isinstance(resp, LLMResponse)
    assert mock_completion.call_count == 1


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_reasoning_only_response_retries_then_succeeds(
    mock_completion, base_llm: LLM
) -> None:
    """Reasoning without usable content/tool calls is a provider failure and is
    retried inside the existing retry boundary with a temperature bump."""
    mock_completion.side_effect = [
        create_reasoning_only_response(),
        create_mock_response("success"),
    ]

    resp = base_llm.completion(
        messages=[Message(role="user", content=[TextContent(text="hi")])]
    )

    assert isinstance(resp, LLMResponse)
    content = resp.message.content[0]
    assert isinstance(content, TextContent)
    assert content.text == "success"
    assert mock_completion.call_count == 2
    _, second_kwargs = mock_completion.call_args_list[1]
    assert second_kwargs.get("temperature") == 1.0


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_reasoning_only_response_exhausts_retries_with_diagnostics(
    mock_completion, base_llm: LLM
) -> None:
    mock_completion.side_effect = [
        create_reasoning_only_response(reasoning="thought-1"),
        create_reasoning_only_response(reasoning="thought-2"),
    ]

    with pytest.raises(LLMNoResponseError) as exc_info:
        base_llm.completion(
            messages=[Message(role="user", content=[TextContent(text="hi")])]
        )

    message = str(exc_info.value)
    assert "carried reasoning but no usable content or tool calls" in message
    assert "finish_reason='stop'" in message
    assert "completion_tokens=5" in message
    assert "reasoning_tokens=4" in message
    assert mock_completion.call_count == base_llm.num_retries


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_reasoning_only_thinking_blocks_retries(mock_completion, base_llm: LLM) -> None:
    msg = LiteLLMMessage(content="", role="assistant")
    msg.thinking_blocks = [  # type: ignore[attr-defined]
        {"type": "thinking", "thinking": "Let me think", "signature": "sig-1"}
    ]
    thinking_resp = ModelResponse(
        id="thinking-1",
        choices=[Choices(finish_reason="stop", index=0, message=msg)],
        created=1,
        model="gpt-4o",
        object="chat.completion",
        usage=Usage(prompt_tokens=1, completion_tokens=5, total_tokens=6),
    )
    mock_completion.side_effect = [thinking_resp, create_mock_response("success")]

    resp = base_llm.completion(
        messages=[Message(role="user", content=[TextContent(text="hi")])]
    )

    assert isinstance(resp, LLMResponse)
    assert mock_completion.call_count == 2


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_reasoning_only_openrouter_details_retries(
    mock_completion, base_llm: LLM
) -> None:
    llm = base_llm.model_copy(update={"model": "openrouter/openai/gpt-4o"})
    msg = LiteLLMMessage(
        role="assistant",
        content="",
        reasoning_details=[{"type": "reasoning.text", "text": "x"}],
    )
    details_resp = ModelResponse(
        id="details-1",
        choices=[Choices(finish_reason="stop", index=0, message=msg)],
        created=1,
        model="gpt-4o",
        object="chat.completion",
        usage=Usage(prompt_tokens=1, completion_tokens=5, total_tokens=6),
    )
    mock_completion.side_effect = [details_resp, create_mock_response("success")]

    resp = llm.completion(
        messages=[Message(role="user", content=[TextContent(text="hi")])]
    )

    assert isinstance(resp, LLMResponse)
    assert mock_completion.call_count == 2


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_reasoning_only_responses_item_retries(
    mock_completion, base_llm: LLM, monkeypatch
) -> None:
    reasoning_item = ReasoningItemModel(id="ri-1", summary=["thinking"])
    real_from_chat = Message.from_llm_chat_message

    def from_chat_with_item(cls, message):
        if message.content == "" and not message.tool_calls:
            return Message(
                role="assistant",
                content=[],
                responses_reasoning_item=reasoning_item,
            )
        return real_from_chat(message)

    monkeypatch.setattr(
        Message, "from_llm_chat_message", classmethod(from_chat_with_item)
    )
    mock_completion.side_effect = [
        create_reasoning_only_response(),
        create_reasoning_only_response(),
    ]

    with pytest.raises(LLMNoResponseError, match="carried reasoning"):
        base_llm.completion(
            messages=[Message(role="user", content=[TextContent(text="hi")])]
        )

    assert mock_completion.call_count == base_llm.num_retries


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_reasoning_only_length_capped_response_retries(
    mock_completion, base_llm: LLM
) -> None:
    """A reasoning-only completion cut off by the output cap is a provider
    failure (the model spent its whole budget on reasoning), not a usable turn."""
    reasoning_resp = create_reasoning_only_response(finish_reason="length")
    mock_completion.side_effect = [reasoning_resp, create_mock_response("finished")]

    resp = base_llm.completion(
        messages=[Message(role="user", content=[TextContent(text="hi")])]
    )

    assert isinstance(resp, LLMResponse)
    assert resp.message is not None
    content = resp.message.content[0]
    assert isinstance(content, TextContent)
    assert content.text == "finished"
    assert mock_completion.call_count == 2


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_reasoning_only_stream_reassembled_and_retried(mock_completion) -> None:
    streaming_llm = LLM(
        usage_id="test-stream-chat-reasoning",
        model="gpt-4o",
        api_key=SecretStr("test_key"),
        num_retries=2,
        retry_min_wait=0,
        retry_max_wait=0,
        temperature=0.0,
        stream=True,
    )
    mock_completion.side_effect = [
        create_stream_reasoning_chunks("Let me think about this..."),
        create_stream_chunks("ok"),
    ]

    resp = streaming_llm.completion(
        messages=[Message(role="user", content=[TextContent(text="hi")])],
        on_token=lambda _chunk: None,
    )

    assert isinstance(resp, LLMResponse)
    assert resp.message is not None
    content = resp.message.content[0]
    assert isinstance(content, TextContent)
    assert content.text == "ok"
    assert mock_completion.call_count == 2


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_content_free_stream_reassembled_and_retried(mock_completion) -> None:
    """A chat stream that reassembles to a content-free completion is retried."""
    streaming_llm = LLM(
        usage_id="test-stream-chat",
        model="gpt-4o",
        api_key=SecretStr("test_key"),
        num_retries=2,
        retry_min_wait=0,
        retry_max_wait=0,
        temperature=0.0,
        stream=True,
    )

    mock_completion.side_effect = [
        create_stream_chunks(""),
        create_stream_chunks("ok"),
    ]

    resp = streaming_llm.completion(
        messages=[Message(role="user", content=[TextContent(text="hi")])],
        on_token=lambda _chunk: None,
    )

    assert isinstance(resp, LLMResponse)
    content = resp.message.content[0]
    assert isinstance(content, TextContent)
    assert content.text == "ok"
    assert mock_completion.call_count == 2


# ------------------------------------------------------------------
# Async acompletion tests
# ------------------------------------------------------------------


@pytest.mark.asyncio
@patch(
    "openhands.sdk.llm.llm.litellm_acompletion",
    new_callable=AsyncMock,
)
async def test_async_no_response_retry_bumps_temperature(
    mock_acompletion: AsyncMock, base_llm: LLM
) -> None:
    """Async acompletion must apply the temperature bump on retry (B2 regression)."""
    assert base_llm.temperature == 0.0

    mock_acompletion.side_effect = [
        create_empty_choices_response("empty-1"),
        create_mock_response("ok"),
    ]

    resp = await base_llm.acompletion(
        messages=[Message(role="user", content=[TextContent(text="hi")])]
    )

    assert isinstance(resp, LLMResponse)
    assert mock_acompletion.call_count == 2
    _, second_kwargs = mock_acompletion.call_args_list[1]
    assert second_kwargs.get("temperature") == 1.0


@pytest.mark.asyncio
@patch(
    "openhands.sdk.llm.llm.litellm_acompletion",
    new_callable=AsyncMock,
)
async def test_async_no_response_retries_then_succeeds(
    mock_acompletion: AsyncMock, base_llm: LLM
) -> None:
    mock_acompletion.side_effect = [
        create_empty_choices_response("empty-1"),
        create_mock_response("success"),
    ]

    resp = await base_llm.acompletion(
        messages=[Message(role="user", content=[TextContent(text="hi")])]
    )

    assert isinstance(resp, LLMResponse)
    assert resp.message is not None
    assert mock_acompletion.call_count == 2


@pytest.mark.asyncio
@patch(
    "openhands.sdk.llm.llm.litellm_acompletion",
    new_callable=AsyncMock,
)
async def test_async_no_response_exhausts_retries(
    mock_acompletion: AsyncMock, base_llm: LLM
) -> None:
    mock_acompletion.side_effect = [
        create_empty_choices_response("empty-1"),
        create_empty_choices_response("empty-2"),
    ]

    with pytest.raises(LLMNoResponseError):
        await base_llm.acompletion(
            messages=[Message(role="user", content=[TextContent(text="hi")])]
        )

    assert mock_acompletion.call_count == base_llm.num_retries


@pytest.mark.asyncio
@patch(
    "openhands.sdk.llm.llm.litellm_acompletion",
    new_callable=AsyncMock,
)
async def test_async_content_free_response_retries_then_succeeds(
    mock_acompletion: AsyncMock, base_llm: LLM
) -> None:
    mock_acompletion.side_effect = [
        create_content_free_response("empty-content-1"),
        create_mock_response("success"),
    ]

    resp = await base_llm.acompletion(
        messages=[Message(role="user", content=[TextContent(text="hi")])]
    )

    assert isinstance(resp, LLMResponse)
    content = resp.message.content[0]
    assert isinstance(content, TextContent)
    assert content.text == "success"
    assert mock_acompletion.call_count == 2


@pytest.mark.asyncio
@patch(
    "openhands.sdk.llm.llm.litellm_acompletion",
    new_callable=AsyncMock,
)
async def test_async_reasoning_only_response_retries_then_succeeds(
    mock_acompletion: AsyncMock, base_llm: LLM
) -> None:
    mock_acompletion.side_effect = [
        create_reasoning_only_response(),
        create_mock_response("success"),
    ]

    resp = await base_llm.acompletion(
        messages=[Message(role="user", content=[TextContent(text="hi")])]
    )

    assert isinstance(resp, LLMResponse)
    assert resp.message is not None
    content = resp.message.content[0]
    assert isinstance(content, TextContent)
    assert content.text == "success"
    assert mock_acompletion.call_count == 2
    _, second_kwargs = mock_acompletion.call_args_list[1]
    assert second_kwargs.get("temperature") == 1.0


# ------------------------------------------------------------------
# Async aresponses tests
# ------------------------------------------------------------------


def create_mock_responses_api_response(
    text: str = "ok",
) -> ResponsesAPIResponse:
    return ResponsesAPIResponse(
        id="resp-1",
        created_at=1,
        output=[
            ResponseOutputMessage(
                id="msg-1",
                type="message",
                role="assistant",
                status="completed",
                content=[
                    ResponseOutputText(type="output_text", text=text, annotations=[])
                ],
            )
        ],
        model="gpt-4o",
        object="response",
    )


@pytest.mark.asyncio
@patch(
    "openhands.sdk.llm.llm.litellm_aresponses",
    new_callable=AsyncMock,
)
async def test_async_aresponses_retry_bumps_temperature(
    mock_aresponses: AsyncMock, base_llm: LLM
) -> None:
    """aresponses must apply the temperature bump on retry (B2 regression)."""
    assert base_llm.temperature == 0.0

    mock_aresponses.side_effect = [
        LLMNoResponseError("empty response"),
        create_mock_responses_api_response("ok"),
    ]

    resp = await base_llm.aresponses(
        messages=[Message(role="user", content=[TextContent(text="hi")])]
    )

    assert isinstance(resp, LLMResponse)
    assert mock_aresponses.call_count == 2
    _, second_kwargs = mock_aresponses.call_args_list[1]
    assert second_kwargs.get("temperature") == 1.0


@pytest.mark.asyncio
@patch(
    "openhands.sdk.llm.llm.litellm_aresponses",
    new_callable=AsyncMock,
)
async def test_async_aresponses_retries_then_succeeds(
    mock_aresponses: AsyncMock, base_llm: LLM
) -> None:
    mock_aresponses.side_effect = [
        LLMNoResponseError("empty response"),
        create_mock_responses_api_response("success"),
    ]

    resp = await base_llm.aresponses(
        messages=[Message(role="user", content=[TextContent(text="hi")])]
    )

    assert isinstance(resp, LLMResponse)
    assert resp.message is not None
    assert mock_aresponses.call_count == 2


@pytest.mark.asyncio
@patch(
    "openhands.sdk.llm.llm.litellm_aresponses",
    new_callable=AsyncMock,
)
async def test_async_aresponses_exhausts_retries(
    mock_aresponses: AsyncMock, base_llm: LLM
) -> None:
    mock_aresponses.side_effect = [
        LLMNoResponseError("empty-1"),
        LLMNoResponseError("empty-2"),
    ]

    with pytest.raises(LLMNoResponseError):
        await base_llm.aresponses(
            messages=[Message(role="user", content=[TextContent(text="hi")])]
        )

    assert mock_aresponses.call_count == base_llm.num_retries


# ------------------------------------------------------------------
# Sync responses tests (exercise the shared helper extraction)
# ------------------------------------------------------------------


@patch("openhands.sdk.llm.llm.litellm_responses")
def test_responses_retry_bumps_temperature(mock_responses, base_llm: LLM) -> None:
    """Sync responses must apply the temperature bump on retry after the
    _prepare_responses_params / _build_responses_call_kwargs extraction."""
    assert base_llm.temperature == 0.0

    mock_responses.side_effect = [
        LLMNoResponseError("empty response"),
        create_mock_responses_api_response("ok"),
    ]

    resp = base_llm.responses(
        messages=[Message(role="user", content=[TextContent(text="hi")])]
    )

    assert isinstance(resp, LLMResponse)
    assert mock_responses.call_count == 2
    _, second_kwargs = mock_responses.call_args_list[1]
    assert second_kwargs.get("temperature") == 1.0


@patch("openhands.sdk.llm.llm.litellm_responses")
def test_responses_retries_then_succeeds(mock_responses, base_llm: LLM) -> None:
    mock_responses.side_effect = [
        LLMNoResponseError("empty response"),
        create_mock_responses_api_response("success"),
    ]

    resp = base_llm.responses(
        messages=[Message(role="user", content=[TextContent(text="hi")])]
    )

    assert isinstance(resp, LLMResponse)
    assert resp.message is not None
    assert mock_responses.call_count == 2


# ------------------------------------------------------------------
# Streaming-path retry tests (stream completes without ResponseCompletedEvent)
# ------------------------------------------------------------------


class _FakeSyncStreamIterator(SyncResponsesAPIStreamingIterator):
    """Minimal sync stream iterator for testing stream-path failures.

    Mirrors :class:`_FakeAsyncStreamIterator` for the synchronous
    ``responses`` path: inherits from ``SyncResponsesAPIStreamingIterator``
    so it passes the ``isinstance`` check inside ``responses._one_attempt``,
    but skips the heavyweight parent ``__init__``.
    """

    def __init__(
        self,
        events: list,
        completed_response=None,
    ) -> None:
        # Intentionally skip parent __init__; we only need iteration
        # and the completed_response attribute.
        self._events = list(events)
        self.completed_response = completed_response

    def __iter__(self):
        return self

    def __next__(self):
        if not self._events:
            raise StopIteration
        return self._events.pop(0)


@patch("openhands.sdk.llm.llm.litellm_responses")
def test_responses_stream_path_retry_bumps_temperature(mock_responses) -> None:
    """Sync streaming counterpart of the aresponses stream-path test: an
    iterator that ends without a completed event raises LLMNoResponseError
    inside the retry boundary, and the retry bumps temperature 0→1.0."""
    streaming_llm = LLM(
        usage_id="test-stream-sync",
        model="gpt-4o",
        api_key=SecretStr("test_key"),
        num_retries=2,
        retry_min_wait=0,
        retry_max_wait=0,
        temperature=0.0,
        stream=True,
    )

    mock_responses.side_effect = [
        _FakeSyncStreamIterator(events=[], completed_response=None),
        create_mock_responses_api_response("ok"),
    ]

    resp = streaming_llm.responses(
        messages=[Message(role="user", content=[TextContent(text="hi")])],
        on_token=lambda _chunk: None,
    )

    assert isinstance(resp, LLMResponse)
    assert mock_responses.call_count == 2
    _, second_kwargs = mock_responses.call_args_list[1]
    assert second_kwargs.get("temperature") == 1.0


class _FakeAsyncStreamIterator(ResponsesAPIStreamingIterator):
    """Minimal async stream iterator for testing stream-path failures.

    Inherits from ``ResponsesAPIStreamingIterator`` so it passes the
    ``isinstance`` check inside ``aresponses._one_attempt``, but skips
    the heavyweight parent ``__init__``.
    """

    def __init__(
        self,
        events: list,
        completed_response=None,
    ) -> None:
        # Intentionally skip parent __init__; we only need iteration
        # and the completed_response attribute.
        self._events = list(events)
        self.completed_response = completed_response

    def __aiter__(self):
        return self

    async def __anext__(self):
        if not self._events:
            raise StopAsyncIteration
        return self._events.pop(0)


@pytest.mark.asyncio
@pytest.mark.parametrize("use_async", [False, True])
@pytest.mark.parametrize(("header", "cost"), [(None, 0.23), ("nan", 0.04), ("0", 0)])
async def test_responses_stream_cost_uses_the_successful_attempt_wire_header(
    monkeypatch, use_async, header, cost
):
    llm = LLM(
        model="gpt-4o",
        api_key="test_key",
        num_retries=2,
        retry_min_wait=0,
        retry_max_wait=0,
        stream=True,
    )
    iterator = _FakeAsyncStreamIterator if use_async else _FakeSyncStreamIterator
    failed = iterator(events=[])
    failed.response = httpx.Response(200, headers={"x-litellm-response-cost": "0.19"})
    response = create_mock_responses_api_response("ok")
    response.usage = ResponseAPIUsage(
        input_tokens=2, output_tokens=1, total_tokens=3, cost=0.04
    )
    response._hidden_params["additional_headers"] = {
        "llm_provider-x-litellm-response-cost": "0.23"
    }
    completed = ResponseCompletedEvent(
        type=ResponsesAPIStreamEvents.RESPONSE_COMPLETED, response=response
    )
    succeeded = iterator(events=[completed])
    succeeded.response = httpx.Response(
        200, headers={"X-LiteLLM-Response-Cost": header} if header is not None else None
    )
    transport = (AsyncMock if use_async else Mock)(side_effect=[failed, succeeded])
    name = "litellm_aresponses" if use_async else "litellm_responses"
    monkeypatch.setattr(f"openhands.sdk.llm.llm.{name}", transport)
    messages = [Message(role="user", content=[TextContent(text="hi")])]
    if use_async:
        result = await llm.aresponses(messages, on_token=lambda _: None)
    else:
        result = llm.responses(messages, on_token=lambda _: None)

    assert transport.call_count == 2
    assert [entry.cost for entry in llm.metrics.costs] == [cost]
    assert result.raw_response is response
    assert response.usage.cost == 0.04


@pytest.mark.asyncio
@patch(
    "openhands.sdk.llm.llm.litellm_aresponses",
    new_callable=AsyncMock,
)
async def test_async_aresponses_stream_path_retry_bumps_temperature(
    mock_aresponses: AsyncMock,
) -> None:
    """When a streaming response has no completed event, _finalize_stream_response
    raises LLMNoResponseError inside the retry boundary. On retry the temperature
    should be bumped from 0→1.0, just like the non-streaming path.
    """
    streaming_llm = LLM(
        usage_id="test-stream",
        model="gpt-4o",
        api_key=SecretStr("test_key"),
        num_retries=2,
        retry_min_wait=0,
        retry_max_wait=0,
        temperature=0.0,
        stream=True,
    )

    # First call: return an iterator that ends without a completed event
    # → _finalize_stream_response raises LLMNoResponseError
    # Second call: return a valid non-streaming response (fast path)
    mock_aresponses.side_effect = [
        _FakeAsyncStreamIterator(events=[], completed_response=None),
        create_mock_responses_api_response("ok"),
    ]

    resp = await streaming_llm.aresponses(
        messages=[Message(role="user", content=[TextContent(text="hi")])],
        on_token=lambda _chunk: None,
    )

    assert isinstance(resp, LLMResponse)
    assert mock_aresponses.call_count == 2
    _, second_kwargs = mock_aresponses.call_args_list[1]
    assert second_kwargs.get("temperature") == 1.0
