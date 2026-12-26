"""Tests for LLM timeout configuration."""

import asyncio
import json
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from unittest.mock import patch

import pytest
from aiohttp import web
from litellm.exceptions import Timeout as LiteLLMTimeout
from pydantic import SecretStr

from openhands.sdk.agent import Agent
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event.error_classification import (
    ErrorClassification,
    FailureKind,
    classify_error,
)
from openhands.sdk.llm import LLM, Message, TextContent
from openhands.sdk.llm.exceptions import LLMNoResponseError, LLMTimeoutError
from openhands.sdk.llm.utils.retry_mixin import TIMEOUT_EXHAUSTED_PHRASE


# Default timeout in seconds (5 minutes)
DEFAULT_LLM_TIMEOUT_SECONDS = 300


class TestLLMTimeoutDefaults:
    """Tests for default LLM timeout behavior."""

    def test_default_timeout_is_5_minutes(self):
        """Test that the default LLM timeout is 300 seconds (5 minutes).

        This test ensures that LLM requests have a reasonable default timeout
        to prevent indefinitely hanging requests that could cause runtime
        idle detection to kill active runtimes.

        See: https://github.com/OpenHands/software-agent-sdk/issues/1633
        """
        llm = LLM(model="gpt-4o-mini", usage_id="test-llm")

        assert llm.timeout == DEFAULT_LLM_TIMEOUT_SECONDS, (
            f"Expected default timeout of {DEFAULT_LLM_TIMEOUT_SECONDS}s (5 minutes), "
            f"but got {llm.timeout}. "
            "A reasonable default timeout is needed to prevent LLM calls from "
            "hanging indefinitely and causing runtime idle detection issues."
        )
        assert llm.stream_idle_timeout == DEFAULT_LLM_TIMEOUT_SECONDS

    def test_stream_idle_timeout_defaults_to_configured_timeout(self):
        llm = LLM(model="gpt-4o-mini", usage_id="test-llm", timeout=600)
        assert llm.stream_idle_timeout == 600

    def test_stream_idle_timeout_can_be_disabled(self):
        llm = LLM(
            model="gpt-4o-mini",
            usage_id="test-llm",
            timeout=600,
            stream_idle_timeout=None,
        )
        assert llm.timeout == 600
        assert llm.stream_idle_timeout is None

    def test_timeout_can_be_overridden(self):
        """Test that the timeout can be explicitly set to a custom value."""
        custom_timeout = 600  # 10 minutes
        llm = LLM(model="gpt-4o-mini", usage_id="test-llm", timeout=custom_timeout)

        assert llm.timeout == custom_timeout

    def test_timeout_can_be_set_to_none_for_no_timeout(self):
        """Test that timeout can be explicitly set to None to disable timeout.

        Users who need very long LLM calls (e.g., extended reasoning with high
        thinking budgets) can explicitly disable the timeout by setting it to None.
        """
        llm = LLM(model="gpt-4o-mini", usage_id="test-llm", timeout=None)

        # When explicitly set to None, it should remain None
        assert llm.timeout is None

    def test_timeout_validation_rejects_negative_values(self):
        """Test that negative timeout values are rejected."""
        with pytest.raises(Exception):  # ValidationError from pydantic
            LLM(model="gpt-4o-mini", usage_id="test-llm", timeout=-1)

    def test_timeout_accepts_zero(self):
        """Test that zero timeout is valid and disables the timeout."""
        llm = LLM(model="gpt-4o-mini", usage_id="test-llm", timeout=0)
        assert llm.timeout == 0
        assert llm.stream_idle_timeout == 0


