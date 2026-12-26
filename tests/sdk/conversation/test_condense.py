"""Tests for condense functionality in conversation classes."""

import json
from collections.abc import Sequence
from contextlib import closing
from typing import ClassVar
from unittest.mock import Mock, patch

import pytest
from litellm import get_llm_provider
from litellm.types.utils import Choices, Message as LiteLLMMessage, ModelResponse, Usage
from pydantic import SecretStr

from openhands.sdk.agent import Agent
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from openhands.sdk.context.condenser.utils import get_total_token_count
from openhands.sdk.context.view import View
from openhands.sdk.conversation import Conversation
from openhands.sdk.conversation.impl.remote_conversation import RemoteConversation
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import LLMConvertibleEvent
from openhands.sdk.event.llm_convertible import (
    ActionEvent,
    MessageEvent,
    ObservationEvent,
)
from openhands.sdk.llm import (
    LLM,
    ImageContent,
    LLMResponse,
    Message,
    MessageToolCall,
    MetricsSnapshot,
    TextContent,
    ThinkingBlock,
)
from openhands.sdk.security.confirmation_policy import AlwaysConfirm
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import (
    Action,
    Observation,
    Tool,
    ToolDefinition,
    ToolExecutor,
    register_tool,
)
from openhands.sdk.workspace import RemoteWorkspace
from tests.sdk.conversation.conftest import create_mock_http_client


# ---------------------------------------------------------------------------
# Test helpers
# ---------------------------------------------------------------------------


class CondenseTestMockAction(Action):
    command: str


class CondenseTestMockObservation(Observation):
    result: str

    @property
    def to_llm_content(self) -> Sequence[TextContent | ImageContent]:
        return [TextContent(text=self.result)]


class CondenseTestExecutor(
    ToolExecutor[CondenseTestMockAction, CondenseTestMockObservation]
):
    def __call__(
        self,
        action: CondenseTestMockAction,
        conversation=None,  # noqa: ARG002
    ) -> CondenseTestMockObservation:
        return CondenseTestMockObservation(result=f"Executed: {action.command}")


class CondenseTestTool(
    ToolDefinition[CondenseTestMockAction, CondenseTestMockObservation]
):
    name: ClassVar[str] = "condense_test_tool"

    @classmethod
    def create(cls, conv_state=None, **params) -> Sequence["CondenseTestTool"]:  # noqa: ARG003
        return [
            cls(
                description="Runs a command",
                action_type=CondenseTestMockAction,
                observation_type=CondenseTestMockObservation,
                executor=CondenseTestExecutor(),
            )
        ]


def create_test_agent() -> Agent:
    llm = LLM(model="gpt-4o-mini", api_key=SecretStr("test-key"), usage_id="test-llm")
    return Agent(llm=llm, tools=[])


def create_test_agent_with_condenser() -> Agent:
    llm = LLM(model="gpt-4o-mini", api_key=SecretStr("test-key"), usage_id="test-llm")
    condenser_llm = LLM(
        model="gpt-4o-mini",
        api_key=SecretStr("test-key"),
        usage_id="test-condenser-llm",
    )
    condenser = LLMSummarizingCondenser(llm=condenser_llm, max_size=100, keep_first=5)
    return Agent(llm=llm, condenser=condenser, tools=[])


def create_mock_llm_response(content: str) -> LLMResponse:
    """Create a minimal, properly structured LLM response."""
    message = LiteLLMMessage(content=content, role="assistant")
    choice = Choices(finish_reason="stop", index=0, message=message)
    usage = Usage(prompt_tokens=10, completion_tokens=5, total_tokens=15)

    model_response = ModelResponse(
        id="test-id",
        choices=[choice],
        created=1234567890,
        model="gpt-4o-mini",
        object="chat.completion",
        usage=usage,
    )

    msg = Message.from_llm_chat_message(choice["message"])
    metrics = MetricsSnapshot(
        model_name="gpt-4o-mini",
        accumulated_cost=0.0,
        max_budget_per_task=None,
        accumulated_token_usage=None,
    )

    return LLMResponse(message=msg, metrics=metrics, raw_response=model_response)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def agent() -> Agent:
    return create_test_agent()


