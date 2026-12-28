"""Conversation error events for HTML gateway/block-page LLM failures.

Regression tests for OpenHands/OpenHands#20948: an HTML block page surfaced
as a provider failure must not be recorded as ``LLMAuthenticationError`` and
must be classified as a transient provider failure with the raw upstream
message (truncated) in the event detail.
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
from openhands.sdk.llm.exceptions import LLMServiceUnavailableError
from openhands.sdk.testing import TestLLM


_HTML_BLOCK_PAGE = (
    "<!DOCTYPE html>\n"
    "<html><head><title>Attention Required! | Cloudflare</title></head>"
    "<body><h1>Sorry, you have been blocked</h1>"
    "<p>Unauthorized. Access denied.</p>"
    + "<p>gateway diagnostics padding</p>" * 200
    + "</body></html>"
)
_RAW_HTML_ERROR = (
    "litellm.InternalServerError: InternalServerError: OpenAIException - "
    "Empty or invalid response from LLM endpoint. Received: " + _HTML_BLOCK_PAGE
)
_FRIENDLY_AUTH_SUBSTRING = "appears to be invalid or has expired"


def _make_html_failing_conversation(tmpdir: str) -> LocalConversation:
    llm = TestLLM.from_messages([LLMServiceUnavailableError(_RAW_HTML_ERROR)])
    agent = Agent(llm=llm, tools=[])
    conv = Conversation(agent=agent, persistence_dir=tmpdir, workspace=tmpdir)
    assert isinstance(conv, LocalConversation)
    conv.send_message(Message(role="user", content=[TextContent(text="hello")]))
    return conv


def _assert_html_error_event(conv: LocalConversation) -> None:
    error_events = [
        e for e in conv.state.events if isinstance(e, ConversationErrorEvent)
    ]
    assert error_events, "Expected at least one ConversationErrorEvent"
    assert all(e.code != "LLMAuthenticationError" for e in error_events)

    event = error_events[-1]
    assert event.code == "LLMServiceUnavailableError"
    assert event.classification is not None
    assert event.classification.kind == FailureKind.TRANSIENT
    assert event.classification.retryable is True
    assert event.classification.user_action != "settings"

    assert _FRIENDLY_AUTH_SUBSTRING not in event.detail
    assert "Cloudflare" in event.detail
    assert len(event.detail) < len(_RAW_HTML_ERROR)
    assert "truncated" in event.detail.lower()


def test_html_block_page_run_emits_transient_error_event():
    with tempfile.TemporaryDirectory() as tmpdir:
        conv = _make_html_failing_conversation(tmpdir)
        with pytest.raises(ConversationRunError):
            conv.run()
        _assert_html_error_event(conv)


def test_html_block_page_arun_emits_transient_error_event():
    with tempfile.TemporaryDirectory() as tmpdir:
        conv = _make_html_failing_conversation(tmpdir)
        with pytest.raises(ConversationRunError):
            asyncio.run(conv.arun())
        _assert_html_error_event(conv)