class TestLLMTimeoutPassthrough:
    """Tests that timeout is correctly passed to litellm."""

    @patch("openhands.sdk.llm.llm.litellm_completion")
    def test_default_timeout_passed_to_litellm(self, mock_completion):
        """Test that the default timeout is passed to litellm completion calls."""
        from litellm.types.utils import (
            Choices,
            Message as LiteLLMMessage,
            ModelResponse,
            Usage,
        )

        # Create a proper mock response
        mock_response = ModelResponse(
            id="test-id",
            choices=[
                Choices(
                    finish_reason="stop",
                    index=0,
                    message=LiteLLMMessage(content="Test response", role="assistant"),
                )
            ],
            created=1234567890,
            model="gpt-4o-mini",
            object="chat.completion",
            usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )
        mock_completion.return_value = mock_response

        llm = LLM(
            model="gpt-4o-mini",
            api_key=SecretStr("test_key"),
            usage_id="test-llm",
        )

        messages = [Message(role="user", content=[TextContent(text="Hello")])]
        llm.completion(messages=messages)

        # Verify that timeout was passed to litellm
        mock_completion.assert_called_once()
        call_kwargs = mock_completion.call_args[1]

        assert "timeout" in call_kwargs, "timeout should be passed to litellm"
        assert call_kwargs["timeout"] == DEFAULT_LLM_TIMEOUT_SECONDS, (
            f"Expected timeout of {DEFAULT_LLM_TIMEOUT_SECONDS}s to be passed "
            f"to litellm, but got {call_kwargs['timeout']}"
        )

    @patch("openhands.sdk.llm.llm.litellm_completion")
    def test_custom_timeout_passed_to_litellm(self, mock_completion):
        """Test that a custom timeout is passed to litellm completion calls."""
        from litellm.types.utils import (
            Choices,
            Message as LiteLLMMessage,
            ModelResponse,
            Usage,
        )

        mock_response = ModelResponse(
            id="test-id",
            choices=[
                Choices(
                    finish_reason="stop",
                    index=0,
                    message=LiteLLMMessage(content="Test response", role="assistant"),
                )
            ],
            created=1234567890,
            model="gpt-4o-mini",
            object="chat.completion",
            usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )
        mock_completion.return_value = mock_response

        custom_timeout = 120
        llm = LLM(
            model="gpt-4o-mini",
            api_key=SecretStr("test_key"),
            usage_id="test-llm",
            timeout=custom_timeout,
        )

        messages = [Message(role="user", content=[TextContent(text="Hello")])]
        llm.completion(messages=messages)

        mock_completion.assert_called_once()
        call_kwargs = mock_completion.call_args[1]

        assert call_kwargs["timeout"] == custom_timeout

    @patch("openhands.sdk.llm.llm.litellm_completion")
    def test_none_timeout_passed_to_litellm(self, mock_completion):
        """Test that None timeout is passed to litellm (no timeout)."""
        from litellm.types.utils import (
            Choices,
            Message as LiteLLMMessage,
            ModelResponse,
            Usage,
        )

        mock_response = ModelResponse(
            id="test-id",
            choices=[
                Choices(
                    finish_reason="stop",
                    index=0,
                    message=LiteLLMMessage(content="Test response", role="assistant"),
                )
            ],
            created=1234567890,
            model="gpt-4o-mini",
            object="chat.completion",
            usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
        )
        mock_completion.return_value = mock_response

        llm = LLM(
            model="gpt-4o-mini",
            api_key=SecretStr("test_key"),
            usage_id="test-llm",
            timeout=None,  # Explicitly set to None
        )

        messages = [Message(role="user", content=[TextContent(text="Hello")])]
        llm.completion(messages=messages)

        mock_completion.assert_called_once()
        call_kwargs = mock_completion.call_args[1]
        assert call_kwargs["timeout"] is None


@asynccontextmanager
async def _hung_chat_completion_server(
    *, keep_sending: bool = False
) -> AsyncIterator[tuple[str, list[int]]]:
    attempts: list[int] = []

    async def completion(request: web.Request) -> web.StreamResponse:
        await request.json()
        attempts.append(len(attempts) + 1)
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await response.prepare(request)
        chunk = {
            "id": f"chatcmpl-{attempts[-1]}",
            "object": "chat.completion.chunk",
            "created": 1,
            "model": "test-model",
            "choices": [{"index": 0, "delta": {"role": "assistant", "content": "Hi"}}],
        }
        while True:
            await response.write(f"data: {json.dumps(chunk)}\n\n".encode())
            if not keep_sending:
                await asyncio.Event().wait()
            await asyncio.sleep(0.01)

    app = web.Application()
    app.router.add_post("/chat/completions", completion)
    runner = web.AppRunner(app, shutdown_timeout=0.01)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    address = runner.addresses[0]
    assert isinstance(address, tuple)
    port = address[1]
    assert isinstance(port, int)
    try:
        yield f"http://127.0.0.1:{port}", attempts
    finally:
        await runner.cleanup()