@pytest.fixture
def agent_with_condenser() -> Agent:
    return create_test_agent_with_condenser()


# ---------------------------------------------------------------------------
# Tests for LocalConversation.condense()
# ---------------------------------------------------------------------------


def test_local_conversation_condense_without_condenser(tmp_path, agent):
    """condense raises ValueError when no condenser is configured."""
    conv = Conversation(
        agent=agent,
        persistence_dir=str(tmp_path),
        workspace=str(tmp_path),
    )

    # Add some events to create history
    conv.state.events.append(
        MessageEvent(
            source="user",
            llm_message=Message(
                role="user",
                content=[TextContent(text="Hello, how are you?")],
            ),
        )
    )

    # Call condense should raise ValueError
    with pytest.raises(
        ValueError, match="Cannot condense conversation: No condenser configured"
    ):
        conv.condense()


@patch(
    "openhands.sdk.context.condenser.llm_summarizing_condenser.LLMSummarizingCondenser.condense"
)
def test_local_conversation_condense_with_condenser(
    mock_condense, tmp_path, agent_with_condenser
):
    """condense adds CondensationRequest and runs the condenser when one is configured."""  # noqa: E501
    # Mock the condenser to avoid actual LLM calls
    from openhands.sdk.event.condenser import Condensation

    # Return a Condensation event to simulate successful condensation
    mock_condense.return_value = Condensation(
        summary="Test summary", llm_response_id="test-response-id"
    )

    conv = Conversation(
        agent=agent_with_condenser,
        persistence_dir=str(tmp_path),
        workspace=str(tmp_path),
    )

    # Add some events to create history
    conv.state.events.append(
        MessageEvent(
            source="user",
            llm_message=Message(
                role="user",
                content=[TextContent(text="Hello, how are you?")],
            ),
        )
    )

    # Call condense
    conv.condense()

    # Check that a CondensationRequest was added to the events
    from openhands.sdk.event.condenser import CondensationRequest

    condensation_requests = [
        e for e in conv.state.events if isinstance(e, CondensationRequest)
    ]
    assert len(condensation_requests) == 1

    # The condenser should have been called
    mock_condense.assert_called_once()


def test_local_conversation_condense_copies_llm_config(tmp_path):
    """condense raises ValueError when no condenser is configured, even with custom LLM config."""  # noqa: E501
    # Create agent with custom LLM configuration
    llm = LLM(
        model="gpt-4o-mini",
        api_key=SecretStr("test-key"),
        usage_id="test-llm",
        native_tool_calling=False,  # Non-default value
        caching_prompt=False,  # Non-default value
    )
    agent = Agent(llm=llm, tools=[])

    conv = Conversation(
        agent=agent,
        persistence_dir=str(tmp_path),
        workspace=str(tmp_path),
    )

    # Add some events to create history
    conv.state.events.append(
        MessageEvent(
            source="user",
            llm_message=Message(
                role="user",
                content=[TextContent(text="Test message")],
            ),
        )
    )

    # Call condense should raise ValueError
    with pytest.raises(
        ValueError, match="Cannot condense conversation: No condenser configured"
    ):
        conv.condense()


