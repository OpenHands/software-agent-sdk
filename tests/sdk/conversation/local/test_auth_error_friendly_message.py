"""Tests that LLMAuthenticationError surfaces a user-friendly message.

Regression tests for:
  https://github.com/OpenHands/software-agent-sdk/issues/3411

When a user has an invalid/expired API key the raw litellm error (e.g. the
full AnthropicException JSON) must NOT appear in the ConversationErrorEvent
detail that is sent to the UI.  Instead, a clear, actionable message should
be emitted, while the ConversationRunError is still raised so server logs
remain unaffected.
"""

import asyncio
import tempfile

import pytest

from openhands.sdk.agent import Agent
from openhands.sdk.conversation import Conversation, LocalConversation
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.event.error_classification import FailureKind
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.llm.exceptions import (
    LLMAuthenticationError,
    LLMServiceUnavailableError,
)
from openhands.sdk.testing import TestLLM


_RAW_LITELLM_ERROR = (
    "litellm.AuthenticationError: AnthropicException - "
    '{"type":"error","error":{"type":"authentication_error",'
    '"message":"invalid x-api-key"},'
    '"request_id":"req_011CbTfF4jtKVAB95FSH6ESb"}'
)
_FRIENDLY_SUBSTRING = "invalid or has expired"

# A Cloudflare block page: HTTP 403 with an HTML body instead of provider JSON.
_CLOUDFLARE_BLOCK_PAGE = (
    '<!DOCTYPE html>\n<html lang="en">\n<head>\n'
    "<title>Attention Required! | Cloudflare</title>\n</head>\n<body>\n"
    "<h1>Sorry, you have been blocked</h1>\n"
    "<p>You are unable to access apinex.bond</p>\n"
    "</body>\n</html>"
)


def _make_auth_failing_conversation(tmpdir: str) -> LocalConversation:
    llm = TestLLM.from_messages([LLMAuthenticationError(_RAW_LITELLM_ERROR)])
    agent = Agent(llm=llm, tools=[])
    conv = Conversation(agent=agent, persistence_dir=tmpdir, workspace=tmpdir)
    assert isinstance(conv, LocalConversation)
    conv.send_message(Message(role="user", content=[TextContent(text="hello")]))
    return conv


# ---------------------------------------------------------------------------
# Sync path (run)
# ---------------------------------------------------------------------------


def test_auth_error_run_raises_conversation_run_error():
    """ConversationRunError is still raised so server logs are unaffected."""
    with tempfile.TemporaryDirectory() as tmpdir:
        conv = _make_auth_failing_conversation(tmpdir)
        with pytest.raises(ConversationRunError) as exc_info:
            conv.run()
        assert isinstance(exc_info.value.__cause__, LLMAuthenticationError)


def test_auth_error_run_emits_friendly_detail():
    """ConversationErrorEvent.detail is user-readable, not the raw litellm string."""
    with tempfile.TemporaryDirectory() as tmpdir:
        conv = _make_auth_failing_conversation(tmpdir)
        with pytest.raises(ConversationRunError):
            conv.run()

        error_events = [
            e for e in conv.state.events if isinstance(e, ConversationErrorEvent)
        ]
        assert error_events, "Expected at least one ConversationErrorEvent"

        auth_error_event = next(
            (e for e in error_events if e.code == "LLMAuthenticationError"), None
        )
        assert auth_error_event is not None, (
            "Expected a ConversationErrorEvent with code='LLMAuthenticationError'"
        )
        assert _FRIENDLY_SUBSTRING in auth_error_event.detail, (
            f"Expected friendly message in detail, got: {auth_error_event.detail!r}"
        )
        assert _RAW_LITELLM_ERROR not in auth_error_event.detail, (
            "Raw litellm error string must not appear in the UI-facing detail"
        )


# ---------------------------------------------------------------------------
# Async path (arun)
# ---------------------------------------------------------------------------


def test_auth_error_arun_raises_conversation_run_error():
    """Async path: ConversationRunError is still raised."""
    with tempfile.TemporaryDirectory() as tmpdir:
        conv = _make_auth_failing_conversation(tmpdir)
        with pytest.raises(ConversationRunError) as exc_info:
            asyncio.run(conv.arun())
        assert isinstance(exc_info.value.__cause__, LLMAuthenticationError)


def test_auth_error_arun_emits_friendly_detail():
    """Async path: ConversationErrorEvent.detail is user-readable."""
    with tempfile.TemporaryDirectory() as tmpdir:
        conv = _make_auth_failing_conversation(tmpdir)
        with pytest.raises(ConversationRunError):
            asyncio.run(conv.arun())

        error_events = [
            e for e in conv.state.events if isinstance(e, ConversationErrorEvent)
        ]
        assert error_events, "Expected at least one ConversationErrorEvent"

        auth_error_event = next(
            (e for e in error_events if e.code == "LLMAuthenticationError"), None
        )
        assert auth_error_event is not None, (
            "Expected a ConversationErrorEvent with code='LLMAuthenticationError'"
        )
        assert _FRIENDLY_SUBSTRING in auth_error_event.detail
        assert _RAW_LITELLM_ERROR not in auth_error_event.detail


# ---------------------------------------------------------------------------
# Gateway/upstream HTML block page (#20948)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("asynchronous", [False, True])
def test_gateway_block_page_is_reported_as_upstream_failure(asynchronous: bool):
    """An HTML 403 from an intermediary is retryable and keeps its own words."""
    with tempfile.TemporaryDirectory() as tmpdir:
        llm = TestLLM.from_messages(
            [LLMServiceUnavailableError(_CLOUDFLARE_BLOCK_PAGE)]
        )
        agent = Agent(llm=llm, tools=[])
        conv = Conversation(agent=agent, persistence_dir=tmpdir, workspace=tmpdir)
        assert isinstance(conv, LocalConversation)
        conv.send_message(Message(role="user", content=[TextContent(text="hello")]))

        with pytest.raises(ConversationRunError):
            if asynchronous:
                asyncio.run(conv.arun())
            else:
                conv.run()

        error_events = [
            e for e in conv.state.events if isinstance(e, ConversationErrorEvent)
        ]
        assert not any(e.code == "LLMAuthenticationError" for e in error_events), (
            "A gateway block page must not be reported as an API-key problem"
        )

        gateway_event = next(
            e for e in error_events if e.code == "LLMServiceUnavailableError"
        )
        assert _FRIENDLY_SUBSTRING not in gateway_event.detail
        assert "Sorry, you have been blocked" in gateway_event.detail
        assert gateway_event.classification is not None
        assert gateway_event.classification.kind == FailureKind.TRANSIENT
        assert gateway_event.classification.retryable is True
        assert gateway_event.classification.user_action == "retry"