def _streaming_llm(base_url: str, **kwargs) -> LLM:
    return LLM(
        model="openai/test-model",
        api_key=SecretStr("test-key"),
        base_url=base_url,
        usage_id="timeout-test",
        stream=True,
        retry_min_wait=0,
        retry_max_wait=0,
        retry_multiplier=0,
        **kwargs,
    )


@pytest.mark.asyncio
async def test_async_stream_idle_timeout_retries_real_http_stream() -> None:
    async with _hung_chat_completion_server() as (base_url, attempts):
        # The hard timeout needs real headroom: the idle-trigger path takes a
        # couple of seconds here (two attempts to first chunk), so a tight
        # `timeout` would let the outer hard timeout win under CPU contention
        # and the error would read "hard timeout" instead of "idle timeout".
        llm = _streaming_llm(
            base_url,
            timeout=30,
            stream_idle_timeout=0.05,
            num_retries=2,
        )

        with pytest.raises(LLMTimeoutError, match="idle timeout"):
            await llm.acompletion(
                messages=[Message(role="user", content=[TextContent(text="Hello")])],
                on_token=lambda _: None,
            )

    assert len(attempts) == 2


class _TransportTimeoutStream:
    """Async iterator whose first chunk raises a transport-level TimeoutError."""

    def __init__(self, message: str = "transport read timed out") -> None:
        self.message = message

    def __aiter__(self) -> "_TransportTimeoutStream":
        return self

    async def __anext__(self):
        raise TimeoutError(self.message)


@pytest.mark.asyncio
async def test_idle_timeout_disabled_preserves_transport_timeout() -> None:
    """With `stream_idle_timeout=None` a real TimeoutError must pass through."""
    llm = LLM(
        model="gpt-4o-mini",
        usage_id="test-llm",
        timeout=300,
        stream_idle_timeout=None,
    )

    with pytest.raises(TimeoutError, match="transport read timed out") as exc_info:
        async for _ in llm._aiter_with_idle_timeout(_TransportTimeoutStream()):
            pass

    assert not isinstance(exc_info.value, LiteLLMTimeout)


@pytest.mark.asyncio
async def test_transport_timeout_is_not_relabelled_as_idle_timeout() -> None:
    """An enabled idle timer must not claim a transport TimeoutError."""
    llm = LLM(
        model="gpt-4o-mini",
        usage_id="test-llm",
        timeout=300,
        stream_idle_timeout=5,
    )

    with pytest.raises(TimeoutError, match="transport read timed out") as exc_info:
        async for _ in llm._aiter_with_idle_timeout(_TransportTimeoutStream()):
            pass

    assert not isinstance(exc_info.value, LiteLLMTimeout)
    assert "idle timeout" not in str(exc_info.value)


@pytest.mark.asyncio
async def test_idle_timeout_still_fires_for_stalled_stream() -> None:
    """The idle timer itself still raises the idle-timeout error."""
    llm = LLM(
        model="gpt-4o-mini",
        usage_id="test-llm",
        timeout=300,
        stream_idle_timeout=0.01,
    )

    async def stalled() -> AsyncIterator[None]:
        await asyncio.Event().wait()
        yield None

    with pytest.raises(LiteLLMTimeout, match="stream idle timeout after 0.01"):
        async for _ in llm._aiter_with_idle_timeout(stalled()):
            pass