def test_local_conversation_condense_with_existing_events_and_tool_calls(
    tmp_path, agent
):
    """condense raises ValueError when no condenser is configured, even with complex history."""  # noqa: E501
    conv = Conversation(
        agent=agent,
        persistence_dir=str(tmp_path),
        workspace=str(tmp_path),
    )

    # 1. Prior user message
    conv.state.events.append(
        MessageEvent(
            source="user",
            llm_message=Message(
                role="user",
                content=[TextContent(text="List the files in current directory")],
            ),
        )
    )

    # 2. Action event with tool call
    tool_call = MessageToolCall(
        id="call_123",
        name="terminal",
        arguments=json.dumps({"command": "ls -la"}),
        origin="completion",
    )
    conv.state.events.append(
        ActionEvent(
            source="agent",
            thought=[TextContent(text="I'll list the files using the terminal")],
            action=CondenseTestMockAction(command="ls -la"),
            tool_name="terminal",
            tool_call_id="call_123",
            tool_call=tool_call,
            llm_response_id="response_1",
        )
    )

    # 3. Observation event (tool result)
    observation_result = (
        "total 8\n"
        "drwxr-xr-x 2 user user 4096 Nov 25 10:00 .\n"
        "drwxr-xr-x 3 user user 4096 Nov 25 09:59 ..\n"
        "-rw-r--r-- 1 user user   12 Nov 25 10:00 test.txt"
    )
    conv.state.events.append(
        ObservationEvent(
            source="environment",
            observation=CondenseTestMockObservation(result=observation_result),
            action_id="action_123",
            tool_name="terminal",
            tool_call_id="call_123",
        )
    )

    # Call condense should raise ValueError
    with pytest.raises(
        ValueError, match="Cannot condense conversation: No condenser configured"
    ):
        conv.condense()


def test_local_conversation_condense_force_condenser_bypasses_window(tmp_path, agent):
    """condense raises ValueError when no condenser is configured, even with minimal history."""  # noqa: E501
    conv = Conversation(
        agent=agent,
        persistence_dir=str(tmp_path),
        workspace=str(tmp_path),
    )

    # Add minimal events (normally wouldn't trigger condensation)
    conv.state.events.append(
        MessageEvent(
            source="user",
            llm_message=Message(
                role="user",
                content=[TextContent(text="Short message")],
            ),
        )
    )

    # Call condense should raise ValueError
    with pytest.raises(
        ValueError, match="Cannot condense conversation: No condenser configured"
    ):
        conv.condense()


def test_local_conversation_condense_does_not_run_pending_actions(tmp_path):
    """condense leaves an action that awaits confirmation unexecuted."""
    register_tool(CondenseTestTool.name, CondenseTestTool)
    tool_call = MessageToolCall(
        id="call_1",
        name=CondenseTestTool.name,
        arguments=json.dumps({"command": "rm -rf build"}),
        origin="completion",
    )
    llm = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[TextContent(text="Cleaning up.")],
                tool_calls=[tool_call],
            ),
            Message(role="assistant", content=[TextContent(text="Done.")]),
        ]
    )
    condenser = LLMSummarizingCondenser(
        llm=TestLLM.from_messages(
            [Message(role="assistant", content=[TextContent(text="Summary.")])],
            usage_id="test-condenser-llm",
        ),
        max_size=100,
        keep_first=1,
    )
    conv = Conversation(
        agent=Agent(
            llm=llm, condenser=condenser, tools=[Tool(name=CondenseTestTool.name)]
        ),
        persistence_dir=str(tmp_path),
        workspace=str(tmp_path),
    )
    conv.set_confirmation_policy(AlwaysConfirm())
    conv.send_message("Clean up the build folder.")
    conv.run()
    assert (
        conv.state.execution_status
        == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
    )

    conv.condense()

    assert not any(isinstance(e, ObservationEvent) for e in conv.state.events)
    assert (
        conv.state.execution_status
        == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
    )
    assert [a.tool_call_id for a in conv.state.waiting_actions()] == ["call_1"]
    pending_id = conv.state.waiting_actions()[0].id
    assert pending_id in {e.id for e in conv.state.view.events}

    conv.run()

    observations = [e for e in conv.state.events if isinstance(e, ObservationEvent)]
    assert [o.tool_call_id for o in observations] == ["call_1"]
    _assert_tool_results_follow_calls(conv)


