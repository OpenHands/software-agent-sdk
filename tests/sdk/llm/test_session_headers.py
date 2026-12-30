"""Tests for caller-declared per-conversation session headers."""

import pytest
from pydantic import ValidationError

from openhands.sdk.llm import LLM
from openhands.sdk.llm.call_context import LLMCallContext, apply_llm_call_context


def test_session_headers_receive_conversation_session_id():
    options = {}
    apply_llm_call_context(
        options,
        LLMCallContext(session_id="ses_abc123"),
        session_headers=["x-opencode-session", "X-Go-Session"],
    )

    assert options["extra_headers"]["x-opencode-session"] == "ses_abc123"
    assert options["extra_headers"]["X-Go-Session"] == "ses_abc123"
    assert options["extra_headers"]["x-litellm-session-id"] == "ses_abc123"


def test_session_headers_preserve_existing_headers():
    options = {"extra_headers": {"x-custom": "kept"}}
    apply_llm_call_context(
        options,
        LLMCallContext(session_id="ses_abc123"),
        session_headers=["x-opencode-session"],
    )

    assert options["extra_headers"]["x-custom"] == "kept"
    assert options["extra_headers"]["x-opencode-session"] == "ses_abc123"


def test_session_headers_are_optional_and_serialized():
    llm = LLM(model="openai/gpt-4o", api_key="sk-test")
    assert llm.session_headers == []
    llm = LLM(
        model="openai/gpt-4o",
        api_key="sk-test",
        session_headers=["x-opencode-session"],
    )
    assert llm.session_headers == ["x-opencode-session"]
    assert llm.model_dump()["session_headers"] == ["x-opencode-session"]


@pytest.mark.parametrize("header", ["bad header", "x-session\n", "", "a:b"])
def test_invalid_session_header_is_rejected(header):
    with pytest.raises(ValidationError):
        LLM(
            model="openai/gpt-4o",
            api_key="sk-test",
            session_headers=[header],
        )