@pytest.mark.asyncio
async def test_hard_timeout_keeps_attribution_over_idle_timeout() -> None:
    """An outer hard timeout must not be reported as an idle timeout."""
    llm = LLM(
        model="gpt-4o-mini",
        usage_id="test-llm",
        timeout=1,
        stream_idle_timeout=30,
    )

    async def stalled() -> AsyncIterator[None]:
        await asyncio.Event().wait()
        yield None

    async def consume() -> None:
        async for _ in llm._aiter_with_idle_timeout(stalled()):
            pass

    wrapped = llm._async_hard_timeout_decorator()(consume)
    with pytest.raises(LiteLLMTimeout, match="hard timeout after 1 seconds"):
        await wrapped()


@pytest.mark.asyncio
@pytest.mark.parametrize("idle_timeout", [None, 30])
async def test_transport_timeout_survives_both_timeout_layers(
    idle_timeout: float | None,
) -> None:
    """A transport TimeoutError reaches the caller unchanged, with either setting."""
    llm = LLM(
        model="gpt-4o-mini",
        usage_id="test-llm",
        timeout=300,
        stream_idle_timeout=idle_timeout,
    )

    async def consume() -> None:
        async for _ in llm._aiter_with_idle_timeout(_TransportTimeoutStream()):
            pass

    wrapped = llm._async_hard_timeout_decorator()(consume)
    with pytest.raises(TimeoutError, match="transport read timed out") as exc_info:
        await wrapped()

    assert type(exc_info.value) is TimeoutError


@pytest.mark.asyncio
async def test_async_hard_timeout_expires_active_attempt() -> None:
    llm = _streaming_llm("http://127.0.0.1", timeout=1, num_retries=1)

    async def never_finishes() -> None:
        await asyncio.Event().wait()

    wrapped = llm._async_hard_timeout_decorator()(never_finishes)
    with pytest.raises(LiteLLMTimeout, match="hard timeout"):
        await wrapped()


class _TimedOutLLM(LLM):
    async def acompletion(self, *args, **kwargs):
        raise LLMTimeoutError("stream idle timeout")


@pytest.mark.asyncio
async def test_exhausted_stream_timeout_transitions_conversation_to_error(
    tmp_path,
) -> None:
    conversation = LocalConversation(
        agent=Agent(llm=_TimedOutLLM(model="test-model"), tools=[]),
        workspace=str(tmp_path),
        visualizer=None,
    )
    conversation.send_message("Hello")

    with pytest.raises(ConversationRunError):
        await conversation.arun()

    assert conversation.state.execution_status == ConversationExecutionStatus.ERROR


@pytest.mark.asyncio
async def test_hard_timeouts_stop_retrying_after_the_timeout_budget(caplog) -> None:
    """Attempts that all reach the hard timeout stop after two timeouts' worth
    of time instead of using every retry, and the final error names the limit
    and points at settings (#6249)."""
    caplog.set_level("WARNING")
    async with _hung_chat_completion_server() as (base_url, attempts):
        llm = _streaming_llm(
            base_url, timeout=1, stream_idle_timeout=None, num_retries=5
        )

        with pytest.raises(LLMTimeoutError) as exc_info:
            await llm.acompletion(
                messages=[Message(role="user", content=[TextContent(text="Hello")])],
                on_token=lambda _: None,
            )

    assert len(attempts) == 2
    diagnostics = [
        record.getMessage()
        for record in caplog.records
        if "LLM request failed:" in record.getMessage()
    ]
    assert len(diagnostics) == 2
    assert "will_retry=True" in diagnostics[0]
    assert (
        "attempt=2 max_attempts=5 retry_eligible=True will_retry=False"
        in diagnostics[1]
    )
    detail = str(exc_info.value)
    assert "LLM hard timeout after 1 seconds" in detail
    assert "within the LLM timeout of 1s (gave up after 2 attempts" in detail
    assert "higher timeout in the LLM settings" in detail
    assert classify_error("LLMTimeoutError", detail) == ErrorClassification(
        kind=FailureKind.CONFIG, retryable=False, user_action="settings"
    )