def test_local_conversation_condense_keeps_tool_loop_with_pending_action(tmp_path):
    """condense keeps a thinking tool loop whole when its last call awaits
    confirmation."""
    register_tool(CondenseTestTool.name, CondenseTestTool)

    def call(call_id: str) -> MessageToolCall:
        return MessageToolCall(
            id=call_id,
            name=CondenseTestTool.name,
            arguments=json.dumps({"command": "ls"}),
            origin="completion",
        )

    llm = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[TextContent(text="Looking.")],
                thinking_blocks=[ThinkingBlock(thinking="Plan.", signature="sig")],
                tool_calls=[call("call_0")],
            ),
            Message(
                role="assistant",
                content=[TextContent(text="Again.")],
                tool_calls=[call("call_1")],
            ),
            Message(role="assistant", content=[TextContent(text="Done.")]),
        ]
    )
    condenser = LLMSummarizingCondenser(
        llm=TestLLM.from_messages(
            [Message(role="assistant", content=[TextContent(text="Summary.")])],
            usage_id="test-condenser-llm",
        ),
        max_size=100,
        keep_first=1,
    )
    conv = Conversation(
        agent=Agent(
            llm=llm, condenser=condenser, tools=[Tool(name=CondenseTestTool.name)]
        ),
        persistence_dir=str(tmp_path),
        workspace=str(tmp_path),
    )
    conv.set_confirmation_policy(AlwaysConfirm())
    conv.send_message("List the files twice.")
    conv.run()
    conv.run()
    assert [a.tool_call_id for a in conv.state.waiting_actions()] == ["call_1"]
    loop_ids = {
        e.id
        for e in conv.state.events
        if isinstance(e, (ActionEvent, ObservationEvent))
    }

    conv.condense()

    assert loop_ids <= {e.id for e in conv.state.view.events}

    conv.run()

    _assert_tool_results_follow_calls(conv)


def _assert_tool_results_follow_calls(conv) -> None:
    """Each tool result answers a call of the assistant message right before it,
    in the live view and in the view rebuilt from the event log."""
    for view in (conv.state.view, View.from_events(conv.state.events)):
        messages = LLMConvertibleEvent.events_to_messages(view.events)
        open_calls: set[str] = set()
        for message in messages:
            if message.role == "tool":
                assert message.tool_call_id in open_calls
            else:
                open_calls = {tc.id for tc in message.tool_calls or []}
        tool_call_ids = {m.tool_call_id for m in messages if m.role == "tool"}
        result_ids = {
            e.tool_call_id for e in conv.state.events if isinstance(e, ObservationEvent)
        }
        assert tool_call_ids == result_ids


# ---------------------------------------------------------------------------
# Token-pressure condensation during run()
# ---------------------------------------------------------------------------


def test_local_conversation_run_recovers_when_only_a_summary_can_be_forgotten(
    tmp_path,
):
    """run() hard-resets and calls the agent again when the protected prefix plus
    a summary is over the token limit, instead of replacing the summary on every
    step until the iteration budget runs out (#7345)."""
    task = "Please tidy the release notes. " * 120
    summary = "The agent planned the work. " * 90

    # Measure the protected prefix: the system prompt plus the first user message.
    probe_llm = TestLLM.from_messages([])
    probe = Conversation(
        agent=Agent(llm=probe_llm, tools=[]),
        persistence_dir=str(tmp_path / "probe"),
        workspace=str(tmp_path),
    )
    probe.send_message(task)
    prefix_tokens = get_total_token_count(probe.state.view.events, probe_llm)

    llm = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[TextContent(text="Planning.")],
                tool_calls=[
                    MessageToolCall(
                        id="call_1",
                        name="think",
                        arguments=json.dumps({"thought": "Read the notes. " * 200}),
                        origin="completion",
                    )
                ],
            ),
            Message(role="assistant", content=[TextContent(text="Done.")]),
        ]
    )
    # One summary per iteration, so an unfixed loop fails on the assertions below.
    summarizer = TestLLM.from_messages(
        [Message(role="assistant", content=[TextContent(text=summary)])] * 12,
        usage_id="test-condenser-llm",
    )
    # The prefix fits under the limit; the prefix plus a summary does not.
    condenser = LLMSummarizingCondenser(
        llm=summarizer, max_size=100, max_tokens=prefix_tokens + 300, keep_first=2
    )
    conv = Conversation(
        agent=Agent(llm=llm, condenser=condenser, tools=[]),
        persistence_dir=str(tmp_path / "run"),
        workspace=str(tmp_path),
        max_iteration_per_run=12,
    )
    conv.send_message(task)
    conv.run()

    assert conv.state.execution_status == ConversationExecutionStatus.FINISHED
    assert llm.call_count == 2
    assert summarizer.call_count == 2


