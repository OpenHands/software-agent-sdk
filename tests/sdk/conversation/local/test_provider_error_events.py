"""Conversation-level tests for normalized LLM provider error events.

Verifies that unmapped provider errors (404 not-found, 403 permission-denied,
status-carrying generic API errors, and unknown provider exceptions) emit
stable SDK error codes and sanitized, actionable details in both sync ``run()``
and async ``arun()``, while preserving the original exception on ``__cause__``.
"""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import httpx
import pytest
from litellm.exceptions import (
    APIError,
    BadGatewayError,
    NotFoundError,
    OpenAIError as LiteLLMOpenAIError,
    PermissionDeniedError,
)
from openai import OpenAIError as OpenAISDKError
from pydantic import SecretStr

from openhands.sdk.agent import Agent
from openhands.sdk.conversation import Conversation, LocalConversation
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.event.error_classification import FailureKind
from openhands.sdk.llm import LLM, Message, TextContent
from openhands.sdk.llm.exceptions import (
    LLMAuthenticationError,
    LLMBadRequestError,
    LLMError,
    LLMNotFoundError,
    LLMProviderError,
    LLMServiceUnavailableError,
)
from openhands.sdk.testing import TestLLM


_SECRET_MARKER = "sk-provider-secret-9999"
_RAW_PAYLOAD_MARKER = "raw-provider-internal-payload"


@pytest.fixture
def failing_http_provider(monkeypatch):
    """Loopback OpenAI-compatible HTTP endpoint returning a configured error."""
    for var in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy"):
        monkeypatch.delenv(var, raising=False)
    for var in ("ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")

    state: dict[str, object] = {"status": 404}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            status = state["status"]
            assert isinstance(status, int)
            payload = json.dumps(
                {
                    "error": {
                        "type": "provider_error",
                        "message": f"{_RAW_PAYLOAD_MARKER} {_SECRET_MARKER}",
                        "code": str(status),
                    }
                }
            ).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _make_conversation(llm: LLM, workspace: str) -> LocalConversation:
    agent = Agent(llm=llm, tools=[])
    conv = Conversation(agent=agent, persistence_dir=workspace, workspace=workspace)
    assert isinstance(conv, LocalConversation)
    conv.send_message(Message(role="user", content=[TextContent(text="hello")]))
    return conv