def test_quick_timeouts_keep_every_retry() -> None:
    """Timeouts far below the per-attempt limit (e.g. a connect timeout) are
    still retried ``num_retries`` times, and the final error keeps its own
    message: it never claims the LLM timeout was reached (#6864)."""
    llm = LLM(
        model="gpt-4o-mini",
        usage_id="test-llm",
        timeout=300,
        num_retries=3,
        retry_min_wait=0,
        retry_max_wait=0,
        retry_multiplier=0,
    )
    calls: list[int] = []

    @llm._make_retry_decorator()
    def connect() -> None:
        calls.append(1)
        raise LiteLLMTimeout("Connection timed out.", "gpt-4o-mini", "openai")

    with pytest.raises(LiteLLMTimeout) as exc:
        connect()

    assert len(calls) == 3
    assert exc.value.message == "litellm.Timeout: Connection timed out."
    assert classify_error("LLMTimeoutError", str(exc.value)) == ErrorClassification(
        kind=FailureKind.TRANSIENT, retryable=True, user_action="retry"
    )


def test_timeout_that_used_the_whole_timeout_gets_the_summary() -> None:
    """A transport timeout (not our async hard timer) that took the whole
    ``timeout`` still names the limit and points at settings, as on the sync
    path where httpx enforces ``timeout``."""
    llm = LLM(
        model="gpt-4o-mini",
        usage_id="test-llm",
        timeout=1,
        num_retries=5,
        retry_min_wait=0,
        retry_max_wait=0,
        retry_multiplier=0,
    )
    calls: list[int] = []

    @llm._make_retry_decorator()
    def read() -> None:
        calls.append(1)
        time.sleep(1)
        raise LiteLLMTimeout("Request timed out.", "gpt-4o-mini", "openai")

    with pytest.raises(LiteLLMTimeout) as exc:
        read()

    assert len(calls) == 2
    detail = str(exc.value)
    assert "within the LLM timeout of 1s (gave up after 2 attempts" in detail
    assert classify_error("LLMTimeoutError", detail) == ErrorClassification(
        kind=FailureKind.CONFIG, retryable=False, user_action="settings"
    )


@pytest.mark.asyncio
async def test_exhausted_stream_idle_timeouts_stay_transient() -> None:
    """Every attempt stalls into the stream idle timeout, far below ``timeout``:
    all retries run, the final error names the idle timeout without pointing
    at the LLM timeout, and it classifies as a retryable transient (#6864)."""
    async with _hung_chat_completion_server() as (base_url, attempts):
        llm = _streaming_llm(
            base_url, timeout=30, stream_idle_timeout=0.3, num_retries=3
        )

        with pytest.raises(LLMTimeoutError) as exc_info:
            await llm.acompletion(
                messages=[Message(role="user", content=[TextContent(text="Hello")])],
                on_token=lambda _: None,
            )

    assert len(attempts) == 3
    detail = str(exc_info.value)
    assert "LLM stream idle timeout after 0.3 seconds" in detail
    assert TIMEOUT_EXHAUSTED_PHRASE not in detail
    assert "higher timeout" not in detail
    assert classify_error("LLMTimeoutError", detail) == ErrorClassification(
        kind=FailureKind.TRANSIENT, retryable=True, user_action="retry"
    )


def test_non_timeout_errors_are_reraised_unchanged() -> None:
    llm = LLM(
        model="gpt-4o-mini",
        usage_id="test-llm",
        num_retries=2,
        retry_min_wait=0,
        retry_max_wait=0,
        retry_multiplier=0,
    )

    @llm._make_retry_decorator()
    def empty() -> None:
        raise LLMNoResponseError("empty response")

    with pytest.raises(LLMNoResponseError, match="^empty response$"):
        empty()


@asynccontextmanager
async def _delayed_chat_completion_server(delay: float) -> AsyncIterator[str]:
    async def completion(request: web.Request) -> web.Response:
        await request.json()
        await asyncio.sleep(delay)
        return web.json_response(
            {
                "id": "chatcmpl-delayed",
                "object": "chat.completion",
                "created": 1,
                "model": "test-model",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {
                    "prompt_tokens": 1,
                    "completion_tokens": 1,
                    "total_tokens": 2,
                },
            }
        )

    app = web.Application()
    app.router.add_post("/chat/completions", completion)
    runner = web.AppRunner(app, shutdown_timeout=0.01)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    address = runner.addresses[0]
    assert isinstance(address, tuple)
    port = address[1]
    assert isinstance(port, int)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        await runner.cleanup()