# ---------------------------------------------------------------------------
# Tests for RemoteConversation.condense()
# ---------------------------------------------------------------------------


@patch("openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient")
def test_remote_conversation_condense(mock_ws_client, agent):
    """RemoteConversation.condense() calls the server condense endpoint."""
    mock_ws_client.return_value.wait_until_ready.return_value = True

    workspace = RemoteWorkspace(host="http://test-server", working_dir="/tmp")
    mock_client = create_mock_http_client("12345678-1234-5678-9abc-123456789abc")

    # Response for /condense
    mock_condense_response = Mock()
    mock_condense_response.raise_for_status.return_value = None
    mock_condense_response.json.return_value = {"success": True}

    def mock_request(method, url, **kwargs):
        if method == "POST" and "condense" in url:
            return mock_condense_response

        response = Mock()
        response.raise_for_status.return_value = None
        # For conversation creation, return an ID; otherwise, return empty list
        response.json.return_value = (
            {"id": "12345678-1234-5678-9abc-123456789abc"}
            if method == "POST"
            else {"items": []}
        )
        return response

    mock_client.request = Mock(side_effect=mock_request)

    with patch("httpx.Client", return_value=mock_client):
        conv = RemoteConversation(
            base_url="http://test-server",
            api_key="test-key",
            agent=agent,
            workspace=workspace,
        )

        # Call condense - should not raise any exceptions
        conv.condense()

        # Ensure we made exactly one condense call
        condense_calls = [
            c
            for c in mock_client.request.call_args_list
            if len(c[0]) >= 2 and "condense" in c[0][1]
        ]
        assert len(condense_calls) == 1

        (method, url), kwargs = condense_calls[0]
        assert method == "POST"
        assert "condense" in url
        # condense endpoint doesn't require a JSON payload
        assert "json" not in kwargs or kwargs["json"] is None


@patch("openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient")
def test_remote_conversation_condense_with_agent_with_condenser(
    mock_ws_client, agent_with_condenser
):
    """RemoteConversation.condense() works with agents that have condensers."""
    mock_ws_client.return_value.wait_until_ready.return_value = True

    workspace = RemoteWorkspace(host="http://test-server", working_dir="/tmp")
    mock_client = create_mock_http_client("12345678-1234-5678-9abc-123456789abc")

    # Response for /condense
    mock_condense_response = Mock()
    mock_condense_response.raise_for_status.return_value = None
    mock_condense_response.json.return_value = {"success": True}

    def mock_request(method, url, **kwargs):
        if method == "POST" and "condense" in url:
            return mock_condense_response

        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = (
            {"id": "12345678-1234-5678-9abc-123456789abc"}
            if method == "POST"
            else {"items": []}
        )
        return response

    mock_client.request = Mock(side_effect=mock_request)

    with patch("httpx.Client", return_value=mock_client):
        conv = RemoteConversation(
            base_url="http://test-server",
            api_key="test-key",
            agent=agent_with_condenser,
            workspace=workspace,
        )

        # Call condense - should work with condenser-enabled agent
        conv.condense()

        # Ensure we made exactly one condense call
        condense_calls = [
            c
            for c in mock_client.request.call_args_list
            if len(c[0]) >= 2 and "condense" in c[0][1]
        ]
        assert len(condense_calls) == 1


# ---------------------------------------------------------------------------
# Exception handling tests
# ---------------------------------------------------------------------------


def test_local_conversation_condense_raises_context_window_error(tmp_path, agent):
    """condense raises ValueError when no condenser is configured."""
    conv = Conversation(
        agent=agent,
        persistence_dir=str(tmp_path),
        workspace=str(tmp_path),
    )

    # Add some events to create history
    conv.state.events.append(
        MessageEvent(
            source="user",
            llm_message=Message(
                role="user",
                content=[TextContent(text="Test message")],
            ),
        )
    )

    # Call condense should raise ValueError
    with pytest.raises(
        ValueError, match="Cannot condense conversation: No condenser configured"
    ):
        conv.condense()


