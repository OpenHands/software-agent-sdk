"""Tests for the GET /conversations/{id}/agent_final_response endpoint."""

import tempfile
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from openhands.agent_server.api import add_domain_error_handler
from openhands.agent_server.auth import CredentialKind, Principal
from openhands.agent_server.conversation_router import conversation_router
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.dependencies import (
    check_api_credential,
    get_conversation_service,
)
from openhands.agent_server.event_service import EventService
from openhands.agent_server.exceptions import ServiceInactive
from openhands.sdk import LLM, Agent, Conversation, LocalConversation, Message
from openhands.sdk.event import ActionEvent, MessageEvent
from openhands.sdk.llm import MessageToolCall, TextContent
from openhands.sdk.tool.builtins.finish import FinishAction


@pytest.fixture
def client():
    app = FastAPI()
    add_domain_error_handler(app)
    app.include_router(conversation_router, prefix="/api")
    app.dependency_overrides[check_api_credential] = lambda: Principal(
        kind=CredentialKind.ANONYMOUS
    )
    return TestClient(app)


@pytest.fixture
def sample_conversation_id():
    return uuid4()


@pytest.fixture
def mock_conversation_service():
    return AsyncMock(spec=ConversationService)


@pytest.fixture
def mock_event_service():
    return AsyncMock(spec=EventService)


def test_get_response_with_finish_action(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """Endpoint returns FinishAction message text."""
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.get_agent_final_response.return_value = (
        "Task completed successfully!"
    )

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.get(
            f"/api/conversations/{sample_conversation_id}/agent_final_response"
        )

        assert response.status_code == 200
        data = response.json()
        assert data["response"] == "Task completed successfully!"
        mock_conversation_service.get_event_service.assert_called_once_with(
            sample_conversation_id, wake=True
        )
        mock_event_service.get_agent_final_response.assert_called_once()
    finally:
        client.app.dependency_overrides.clear()


def test_get_response_empty_when_no_agent_events(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """Endpoint returns empty string when no agent response exists."""
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.get_agent_final_response.return_value = ""

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.get(
            f"/api/conversations/{sample_conversation_id}/agent_final_response"
        )

        assert response.status_code == 200
        data = response.json()
        assert data["response"] == ""
    finally:
        client.app.dependency_overrides.clear()


def test_get_response_conversation_not_found(
    client, mock_conversation_service, sample_conversation_id
):
    """Endpoint returns 404 when conversation does not exist."""
    mock_conversation_service.get_event_service.return_value = None

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.get(
            f"/api/conversations/{sample_conversation_id}/agent_final_response"
        )
        assert response.status_code == 404
    finally:
        client.app.dependency_overrides.clear()


def test_event_service_get_agent_final_response_with_finish():
    """EventService delegates to get_agent_final_response from SDK."""
    event_service = EventService(stored=MagicMock(), conversations_dir=Path("test_dir"))

    finish_action = FinishAction(message="Done!")
    tool_call = MessageToolCall(
        id="tc1", name="finish", arguments="{}", origin="completion"
    )
    action_event = ActionEvent(
        source="agent",
        thought=[TextContent(text="Finishing")],
        action=finish_action,
        tool_name="finish",
        tool_call_id="tc1",
        tool_call=tool_call,
        llm_response_id="resp1",
    )

    conversation = MagicMock()
    state = MagicMock()
    state.active_branch.return_value = [action_event]
    conversation._state = state
    event_service._conversation = conversation

    result = event_service._get_agent_final_response_sync()
    assert result == "Done!"


def test_event_service_get_agent_final_response_with_message():
    """EventService returns MessageEvent text when no FinishAction."""
    event_service = EventService(stored=MagicMock(), conversations_dir=Path("test_dir"))

    message_event = MessageEvent(
        source="agent",
        llm_message=Message(
            role="assistant",
            content=[TextContent(text="Here is my answer")],
        ),
    )

    conversation = MagicMock()
    state = MagicMock()
    state.active_branch.return_value = [message_event]
    conversation._state = state
    event_service._conversation = conversation

    result = event_service._get_agent_final_response_sync()
    assert result == "Here is my answer"


def test_event_service_get_agent_final_response_empty():
    """EventService returns empty string with no agent events."""
    event_service = EventService(stored=MagicMock(), conversations_dir=Path("test_dir"))

    conversation = MagicMock()
    state = MagicMock()
    state.active_branch.return_value = []
    conversation._state = state
    event_service._conversation = conversation

    result = event_service._get_agent_final_response_sync()
    assert result == ""


def test_event_service_get_agent_final_response_inactive():
    """EventService raises ServiceInactive when the service is inactive."""
    event_service = EventService(stored=MagicMock(), conversations_dir=Path("test_dir"))

    with pytest.raises(ServiceInactive):
        event_service._get_agent_final_response_sync()


def test_event_service_get_agent_final_response_ignores_abandoned_branch():
    """After navigating back before the answer, the abandoned answer is ignored."""
    with tempfile.TemporaryDirectory() as tmpdir:
        conversation = Conversation(
            agent=Agent(
                llm=LLM(model="gpt-4o-mini", api_key=SecretStr("k"), usage_id="t"),
                tools=[],
            ),
            persistence_dir=tmpdir,
            workspace=tmpdir,
            visualizer=None,
        )
        assert isinstance(conversation, LocalConversation)
        user = MessageEvent(
            source="user",
            llm_message=Message(role="user", content=[TextContent(text="hi")]),
        )
        answer = MessageEvent(
            source="agent",
            llm_message=Message(role="assistant", content=[TextContent(text="OK")]),
        )
        with conversation._state:
            conversation._on_event(user)
            conversation._on_event(answer)

        event_service = EventService(stored=MagicMock(), conversations_dir=Path(tmpdir))
        event_service._conversation = conversation
        assert event_service._get_agent_final_response_sync() == "OK"

        conversation.navigate_to(user.id)
        assert event_service._get_agent_final_response_sync() == ""

        conversation.navigate_to(answer.id)
        assert event_service._get_agent_final_response_sync() == "OK"