def _zero_retry_llm(base_url: str | None = None, **kwargs) -> LLM:
    return LLM(
        model="openai/test-model",
        api_key=SecretStr("test-key"),
        base_url=base_url,
        usage_id="timeout-test",
        num_retries=0,
        retry_min_wait=0,
        retry_max_wait=0,
        retry_multiplier=0,
        **kwargs,
    )


def test_zero_timeout_passed_to_litellm_as_disabled() -> None:
    from litellm.types.utils import (
        Choices,
        Message as LiteLLMMessage,
        ModelResponse,
        Usage,
    )

    mock_response = ModelResponse(
        id="test-id",
        choices=[
            Choices(
                finish_reason="stop",
                index=0,
                message=LiteLLMMessage(content="Test response", role="assistant"),
            )
        ],
        created=1234567890,
        model="gpt-4o-mini",
        object="chat.completion",
        usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )
    with patch(
        "openhands.sdk.llm.llm.litellm_completion", return_value=mock_response
    ) as mock_completion:
        llm = LLM(
            model="gpt-4o-mini",
            api_key=SecretStr("test_key"),
            usage_id="test-llm",
            timeout=0,
        )
        llm.completion(
            messages=[Message(role="user", content=[TextContent(text="Hello")])]
        )

    assert mock_completion.call_args[1]["timeout"] is None


@pytest.mark.asyncio
async def test_zero_timeout_disables_async_completion_timeout() -> None:
    async with _delayed_chat_completion_server(0.3) as base_url:
        result = await _zero_retry_llm(base_url, timeout=0).acompletion(
            messages=[Message(role="user", content=[TextContent(text="Hello")])]
        )

    content = result.message.content[0]
    assert isinstance(content, TextContent)
    assert content.text == "ok"


@pytest.mark.asyncio
async def test_zero_timeout_disables_sync_completion_timeout() -> None:
    async with _delayed_chat_completion_server(0.5) as base_url:
        result = await asyncio.to_thread(
            _zero_retry_llm(base_url, timeout=0).completion,
            messages=[Message(role="user", content=[TextContent(text="Hello")])],
        )

    content = result.message.content[0]
    assert isinstance(content, TextContent)
    assert content.text == "ok"


async def _slow_then_chunk() -> AsyncIterator[str]:
    await asyncio.sleep(0.05)
    yield "chunk"


async def _consume_through_stream_timers(llm: LLM) -> list[str]:
    async def consume() -> list[str]:
        return [item async for item in llm._aiter_with_idle_timeout(_slow_then_chunk())]

    wrapped = llm._async_hard_timeout_decorator()(consume)
    return await wrapped()


@pytest.mark.asyncio
async def test_zero_timeout_disables_derived_stream_idle_timeout() -> None:
    llm = LLM(model="gpt-4o-mini", usage_id="test-llm", timeout=0)
    assert llm.stream_idle_timeout == 0

    assert await _consume_through_stream_timers(llm) == ["chunk"]


@pytest.mark.asyncio
async def test_zero_stream_idle_timeout_disables_idle_timer() -> None:
    llm = LLM(
        model="gpt-4o-mini",
        usage_id="test-llm",
        timeout=300,
        stream_idle_timeout=0,
    )

    assert await _consume_through_stream_timers(llm) == ["chunk"]


@pytest.mark.asyncio
async def test_sync_positive_timeout_raises_timeout_error() -> None:
    async with _delayed_chat_completion_server(1.5) as base_url:
        llm = _zero_retry_llm(base_url, timeout=1)

        with pytest.raises(LLMTimeoutError):
            await asyncio.to_thread(
                llm.completion,
                messages=[Message(role="user", content=[TextContent(text="Hello")])],
            )