def test_local_conversation_condense_handles_empty_response(tmp_path, agent):
    """condense raises ValueError when no condenser is configured."""
    conv = Conversation(
        agent=agent,
        persistence_dir=str(tmp_path),
        workspace=str(tmp_path),
    )

    # Add some events to create history
    conv.state.events.append(
        MessageEvent(
            source="user",
            llm_message=Message(
                role="user",
                content=[TextContent(text="Test message")],
            ),
        )
    )

    # Call condense should raise ValueError
    with pytest.raises(
        ValueError, match="Cannot condense conversation: No condenser configured"
    ):
        conv.condense()


@patch("openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient")
def test_remote_conversation_condense_raises_http_status_error(mock_ws_client, agent):
    """RemoteConversation condense properly propagates HTTPStatusError from server."""
    mock_ws_client.return_value.wait_until_ready.return_value = True

    import httpx

    workspace = RemoteWorkspace(host="http://test-server", working_dir="/tmp")
    mock_client = create_mock_http_client("12345678-1234-5678-9abc-123456789abc")

    # Mock HTTP error response for condense endpoint
    mock_error_response = Mock()
    mock_error_response.status_code = 500
    mock_error_response.reason_phrase = "Internal Server Error"
    mock_error_response.json.return_value = {"error": "Condensation failed"}
    mock_error_response.text = "Internal Server Error"

    def mock_request(method, url, **kwargs):
        if method == "POST" and "condense" in url:
            # Raise HTTPStatusError for condense requests
            raise httpx.HTTPStatusError(
                "500 Internal Server Error",
                request=Mock(),
                response=mock_error_response,
            )

        # Normal responses for other requests
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = (
            {"id": "12345678-1234-5678-9abc-123456789abc"}
            if method == "POST"
            else {"items": []}
        )
        return response

    mock_client.request = Mock(side_effect=mock_request)

    with patch("httpx.Client", return_value=mock_client):
        conv = RemoteConversation(
            base_url="http://test-server",
            api_key="test-key",
            agent=agent,
            workspace=workspace,
        )

        # condense should propagate the HTTPStatusError
        with pytest.raises(httpx.HTTPStatusError) as exc_info:
            conv.condense()

        assert "500 Internal Server Error" in str(exc_info.value)


@patch("openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient")
def test_remote_conversation_condense_raises_request_error(mock_ws_client, agent):
    """RemoteConversation condense properly propagates RequestError from network."""
    mock_ws_client.return_value.wait_until_ready.return_value = True

    import httpx

    workspace = RemoteWorkspace(host="http://test-server", working_dir="/tmp")
    mock_client = create_mock_http_client("12345678-1234-5678-9abc-123456789abc")

    def mock_request(method, url, **kwargs):
        if method == "POST" and "condense" in url:
            # Raise RequestError for condense requests
            raise httpx.RequestError("Network connection failed")

        # Normal responses for other requests
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = (
            {"id": "12345678-1234-5678-9abc-123456789abc"}
            if method == "POST"
            else {"items": []}
        )
        return response

    mock_client.request = Mock(side_effect=mock_request)

    with patch("httpx.Client", return_value=mock_client):
        conv = RemoteConversation(
            base_url="http://test-server",
            api_key="test-key",
            agent=agent,
            workspace=workspace,
        )

        # condense should propagate the RequestError
        with pytest.raises(httpx.RequestError) as exc_info:
            conv.condense()

        assert "Network connection failed" in str(exc_info.value)


# ---------------------------------------------------------------------------
# LLM Registry tests
# ---------------------------------------------------------------------------


def test_local_conversation_condense_llm_registry_isolation(tmp_path, agent):
    """condense raises ValueError when no condenser is configured."""
    conv = Conversation(
        agent=agent,
        persistence_dir=str(tmp_path),
        workspace=str(tmp_path),
    )

    # Add some events to create history
    conv.state.events.append(
        MessageEvent(
            source="user",
            llm_message=Message(
                role="user",
                content=[TextContent(text="Test message")],
            ),
        )
    )

    # Check initial LLM registry state
    initial_llms = conv.llm_registry.list_usage_ids()
    assert "condense-llm" not in initial_llms

    # Call condense should raise ValueError
    with pytest.raises(
        ValueError, match="Cannot condense conversation: No condenser configured"
    ):
        conv.condense()

    # LLM registry should remain unchanged
    final_llms = conv.llm_registry.list_usage_ids()
    assert "condense-llm" not in final_llms