def _single_error_event(conv: LocalConversation) -> ConversationErrorEvent:
    events = [e for e in conv.state.events if isinstance(e, ConversationErrorEvent)]
    assert len(events) == 1
    return events[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "status",
        "expected_exc_type",
        "expected_code",
        "expected_kind",
        "expected_cause_type",
    ),
    [
        pytest.param(
            404,
            LLMNotFoundError,
            "LLMNotFoundError",
            FailureKind.CONFIG,
            NotFoundError,
            id="http_404_not_found",
        ),
        pytest.param(
            403,
            LLMAuthenticationError,
            "LLMAuthenticationError",
            FailureKind.AUTH,
            APIError,
            id="http_403_permission_denied",
        ),
        pytest.param(
            418,
            LLMBadRequestError,
            "LLMBadRequestError",
            FailureKind.CONFIG,
            APIError,
            id="http_418_generic_4xx",
        ),
        pytest.param(
            502,
            LLMServiceUnavailableError,
            "LLMServiceUnavailableError",
            FailureKind.TRANSIENT,
            BadGatewayError,
            id="http_502_bad_gateway",
        ),
    ],
)
async def test_http_provider_errors_normalize_identically_in_run_and_arun(
    failing_http_provider,
    tmp_path,
    status: int,
    expected_exc_type: type[LLMError],
    expected_code: str,
    expected_kind: FailureKind,
    expected_cause_type: type[Exception],
):
    base_url, state = failing_http_provider
    state["status"] = status

    def build_llm() -> LLM:
        return LLM(
            model="openai/gpt-4o",
            base_url=base_url,
            api_key=SecretStr("test-key"),
            num_retries=0,
            usage_id="provider-err-test",
        )

    sync_dir = tmp_path / "sync"
    sync_dir.mkdir()
    sync_conv = _make_conversation(build_llm(), str(sync_dir))
    with pytest.raises(ConversationRunError) as sync_exc:
        sync_conv.run()

    async_dir = tmp_path / "async"
    async_dir.mkdir()
    async_conv = _make_conversation(build_llm(), str(async_dir))
    with pytest.raises(ConversationRunError) as async_exc:
        await async_conv.arun()

    sync_event = _single_error_event(sync_conv)
    async_event = _single_error_event(async_conv)

    # Sync run() and async arun() emit the exact same stable code and detail.
    assert sync_event.code == expected_code
    assert async_event.code == sync_event.code
    assert async_event.detail == sync_event.detail
    assert sync_event.classification is not None
    assert async_event.classification == sync_event.classification
    assert sync_event.classification.kind == expected_kind

    # User-facing detail never exposes raw provider payload or credentials.
    assert sync_event.detail.strip()
    assert _RAW_PAYLOAD_MARKER not in sync_event.detail
    assert _SECRET_MARKER not in sync_event.detail

    # Chained cause retains the original provider exception for server logging.
    for run_exc in (sync_exc.value, async_exc.value):
        assert isinstance(run_exc.__cause__, expected_exc_type)
        assert isinstance(run_exc.__cause__.__cause__, expected_cause_type)
        assert _RAW_PAYLOAD_MARKER in str(run_exc.__cause__.__cause__)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("raw_error", "expected_exc_type", "expected_code", "expected_kind"),
    [
        pytest.param(
            NotFoundError(
                f"{_RAW_PAYLOAD_MARKER} {_SECRET_MARKER}",
                "missing-model",
                "openai",
            ),
            LLMNotFoundError,
            "LLMNotFoundError",
            FailureKind.CONFIG,
            id="direct_not_found",
        ),
        pytest.param(
            PermissionDeniedError(
                f"{_RAW_PAYLOAD_MARKER} {_SECRET_MARKER}",
                "bedrock",
                "claude",
                httpx.Response(
                    403,
                    request=httpx.Request("POST", "https://example.test"),
                ),
            ),
            LLMAuthenticationError,
            "LLMAuthenticationError",
            FailureKind.AUTH,
            id="direct_permission_denied",
        ),
        pytest.param(
            APIError(
                418,
                f"{_RAW_PAYLOAD_MARKER} {_SECRET_MARKER}",
                "openai",
                "gpt-4o",
            ),
            LLMBadRequestError,
            "LLMBadRequestError",
            FailureKind.CONFIG,
            id="direct_api_error_418",
        ),
        pytest.param(
            LiteLLMOpenAIError(f"{_RAW_PAYLOAD_MARKER} {_SECRET_MARKER}"),
            LLMProviderError,
            "LLMProviderError",
            FailureKind.UNKNOWN,
            id="unknown_litellm_provider_error",
        ),
        pytest.param(
            type("MysteryVendorError", (OpenAISDKError,), {})(
                f"{_RAW_PAYLOAD_MARKER} {_SECRET_MARKER}"
            ),
            LLMProviderError,
            "LLMProviderError",
            FailureKind.UNKNOWN,
            id="unknown_vendor_subclass_error",
        ),
    ],
)
async def test_direct_unmapped_provider_errors_normalize_in_run_and_arun(
    tmp_path,
    raw_error: Exception,
    expected_exc_type: type[LLMError],
    expected_code: str,
    expected_kind: FailureKind,
):
    """Defense in depth: even provider errors bypassing LLM._handle_error normalize."""
    sync_dir = tmp_path / "sync"
    sync_dir.mkdir()
    sync_conv = _make_conversation(TestLLM.from_messages([raw_error]), str(sync_dir))
    with pytest.raises(ConversationRunError) as sync_exc:
        sync_conv.run()

    async_dir = tmp_path / "async"
    async_dir.mkdir()
    async_conv = _make_conversation(TestLLM.from_messages([raw_error]), str(async_dir))
    with pytest.raises(ConversationRunError) as async_exc:
        await async_conv.arun()

    sync_event = _single_error_event(sync_conv)
    async_event = _single_error_event(async_conv)

    assert sync_event.code == expected_code
    assert async_event.code == expected_code
    assert async_event.detail == sync_event.detail
    assert sync_event.classification is not None
    assert sync_event.classification.kind == expected_kind
    assert async_event.classification == sync_event.classification
    assert _RAW_PAYLOAD_MARKER not in sync_event.detail
    assert _SECRET_MARKER not in sync_event.detail

    for run_exc in (sync_exc.value, async_exc.value):
        assert isinstance(run_exc.__cause__, expected_exc_type)
        assert run_exc.__cause__.__cause__ is raw_error


