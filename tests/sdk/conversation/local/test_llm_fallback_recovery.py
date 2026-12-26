"""Conversation-level recovery tests for configured LLM fallback chains."""

from unittest.mock import AsyncMock, patch

import pytest
from litellm.exceptions import APIConnectionError
from litellm.types.utils import Choices, Message as LiteLLMMessage, ModelResponse
from pydantic import SecretStr

from openhands.sdk.agent import Agent
from openhands.sdk.conversation import LocalConversation
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.event.error_classification import FailureKind
from openhands.sdk.event.llm_convertible import MessageEvent
from openhands.sdk.event.llm_fallback import LLMFallbackEvent
from openhands.sdk.llm import (
    LLM,
    FallbackStrategy,
    TextContent,
)
from openhands.sdk.llm.llm_profile_store import LLMProfileStore


def _response(content: str, model: str) -> ModelResponse:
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
    )


def _llm(model: str, **kwargs) -> LLM:
    return LLM(
        model=model,
        api_key=SecretStr("test-key"),
        usage_id="test-llm",
        num_retries=0,
        retry_min_wait=0,
        retry_max_wait=0,
        **kwargs,
    )


def _load_primary_with_fallback_profile(tmp_path) -> LLM:
    """Save backup + primary profiles and load primary through the store."""
    store = LLMProfileStore(base_dir=tmp_path / "profiles")
    store.save("backup", _llm("fallback-model"), include_secrets=True)
    store.save(
        "primary",
        _llm(
            "gpt-4o",
            fallback_strategy=FallbackStrategy(fallback_llms=["backup"]),
        ),
        include_secrets=True,
    )
    return store.load("primary")


def _make_conversation(tmp_path, primary: LLM) -> LocalConversation:
    return LocalConversation(
        agent=Agent(llm=primary, tools=[]),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "persist",
        visualizer=None,
    )


def _assistant_texts(events) -> list[str]:
    texts: list[str] = []
    for event in events:
        if isinstance(event, MessageEvent) and event.source == "agent":
            texts.extend(
                content.text
                for content in event.llm_message.content
                if isinstance(content, TextContent)
            )
    return texts


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_conversation_continues_on_profile_fallback(mock_comp, tmp_path):
    """A transient primary failure recovers through a saved fallback profile."""
    primary = _load_primary_with_fallback_profile(tmp_path)

    def side_effect(**kwargs):
        model = kwargs["model"]
        if model == "gpt-4o":
            raise APIConnectionError(
                message="primary down", llm_provider="openai", model=model
            )
        return _response("fallback reply", model=model)

    mock_comp.side_effect = side_effect
    conversation = _make_conversation(tmp_path, primary)
    try:
        conversation.send_message("hello")
        conversation.run()
        events = list(conversation.state.events)
    finally:
        conversation.close()

    fallback_events = [event for event in events if isinstance(event, LLMFallbackEvent)]
    assert len(fallback_events) == 1
    assert fallback_events[0].outcome == "succeeded"
    assert fallback_events[0].primary_model == "gpt-4o"
    assert fallback_events[0].fallback_model == "fallback-model"
    assert fallback_events[0].fallback_profile == "backup"
    assert "fallback reply" in _assistant_texts(events)


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_conversation_sticky_fallback_pins_for_session(mock_comp, tmp_path):
    """A successful sticky fallback is reused for subsequent turns."""
    store = LLMProfileStore(base_dir=tmp_path / "profiles")
    store.save("backup", _llm("gpt-4o-mini"), include_secrets=True)
    store.save(
        "primary",
        _llm(
            "gpt-4o",
            fallback_strategy=FallbackStrategy(
                fallback_llms=["backup"], mode="sticky_session"
            ),
        ),
        include_secrets=True,
    )
    primary = store.load("primary")
    attempts: list[str] = []

    def side_effect(**kwargs):
        model = kwargs["model"]
        attempts.append(model)
        if model == "gpt-4o":
            raise APIConnectionError(
                message="primary down", llm_provider="openai", model=model
            )
        return _response("fallback reply", model=model)

    mock_comp.side_effect = side_effect
    conversation = _make_conversation(tmp_path, primary)
    try:
        conversation.send_message("hello")
        conversation.run()
        conversation.send_message("again")
        conversation.run()
        events = list(conversation.state.events)
        pins = dict(conversation.state.fallback_pins)
    finally:
        conversation.close()

    assert attempts == ["gpt-4o", "gpt-4o-mini", "gpt-4o-mini"]
    fallback_events = [event for event in events if isinstance(event, LLMFallbackEvent)]
    assert len(fallback_events) == 1
    assert fallback_events[0].outcome == "succeeded"
    assert fallback_events[0].pinned_for_session is True
    assert fallback_events[0].fallback_profile == "backup"
    assert pins.get("test-llm") == "backup"
    assert _assistant_texts(events).count("fallback reply") == 2