@pytest.mark.parametrize(
    "mode", ["live", "resumed", "legacy", "automatic", "encrypted"]
)
async def test_profile_router_condensation_uses_selected_model(
    tmp_path, monkeypatch, mode
):
    from openhands.sdk.conversation.impl.local_conversation import LocalConversation
    from openhands.sdk.event.condenser import Condensation
    from openhands.sdk.launch import LaunchRuntime, finalize, resolve
    from openhands.sdk.profiles.agent_profile import OpenHandsAgentProfile
    from openhands.sdk.settings.model import LLMSummarizingCondenserSettings
    from openhands.sdk.utils.cipher import Cipher
    from tests.sdk.launch.fakes import stores

    cipher = Cipher("test-conversation-key") if mode == "encrypted" else None
    api_key = SecretStr("test-provider-key") if cipher else None
    llms = {
        "first": LLM(model="openai/gpt-4o-mini", usage_id="first"),
        "second": LLM(model="openai/gpt-4o", usage_id="second", api_key=api_key),
    }
    profile = OpenHandsAgentProfile(
        name="two-models",
        llm_profile_ref="first",
        available_llm_profile_refs=["second"] if mode == "live" else "all",
        condenser=LLMSummarizingCondenserSettings(
            enabled=True, max_size=20, keep_first=1
        ),
        tools=[],
    )
    launch = resolve(profile, stores(llms=llms))
    agent = finalize(launch, LaunchRuntime(browser_available=False)).agent
    calls = []

    def fake_generate(self, **kwargs):
        # Exercise real provider resolution before returning an offline response.
        get_llm_provider(model=self.model)
        if mode == "encrypted" and self.usage_id == "condenser":
            assert self.api_key == api_key
        calls.append((self.model, self.usage_id))
        return create_mock_llm_response("Summary from the selected provider")

    async def fake_agenerate(self, **kwargs):
        return fake_generate(self, **kwargs)

    monkeypatch.setattr(LLM, "generate", fake_generate)
    monkeypatch.setattr(LLM, "agenerate", fake_agenerate)
    persistence = tmp_path / "history"
    with closing(
        LocalConversation(
            agent=agent,
            workspace=tmp_path,
            persistence_dir=str(persistence),
            visualizer=None,
            delete_on_close=False,
            cipher=cipher,
        )
    ) as conv:
        conv.switch_routed_llm("second")
        conv_id = conv.id
        for i in range(12):
            conv.send_message(f"History message {i}")
        if mode == "live":
            conv.condense()
            assert any(isinstance(event, Condensation) for event in conv.state.events)
    if mode == "legacy":
        state_path = persistence / conv_id.hex / "base_state.json"
        state = json.loads(state_path.read_text())
        state["agent"]["condenser"]["llm"] = {
            "model": "router",
            "usage_id": "condenser",
        }
        state_path.write_text(json.dumps(state))
    if mode != "live":
        with closing(
            LocalConversation(
                agent=None,
                conversation_id=conv_id,
                workspace=tmp_path,
                persistence_dir=str(persistence),
                visualizer=None,
                delete_on_close=False,
                cipher=cipher,
            )
        ) as conv:
            if mode == "automatic":
                for i in range(12, 28):
                    conv.send_message(f"More history {i}")
                await conv.arun()
                assert (
                    conv.state.execution_status == ConversationExecutionStatus.FINISHED
                )
                assert ("openai/gpt-4o", "second") in calls
                assert calls[0] == ("openai/gpt-4o", "condenser")
            else:
                conv.condense()
            assert any(isinstance(event, Condensation) for event in conv.state.events)
    assert [call for call in calls if call[1] == "condenser"] == [
        ("openai/gpt-4o", "condenser")
    ]