@pytest.mark.asyncio
async def test_unknown_provider_error_through_real_llm_normalizes_in_run_and_arun(
    monkeypatch, tmp_path
):
    """Unknown provider exception raised by transport maps to LLMProviderError."""

    class MysteryProviderError(OpenAISDKError):
        pass

    raw_error = MysteryProviderError(f"{_RAW_PAYLOAD_MARKER} {_SECRET_MARKER}")

    def fail_sync(*args, **kwargs):
        raise raw_error

    async def fail_async(*args, **kwargs):
        raise raw_error

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", fail_sync)
    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_acompletion", fail_async)

    def build_llm() -> LLM:
        return LLM(
            model="openai/gpt-4o",
            api_key=SecretStr("test-key"),
            num_retries=0,
            usage_id="unknown-provider-err-test",
        )

    sync_dir = tmp_path / "sync"
    sync_dir.mkdir()
    sync_conv = _make_conversation(build_llm(), str(sync_dir))
    with pytest.raises(ConversationRunError) as sync_exc:
        sync_conv.run()

    async_dir = tmp_path / "async"
    async_dir.mkdir()
    async_conv = _make_conversation(build_llm(), str(async_dir))
    with pytest.raises(ConversationRunError) as async_exc:
        await async_conv.arun()

    sync_event = _single_error_event(sync_conv)
    async_event = _single_error_event(async_conv)

    assert sync_event.code == "LLMProviderError"
    assert async_event.code == "LLMProviderError"
    assert async_event.detail == sync_event.detail
    assert sync_event.classification is not None
    assert sync_event.classification.kind == FailureKind.UNKNOWN
    assert async_event.classification == sync_event.classification
    assert _RAW_PAYLOAD_MARKER not in sync_event.detail
    assert _SECRET_MARKER not in sync_event.detail

    for run_exc in (sync_exc.value, async_exc.value):
        assert isinstance(run_exc.__cause__, LLMProviderError)
        assert run_exc.__cause__.__cause__ is raw_error


@pytest.mark.asyncio
async def test_non_provider_exception_keeps_original_code_in_run_and_arun(tmp_path):
    """Control: non-provider exceptions are not rewritten to LLMProviderError."""
    raw_error = ValueError("local validation failure")

    sync_dir = tmp_path / "sync"
    sync_dir.mkdir()
    sync_conv = _make_conversation(TestLLM.from_messages([raw_error]), str(sync_dir))
    with pytest.raises(ConversationRunError) as sync_exc:
        sync_conv.run()

    async_dir = tmp_path / "async"
    async_dir.mkdir()
    async_conv = _make_conversation(TestLLM.from_messages([raw_error]), str(async_dir))
    with pytest.raises(ConversationRunError) as async_exc:
        await async_conv.arun()

    sync_event = _single_error_event(sync_conv)
    async_event = _single_error_event(async_conv)

    assert sync_event.code == "ValueError"
    assert async_event.code == "ValueError"
    assert sync_event.detail == "local validation failure"
    assert async_event.detail == "local validation failure"
    assert sync_exc.value.__cause__ is raw_error
    assert async_exc.value.__cause__ is raw_error
