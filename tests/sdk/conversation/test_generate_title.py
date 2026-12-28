"""Tests for the generate_title method in Conversation class."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import MagicMock, patch

import pytest

# Import LiteLLM types for proper mocking
from litellm.types.utils import Choices, Message as LiteLLMMessage, ModelResponse, Usage
from pydantic import SecretStr

from openhands.sdk.agent import Agent
from openhands.sdk.conversation import Conversation
from openhands.sdk.conversation.request import ConversationConfig
from openhands.sdk.conversation.title_utils import (
    generate_fallback_title,
    generate_title_with_llm,
)
from openhands.sdk.event.llm_convertible import MessageEvent
from openhands.sdk.llm import LLM, LLMResponse, Message, MetricsSnapshot, TextContent
from openhands.sdk.llm.auth.credentials import CredentialStore, OAuthCredentials
from openhands.sdk.llm.auth.openai import OpenAISubscriptionAuth
from openhands.sdk.settings import ACPAgentSettings
from openhands.sdk.workspace import LocalWorkspace


def create_test_agent() -> Agent:
    """Create a test agent."""
    llm = LLM(model="gpt-4o-mini", api_key=SecretStr("test-key"), usage_id="test")
    return Agent(llm=llm, tools=[])


def create_user_message_event(content: str) -> MessageEvent:
    """Create a test MessageEvent with user content."""
    return MessageEvent(
        llm_message=Message(role="user", content=[TextContent(text=content)]),
        source="user",
    )


def create_mock_llm_response(content: str) -> LLMResponse:
    """Create a properly structured LiteLLM mock response."""
    # Create LiteLLM message
    message = LiteLLMMessage(content=content, role="assistant")

    # Create choice
    choice = Choices(finish_reason="stop", index=0, message=message)

    # Create usage
    usage = Usage(
        prompt_tokens=10,
        completion_tokens=5,
        total_tokens=15,
    )

    # Create ModelResponse
    model_response = ModelResponse(
        id="test-id",
        choices=[choice],
        created=1234567890,
        model="gpt-4o-mini",
        object="chat.completion",
        usage=usage,
    )
    message = Message.from_llm_chat_message(choice["message"])
    metrics = MetricsSnapshot(
        model_name="gpt-4o-mini",
        accumulated_cost=0.0,
        max_budget_per_task=None,
        accumulated_token_usage=None,
    )
    return LLMResponse(
        message=message,
        metrics=metrics,
        raw_response=model_response,
    )


def get_completion_user_prompt(mock_completion: MagicMock) -> str:
    messages = mock_completion.call_args.kwargs["messages"]
    content = messages[1].content[0]
    assert isinstance(content, TextContent)
    return content.text


@patch("openhands.sdk.llm.llm.LLM.completion")
def test_generate_title_without_llm_uses_agent_llm(mock_completion):
    """Without an explicit LLM, generate_title falls back to the agent's LLM.

    This preserves backwards-compatible behavior for callers that don't
    configure a dedicated title LLM.
    """
    agent = create_test_agent()
    conv = Conversation(agent=agent, visualizer=None)

    user_message = create_user_message_event("Help me create a Python script")
    conv.state.events.append(user_message)

    mock_completion.return_value = create_mock_llm_response("Create Python Script")

    title = conv.generate_title()

    assert title == "Create Python Script"
    mock_completion.assert_called_once()


def test_generate_title_skips_llm_for_settings_built_acp_agent(tmp_path):
    agent = ACPAgentSettings(
        acp_server="custom", acp_command=["true"], acp_model="claude-opus-4-7"
    ).create_agent()
    conv = Conversation(agent=agent, workspace=str(tmp_path), visualizer=None)
    conv.state.events.append(create_user_message_event("Fix the login bug"))

    with patch(
        "openhands.sdk.conversation.title_utils.generate_title_with_llm"
    ) as mock_llm_title:
        title = conv.generate_title()

    assert title == "Fix the login bug"
    mock_llm_title.assert_not_called()


def test_generate_title_no_user_messages():
    """Test generate_title raises ValueError when no user messages exist."""
    agent = create_test_agent()
    conv = Conversation(agent=agent, visualizer=None)

    # Don't add any user messages - the conversation might have system messages

    # Should raise ValueError
    with pytest.raises(
        ValueError, match="No user messages found in conversation events"
    ):
        conv.generate_title()


@patch("openhands.sdk.llm.llm.LLM.completion")
def test_generate_title_llm_error_fallback(mock_completion):
    """Test generate_title falls back to simple truncation when LLM fails."""
    agent = create_test_agent()
    conv = Conversation(agent=agent, visualizer=None)

    # Add a user message
    user_message = create_user_message_event("Fix the bug in my application")
    conv.state.events.append(user_message)

    # Create an LLM to pass explicitly
    custom_llm = LLM(model="gpt-4o-mini", api_key=SecretStr("key"), usage_id="err")

    # Mock the LLM to raise an exception
    mock_completion.side_effect = Exception("LLM error")

    # Generate title with explicit LLM (should fall back to truncation on error)
    title = conv.generate_title(llm=custom_llm)

    # Verify fallback title was generated
    assert title == "Fix the bug in my application"


@patch("openhands.sdk.llm.llm.LLM.completion")
def test_generate_title_with_llm_invokes_on_error(mock_completion):
    """generate_title_with_llm reports the swallowed LLM error via on_error
    (the opt-in seam used to surface it to clients — issue #16686) while still
    returning None so callers fall back to truncation."""
    custom_llm = LLM(model="gpt-4o-mini", api_key=SecretStr("key"), usage_id="err")
    mock_completion.side_effect = Exception("model does not exist")

    seen: list[Exception] = []
    result = generate_title_with_llm("Fix the bug", custom_llm, on_error=seen.append)

    assert result is None
    assert len(seen) == 1
    assert str(seen[0]) == "model does not exist"


@patch("openhands.sdk.llm.llm.LLM.completion")
def test_generate_title_with_llm_renders_custom_prompt_placeholders(mock_completion):
    custom_llm = LLM(model="gpt-4o-mini", api_key=SecretStr("key"), usage_id="test")
    mock_completion.return_value = create_mock_llm_response("Fix Login")

    result = generate_title_with_llm(
        "Fix the login bug",
        custom_llm,
        max_length=32,
        prompt=(
            "Return a title under {max_length} characters for: {conversation_content}"
        ),
    )

    assert result == "Fix Login"
    assert get_completion_user_prompt(mock_completion) == (
        "Return a title under 32 characters for: Fix the login bug"
    )


@patch("openhands.sdk.llm.llm.LLM.completion")
def test_generate_title_with_llm_appends_content_to_custom_prompt(mock_completion):
    custom_llm = LLM(model="gpt-4o-mini", api_key=SecretStr("key"), usage_id="test")
    mock_completion.return_value = create_mock_llm_response("Fix Login")

    generate_title_with_llm(
        "Fix the login bug",
        custom_llm,
        prompt="Use sentence case without an emoji.",
    )

    assert get_completion_user_prompt(mock_completion) == (
        "Use sentence case without an emoji.\n\n"
        "Conversation content:\nFix the login bug"
    )


@pytest.mark.parametrize("prompt", [None, "", "   "])
@patch("openhands.sdk.llm.llm.LLM.completion")
def test_generate_title_with_llm_uses_default_for_blank_prompt(mock_completion, prompt):
    custom_llm = LLM(model="gpt-4o-mini", api_key=SecretStr("key"), usage_id="test")
    mock_completion.return_value = create_mock_llm_response("🐛 Fix Login")

    generate_title_with_llm("Fix the login bug", custom_llm, prompt=prompt)

    user_prompt = get_completion_user_prompt(mock_completion)
    assert user_prompt.startswith("Generate a title (maximum 50 characters)")
    assert "emoji" not in user_prompt.lower()


@patch("openhands.sdk.llm.llm.LLM.completion")
def test_generate_title_truncation_respects_max_length(mock_completion):
    """When LLM fails, truncation fallback respects max_length."""
    agent = create_test_agent()
    conv = Conversation(agent=agent, visualizer=None)

    # Add a user message that is longer than max_length
    long_message = "Create a web application with advanced features and database"
    user_message = create_user_message_event(long_message)
    conv.state.events.append(user_message)

    # Force LLM failure to exercise the truncation fallback path
    mock_completion.side_effect = Exception("LLM error")

    title = conv.generate_title(max_length=20)

    assert len(title) <= 20
    assert title.endswith("...")


@patch("openhands.sdk.llm.llm.LLM.completion")
def test_generate_title_with_llm_truncates_long_response(mock_completion):
    """Test generate_title truncates long LLM responses to max_length."""
    agent = create_test_agent()
    conv = Conversation(agent=agent, visualizer=None)

    # Add a user message
    user_message = create_user_message_event("Create a web application")
    conv.state.events.append(user_message)

    # Create an LLM to pass explicitly
    custom_llm = LLM(model="gpt-4o-mini", api_key=SecretStr("key"), usage_id="test")

    # Mock the LLM response with a long title
    mock_response = create_mock_llm_response(
        "Create a Complex Web Application with Database"
    )
    mock_completion.return_value = mock_response

    # Generate title with max_length=20 and explicit LLM
    title = conv.generate_title(llm=custom_llm, max_length=20)

    # Verify the title was truncated
    assert len(title) <= 20
    assert title.endswith("...")


@patch("openhands.sdk.llm.llm.LLM.completion")
def test_generate_title_with_custom_llm(mock_completion):
    """Test generate_title with a custom LLM provided."""
    agent = create_test_agent()
    conv = Conversation(agent=agent, visualizer=None)

    # Add a user message
    user_message = create_user_message_event("Debug my code")
    conv.state.events.append(user_message)

    # Create a custom LLM
    custom_llm = LLM(
        model="gpt-3.5-turbo", api_key=SecretStr("custom-key"), usage_id="custom"
    )

    # Mock the custom LLM response
    mock_response = create_mock_llm_response("Debug Code Issue")
    mock_completion.return_value = mock_response

    # Generate title with custom LLM
    title = conv.generate_title(llm=custom_llm)

    # Verify the title was generated
    assert title == "Debug Code Issue"


@patch("openhands.sdk.llm.llm.LLM.completion")
def test_generate_title_empty_llm_response_fallback(mock_completion):
    """Test generate_title falls back when LLM returns empty response."""
    agent = create_test_agent()
    conv = Conversation(agent=agent, visualizer=None)

    # Add a user message
    user_message = create_user_message_event("Help with testing")
    conv.state.events.append(user_message)

    # Create an LLM to pass explicitly
    custom_llm = LLM(model="gpt-4o-mini", api_key=SecretStr("key"), usage_id="empty")

    # Mock the LLM response with empty content
    mock_response = MagicMock()
    mock_response.choices = []
    mock_completion.return_value = mock_response

    # Generate title with explicit LLM (falls back to truncation on empty response)
    title = conv.generate_title(llm=custom_llm)

    # Verify fallback title was generated
    assert title == "Help with testing"


def create_mock_model_response(content: str) -> ModelResponse:
    """A raw litellm ModelResponse, as returned by ``LLM._transport_call``."""
    return ModelResponse(
        id="test-id",
        choices=[
            Choices(
                finish_reason="stop",
                index=0,
                message=LiteLLMMessage(content=content, role="assistant"),
            )
        ],
        created=1234567890,
        model="gpt-4o-mini",
        object="chat.completion",
        usage=Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15),
    )


@patch("openhands.sdk.llm.llm.LLM._transport_call", autospec=True)
def test_generate_title_disables_streaming_when_llm_streams(mock_transport):
    """Regression test (sibling of PR #3901): a ``stream=True`` agent LLM must
    still generate a title even though title generation passes no ``on_token``
    callback. Patching ``_transport_call`` keeps the real streaming guard in
    ``completion()`` live, so the bug reproduces without the fix.
    """
    streaming_llm = LLM(
        model="gpt-4o-mini",
        api_key=SecretStr("test-key"),
        usage_id="title-stream-test",
        stream=True,
    )
    agent = Agent(llm=streaming_llm, tools=[])
    conv = Conversation(agent=agent, visualizer=None)

    user_message = create_user_message_event("Help me create a Python script")
    conv.state.events.append(user_message)

    mock_transport.return_value = create_mock_model_response("Create Python Script")

    title = conv.generate_title()

    # The title came from the LLM, not the truncation fallback.
    assert title == "Create Python Script"
    mock_transport.assert_called_once()
    # Streaming was disabled on a copy; the agent's own LLM is untouched.
    assert mock_transport.call_args.kwargs["enable_streaming"] is False
    assert mock_transport.call_args.kwargs["on_token"] is None
    assert streaming_llm.stream is True


@pytest.fixture
def title_http_server():
    requests = []
    title = "Fix title transport"

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, body))
            if self.path == "/v1/responses":
                response = {
                    "id": "resp_title",
                    "object": "response",
                    "created_at": 1,
                    "status": "completed",
                    "model": "gpt-5.6-luna",
                    "output": [
                        {
                            "id": "msg_title",
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [
                                {
                                    "type": "output_text",
                                    "text": title,
                                    "annotations": [],
                                }
                            ],
                        }
                    ],
                    "usage": {
                        "input_tokens": 10,
                        "output_tokens": 4,
                        "total_tokens": 14,
                    },
                }
                if body.get("stream"):
                    payload = (
                        "event: response.completed\ndata: "
                        + json.dumps(
                            {
                                "type": "response.completed",
                                "sequence_number": 1,
                                "response": response,
                            }
                        )
                        + "\n\n"
                    ).encode()
                    content_type = "text/event-stream"
                else:
                    payload = json.dumps(response).encode()
                    content_type = "application/json"
            else:
                payload = json.dumps(
                    {
                        "id": "chat_title",
                        "object": "chat.completion",
                        "created": 1,
                        "model": "gpt-4o-mini",
                        "choices": [
                            {
                                "index": 0,
                                "finish_reason": "stop",
                                "message": {"role": "assistant", "content": title},
                            }
                        ],
                        "usage": {
                            "prompt_tokens": 10,
                            "completion_tokens": 4,
                            "total_tokens": 14,
                        },
                    }
                ).encode()
                content_type = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, format, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.parametrize("mode", ["chat", "responses", "subscription"])
def test_title_uses_real_http_transport(title_http_server, tmp_path, mode):
    base_url, requests = title_http_server
    if mode == "subscription":
        auth = OpenAISubscriptionAuth(
            credential_store=CredentialStore(tmp_path / "auth")
        )
        llm = auth.create_llm(
            model="gpt-5.6-luna",
            credentials=OAuthCredentials(
                vendor="openai",
                access_token="local-test-token",
                refresh_token="unused-test-token",
                expires_at=int(time.time() * 1000) + 3600000,
            ),
        )
        llm = llm.model_copy(update={"base_url": base_url, "num_retries": 0})
    else:
        llm = LLM(
            model="openai/gpt-4o-mini",
            api_key=SecretStr("local-test-key"),
            base_url=base_url,
            api_mode=mode,
            stream=True,
            num_retries=0,
        )
    errors = []
    assert (
        generate_title_with_llm("Fix the title", llm, on_error=errors.append)
        == "Fix title transport"
    )
    assert not errors
    assert len(requests) == 1
    path, body = requests[0]
    assert path == ("/v1/chat/completions" if mode == "chat" else "/v1/responses")
    assert bool(body.get("stream")) == (mode == "subscription")
    if mode != "chat":
        assert body["store"] is False


@pytest.mark.parametrize(
    "prompt",
    [
        None,
        "Title: {conversation_content}",
        "Return only a title.",
        "Keep the title faithful to the request. " * 100 + "{conversation_content}",
    ],
)
def test_title_preserves_full_input_over_http(title_http_server, prompt):
    base_url, requests = title_http_server
    message = "Background context. " * 100 + "Investigate the Zephyr login failure."
    llm = LLM(
        model="openai/gpt-4o-mini",
        api_key=SecretStr("local-test-key"),
        base_url=base_url,
        num_retries=0,
    )

    assert generate_title_with_llm(message, llm, prompt=prompt) == "Fix title transport"
    assert len(requests) == 1
    body = requests[0][1]
    assert message in json.dumps(body["messages"], ensure_ascii=False)
    assert "...(truncated)" not in json.dumps(body["messages"])
    if prompt is not None:
        assert prompt.replace("{conversation_content}", message) in json.dumps(
            body["messages"], ensure_ascii=False
        )


@pytest.mark.parametrize(
    ("prompt", "expected_user_prompt"),
    [
        (
            "Title: {conversation_content}",
            "Title: Explain f'limit={max_length}' and {conversation_content}.",
        ),
        (
            "Limit {max_length}: {conversation_content}",
            "Limit 32: Explain f'limit={max_length}' and {conversation_content}.",
        ),
        (
            "{conversation_content} (max {max_length})",
            "Explain f'limit={max_length}' and {conversation_content}. (max 32)",
        ),
        (
            "Write a title under {max_length} characters.",
            "Write a title under 32 characters.\n\n"
            "Conversation content:\n"
            "Explain f'limit={max_length}' and {conversation_content}.",
        ),
        (
            None,
            "Generate a title (maximum 32 characters) "
            "for a conversation that starts with this message:\n\n"
            "Explain f'limit={max_length}' and {conversation_content}.",
        ),
    ],
    ids=[
        "inline-content-only",
        "max-length-before-content",
        "max-length-after-content",
        "appended-content",
        "default-prompt",
    ],
)
def test_custom_title_prompt_keeps_literal_placeholders_in_user_message(
    title_http_server, prompt, expected_user_prompt
):
    base_url, requests = title_http_server
    message = "Explain f'limit={max_length}' and {conversation_content}."
    llm = LLM(
        model="openai/gpt-4o-mini",
        api_key=SecretStr("local-test-key"),
        base_url=base_url,
        num_retries=0,
    )

    assert (
        generate_title_with_llm(message, llm, max_length=32, prompt=prompt)
        == "Fix title transport"
    )
    assert len(requests) == 1
    user_message = next(m for m in requests[0][1]["messages"] if m["role"] == "user")
    content = user_message["content"]
    sent_text = content if isinstance(content, str) else content[0]["text"]
    assert sent_text == expected_user_prompt


def test_title_prompt_accepts_long_content_and_round_trips(tmp_path):
    prompt = "Use the complete writing guidance. " * 100
    config = ConversationConfig(
        workspace=LocalWorkspace(working_dir=str(tmp_path)),
        prompt=prompt,
    )

    assert config.prompt == prompt
    assert (
        ConversationConfig.model_validate_json(config.model_dump_json()).prompt
        == prompt
    )
    assert "maxLength" not in json.dumps(
        ConversationConfig.model_json_schema()["properties"]["prompt"]
    )


@patch("openhands.sdk.llm.llm.LLM.completion")
def test_generate_title_strips_inline_reasoning(mock_completion):
    """Guards #4530.

    Providers that do not split chain-of-thought into `reasoning_content` return it
    inline as `<think>...</think>`. The title is consumed verbatim, so without
    stripping, truncation to `max_length` keeps the reasoning and discards the title.
    """
    llm = LLM(model="qwen3-32b", api_key=SecretStr("test-key"), usage_id="t")
    mock_completion.return_value = create_mock_llm_response(
        "<think>The user wants a CSV summary script. I will pick the features "
        "emoji and keep it short.</think>✨ Summarise a CSV in Python"
    )

    title = generate_title_with_llm("Help me summarise a CSV", llm)

    assert title == "✨ Summarise a CSV in Python"


@patch("openhands.sdk.llm.llm.LLM.completion")
def test_generate_title_strips_unterminated_reasoning(mock_completion):
    """An unterminated block means the response was cut mid-thought, so there is no
    title to salvage and the caller falls back to a truncated message title."""
    llm = LLM(model="qwen3-32b", api_key=SecretStr("test-key"), usage_id="t")
    mock_completion.return_value = create_mock_llm_response(
        "<think>Let me consider what this conversation is really about"
    )

    assert generate_title_with_llm("Help me summarise a CSV", llm) is None


@patch("openhands.sdk.llm.llm.LLM.completion")
def test_generate_title_keeps_text_without_reasoning(mock_completion):
    """A normal response is unaffected."""
    llm = LLM(model="gpt-4o-mini", api_key=SecretStr("test-key"), usage_id="t")
    mock_completion.return_value = create_mock_llm_response("✨ Create Python Script")

    assert generate_title_with_llm("Help me write a script", llm) == (
        "✨ Create Python Script"
    )


@pytest.mark.parametrize("max_length", [0, 1, 2])
def test_fallback_title_never_exceeds_tiny_max_length(max_length):
    assert len(generate_fallback_title("hello world", max_length)) <= max_length
