"""Sticky-session fallback tests."""

from unittest.mock import AsyncMock, patch

import pytest
from litellm.exceptions import APIConnectionError
from litellm.types.utils import Choices, Message as LiteLLMMessage, ModelResponse, Usage
from pydantic import SecretStr

from openhands.sdk.event.llm_fallback import LLMFallbackEvent
from openhands.sdk.llm import (
    LLM,
    FallbackSessionState,
    FallbackStrategy,
    LLMCallContext,
    Message,
    TextContent,
)


def _response(content: str = "ok", model: str = "gpt-4o-mini") -> ModelResponse:
    return ModelResponse(
        id="resp-1",
        choices=[
            Choices(
                finish_reason="stop",
                index=0,
                message=LiteLLMMessage(content=content, role="assistant"),
            )
        ],
        created=1,
        model=model,
        object="chat.completion",
        usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )


def _llm(model: str = "gpt-4o", **kwargs) -> LLM:
    return LLM(
        model=model,
        api_key=SecretStr("k"),
        usage_id="test-llm",
        num_retries=0,
        retry_min_wait=0,
        retry_max_wait=0,
        **kwargs,
    )


def _patch_resolve(primary: LLM, fallbacks: list[LLM]) -> None:
    assert primary.fallback_strategy is not None
    primary.fallback_strategy._resolved = {None: fallbacks}


_MSGS = [Message(role="user", content=[TextContent(text="hi")])]


def _primary_error(model: str = "gpt-4o") -> APIConnectionError:
    return APIConnectionError(
        message="primary down", llm_provider="openai", model=model
    )


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_sticky_fallback_reuses_fallback_without_reprobing_primary(mock_comp):
    calls: list[dict] = []

    def side_effect(**kwargs):
        calls.append(kwargs)
        if kwargs["model"] == "gpt-4o":
            raise _primary_error(kwargs["model"])
        return _response("fallback ok", model=kwargs["model"])

    mock_comp.side_effect = side_effect
    fallback = _llm("gpt-4o-mini")
    primary = _llm(
        "gpt-4o",
        fallback_strategy=FallbackStrategy(
            fallback_llms=["fallback-profile"], mode="sticky_session"
        ),
    )
    _patch_resolve(primary, [fallback])
    events: list = []
    context = LLMCallContext(
        prompt_cache_key="cache-key",
        session_id="session-id",
        fallback_state=FallbackSessionState(),
        event_callback=events.append,
    )

    first = primary.completion(_MSGS, call_context=context)
    second = primary.completion(_MSGS, call_context=context)

    assert isinstance(first.message.content[0], TextContent)
    assert first.message.content[0].text == "fallback ok"
    assert isinstance(second.message.content[0], TextContent)
    assert second.message.content[0].text == "fallback ok"
    assert [call["model"] for call in calls] == [
        "gpt-4o",
        "gpt-4o-mini",
        "gpt-4o-mini",
    ]
    assert len(events) == 1
    event = events[0]
    assert isinstance(event, LLMFallbackEvent)
    assert event.outcome == "succeeded"
    assert event.pinned_for_session is True
    assert event.fallback_profile == "fallback-profile"
    for call in calls:
        assert call["prompt_cache_key"] == "cache-key"
        assert call["extra_headers"]["x-litellm-session-id"] == "session-id"


@pytest.mark.asyncio
@patch("openhands.sdk.llm.llm.litellm_completion")
@patch("openhands.sdk.llm.llm.litellm_acompletion", new_callable=AsyncMock)
async def test_sticky_fallback_async_reuses_pinned_fallback(mock_acomp, mock_comp):
    async def a_side_effect(**kwargs):
        if kwargs["model"] == "gpt-4o":
            raise _primary_error(kwargs["model"])
        return _response("unexpected async fallback", model=kwargs["model"])

    mock_acomp.side_effect = a_side_effect
    mock_comp.return_value = _response("fallback ok", model="gpt-4o-mini")
    fallback = _llm("gpt-4o-mini")
    primary = _llm(
        "gpt-4o",
        fallback_strategy=FallbackStrategy(
            fallback_llms=["fallback-profile"], mode="sticky_session"
        ),
    )
    _patch_resolve(primary, [fallback])
    events: list = []
    context = LLMCallContext(
        prompt_cache_key="cache-key",
        session_id="session-id",
        fallback_state=FallbackSessionState(),
        event_callback=events.append,
    )

    first = await primary.acompletion(_MSGS, call_context=context)
    second = await primary.acompletion(_MSGS, call_context=context)
    assert isinstance(first.message.content[0], TextContent)
    assert first.message.content[0].text == "fallback ok"
    assert isinstance(second.message.content[0], TextContent)
    assert second.message.content[0].text == "fallback ok"
    assert mock_acomp.await_count == 1
    assert mock_comp.call_count == 2
    assert len(events) == 1
    assert events[0].pinned_for_session is True


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_sticky_fallback_state_is_conversation_scoped(mock_comp):
    attempts: list[str] = []

    def side_effect(**kwargs):
        model = kwargs["model"]
        attempts.append(model)
        if model == "gpt-4o" and attempts.count("gpt-4o") == 1:
            raise _primary_error(model)
        return _response("ok", model=model)

    mock_comp.side_effect = side_effect
    primary = _llm(
        "gpt-4o",
        fallback_strategy=FallbackStrategy(
            fallback_llms=["fallback-profile"], mode="sticky_session"
        ),
    )
    _patch_resolve(primary, [_llm("gpt-4o-mini")])

    first_context = LLMCallContext(fallback_state=FallbackSessionState())
    second_context = LLMCallContext(fallback_state=FallbackSessionState())
    primary.completion(_MSGS, call_context=first_context)
    primary.completion(_MSGS, call_context=first_context)
    primary.completion(_MSGS, call_context=second_context)

    assert attempts == ["gpt-4o", "gpt-4o-mini", "gpt-4o-mini", "gpt-4o"]


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_pinned_fallback_failure_advances_remaining_chain(mock_comp):
    calls: list[str] = []
    primary_calls = 0
    fb1_calls = 0

    def side_effect(**kwargs):
        nonlocal primary_calls, fb1_calls
        model = kwargs["model"]
        calls.append(model)
        if model == "gpt-4o":
            primary_calls += 1
            if primary_calls == 1:
                raise _primary_error(model)
        elif model == "fb1":
            fb1_calls += 1
            if fb1_calls == 2:
                raise APIConnectionError(
                    message="fb1 down", llm_provider="openai", model=model
                )
        return _response("ok", model=model)

    mock_comp.side_effect = side_effect
    strategy = FallbackStrategy(
        fallback_llms=["fb1-profile", "fb2-profile"], mode="sticky_session"
    )
    primary = _llm("gpt-4o", fallback_strategy=strategy)
    _patch_resolve(primary, [_llm("fb1"), _llm("fb2")])
    events: list = []
    context = LLMCallContext(
        fallback_state=FallbackSessionState(), event_callback=events.append
    )

    primary.completion(_MSGS, call_context=context)
    assert context.fallback_state is not None
    assert context.fallback_state.pinned_profile("test-llm") == "fb1-profile"

    primary.completion(_MSGS, call_context=context)
    assert context.fallback_state.pinned_profile("test-llm") == "fb2-profile"
    succeeded_profiles = [
        event.fallback_profile for event in events if event.outcome == "succeeded"
    ]
    assert succeeded_profiles == ["fb1-profile", "fb2-profile"]

    primary.completion(_MSGS, call_context=context)
    assert calls == ["gpt-4o", "fb1", "fb1", "fb2", "fb2"]