@patch("openhands.sdk.llm.llm.litellm_completion")
def test_conversation_fallback_exhaustion_is_observable_and_retryable(
    mock_comp, tmp_path, caplog
):
    primary = _load_primary_with_fallback_profile(tmp_path)
    secret_body = "provider-body-secret-xyz"

    def side_effect(**kwargs):
        raise APIConnectionError(
            message=f"provider response body: {secret_body}",
            llm_provider="openai",
            model=kwargs["model"],
        )

    mock_comp.side_effect = side_effect
    conversation = _make_conversation(tmp_path, primary)
    try:
        with caplog.at_level("DEBUG"), pytest.raises(ConversationRunError) as exc_info:
            conversation.send_message("hello")
            conversation.run()
        events = list(conversation.state.events)
    finally:
        conversation.close()

    fallback_events = [event for event in events if isinstance(event, LLMFallbackEvent)]
    assert [event.outcome for event in fallback_events] == ["failed", "exhausted"]
    assert fallback_events[0].fallback_model == "fallback-model"

    errors = [event for event in events if isinstance(event, ConversationErrorEvent)]
    assert len(errors) == 1
    error = errors[0]
    assert error.code == "LLMServiceUnavailableError"
    assert "Transient provider failure" in error.detail
    assert "exhausted" in error.detail
    assert error.classification is not None
    assert error.classification.kind is FailureKind.TRANSIENT
    assert error.classification.retryable is True
    assert error.classification.user_action == "retry"

    assert secret_body not in error.detail
    assert secret_body not in str(exc_info.value)
    assert secret_body not in caplog.text
    assert _assistant_texts(events) == []


@pytest.mark.asyncio
@patch("openhands.sdk.llm.llm.litellm_completion")
@patch("openhands.sdk.llm.llm.litellm_acompletion", new_callable=AsyncMock)
async def test_async_conversation_continues_on_profile_fallback(
    mock_acomp, mock_comp, tmp_path
):
    """Async conversation path also records and recovers through fallback."""
    primary = _load_primary_with_fallback_profile(tmp_path)

    async def a_side_effect(**kwargs):
        raise APIConnectionError(
            message="primary down",
            llm_provider="openai",
            model=kwargs["model"],
        )

    def side_effect(**kwargs):
        return _response("fallback reply", model=kwargs["model"])

    mock_acomp.side_effect = a_side_effect
    mock_comp.side_effect = side_effect
    conversation = _make_conversation(tmp_path, primary)
    try:
        conversation.send_message("hello")
        await conversation.arun()
        events = list(conversation.state.events)
    finally:
        conversation.close()

    fallback_events = [event for event in events if isinstance(event, LLMFallbackEvent)]
    assert len(fallback_events) == 1
    assert fallback_events[0].outcome == "succeeded"
    assert fallback_events[0].fallback_model == "fallback-model"
    assert "fallback reply" in _assistant_texts(events)
