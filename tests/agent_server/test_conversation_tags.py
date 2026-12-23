"""Tests for conversation tags in the API layer."""

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from openhands.agent_server.api import add_domain_error_handler
from openhands.agent_server.attention_service import AttentionService
from openhands.agent_server.conversation_router import conversation_router
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.dependencies import get_conversation_service
from openhands.agent_server.event_service import EventService
from openhands.agent_server.models import (
    ConversationInfo,
    StoredConversation,
    UpdateConversationRequest,
)
from openhands.agent_server.persistence.models import ProjectItem
from openhands.agent_server.project_service import ProjectService
from openhands.agent_server.utils import utc_now
from openhands.sdk import LLM, Agent, Tool
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.security.confirmation_policy import NeverConfirm
from openhands.sdk.workspace import LocalWorkspace
from tests.agent_server.conftest import install_test_context


@pytest.fixture
def client():
    app = FastAPI()
    add_domain_error_handler(app)
    install_test_context(app)
    app.include_router(conversation_router, prefix="/api")
    return TestClient(app)


@pytest.fixture
def mock_conversation_service():
    service = AsyncMock(spec=ConversationService)
    service.projects = AsyncMock(spec=ProjectService)
    service.projects.member_of.return_value = None
    service.attention = AsyncMock(spec=AttentionService)
    service.attention.inbox_enabled.return_value = False
    return service


@pytest.fixture
def mock_event_service():
    return AsyncMock(spec=EventService)


@pytest.fixture
def sample_conversation_info():
    now = utc_now()
    return ConversationInfo(
        id=uuid4(),
        agent=Agent(
            llm=LLM(
                model="gpt-4o",
                api_key=SecretStr("test-key"),
                usage_id="test-llm",
            ),
            tools=[Tool(name="TerminalTool")],
        ),
        workspace=LocalWorkspace(working_dir="/tmp/test"),
        execution_status=ConversationExecutionStatus.IDLE,
        title="Test Conversation",
        tags={"env": "test", "team": "backend"},
        created_at=now,
        updated_at=now,
    )


def test_start_conversation_with_tags(
    client, mock_conversation_service, sample_conversation_info
):
    """Tags are forwarded to the service when starting a conversation."""
    mock_conversation_service.start_conversation.return_value = (
        sample_conversation_info,
        True,
    )
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        request_data = {
            "agent": {
                "llm": {
                    "model": "gpt-4o",
                    "api_key": "test-key",
                    "usage_id": "test-llm",
                },
                "tools": [{"name": "TerminalTool"}],
            },
            "workspace": {"working_dir": "/tmp/test"},
            "tags": {"env": "prod", "team": "infra"},
        }
        response = client.post("/api/conversations", json=request_data)

        assert response.status_code == 201
        call_args = mock_conversation_service.start_conversation.call_args
        request_arg = call_args[0][0]
        assert request_arg.tags == {"env": "prod", "team": "infra"}
    finally:
        client.app.dependency_overrides.clear()


def test_start_conversation_without_tags(
    client, mock_conversation_service, sample_conversation_info
):
    """Starting without tags defaults to empty dict."""
    mock_conversation_service.start_conversation.return_value = (
        sample_conversation_info,
        True,
    )
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        request_data = {
            "agent": {
                "llm": {
                    "model": "gpt-4o",
                    "api_key": "test-key",
                    "usage_id": "test-llm",
                },
                "tools": [{"name": "TerminalTool"}],
            },
            "workspace": {"working_dir": "/tmp/test"},
        }
        response = client.post("/api/conversations", json=request_data)

        assert response.status_code == 201
        call_args = mock_conversation_service.start_conversation.call_args
        request_arg = call_args[0][0]
        assert request_arg.tags == {}
    finally:
        client.app.dependency_overrides.clear()


def test_start_conversation_invalid_tag_key(client, mock_conversation_service):
    """Invalid tag keys are rejected with 422."""
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        request_data = {
            "agent": {
                "llm": {
                    "model": "gpt-4o",
                    "api_key": "test-key",
                    "usage_id": "test-llm",
                },
                "tools": [{"name": "TerminalTool"}],
            },
            "workspace": {"working_dir": "/tmp/test"},
            "tags": {"INVALID-KEY": "value"},
        }
        response = client.post("/api/conversations", json=request_data)
        assert response.status_code == 422
    finally:
        client.app.dependency_overrides.clear()


def test_update_conversation_tags(client, mock_conversation_service):
    """PATCH endpoint updates tags."""
    mock_conversation_service.projects.update_conversation_from_client.return_value = (
        True
    )
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    conversation_id = uuid4()
    try:
        response = client.patch(
            f"/api/conversations/{conversation_id}",
            json={"tags": {"env": "staging"}},
        )

        assert response.status_code == 200
        assert response.json() == {"success": True}
        call_args = (
            mock_conversation_service.projects.update_conversation_from_client.call_args
        )
        request_arg = call_args[0][1]
        assert isinstance(request_arg, UpdateConversationRequest)
        assert request_arg.tags == {"env": "staging"}
        assert request_arg.title is None
    finally:
        client.app.dependency_overrides.clear()


def test_update_conversation_title_and_tags(client, mock_conversation_service):
    """PATCH endpoint can update both title and tags."""
    mock_conversation_service.projects.update_conversation_from_client.return_value = (
        True
    )
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    conversation_id = uuid4()
    try:
        response = client.patch(
            f"/api/conversations/{conversation_id}",
            json={"title": "New Title", "tags": {"env": "prod"}},
        )

        assert response.status_code == 200
        call_args = (
            mock_conversation_service.projects.update_conversation_from_client.call_args
        )
        request_arg = call_args[0][1]
        assert request_arg.title == "New Title"
        assert request_arg.tags == {"env": "prod"}
    finally:
        client.app.dependency_overrides.clear()


def test_get_conversation_includes_tags(
    client, mock_conversation_service, sample_conversation_info
):
    """GET endpoint returns tags in response."""
    mock_conversation_service.get_conversation.return_value = sample_conversation_info
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.get(f"/api/conversations/{sample_conversation_info.id}")

        assert response.status_code == 200
        data = response.json()
        assert data["tags"] == {"env": "test", "team": "backend"}
    finally:
        client.app.dependency_overrides.clear()


@pytest.mark.asyncio
async def test_event_service_start_forwards_tags_to_local_conversation(tmp_path):
    """EventService.start() must pass stored tags to LocalConversation.

    Regression test for https://github.com/OpenHands/software-agent-sdk/issues/2821:
    tags sent via POST /api/conversations were persisted in StoredConversation but
    not forwarded to the LocalConversation constructor, so state.tags was always {}.
    """
    tags = {"source": "pipeline", "symbol": "gold"}
    stored = StoredConversation(
        id=uuid4(),
        workspace=LocalWorkspace(working_dir=str(tmp_path)),
        confirmation_policy=NeverConfirm(),
        tags=tags,
        created_at=datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC),
        updated_at=datetime(2025, 1, 1, 12, 30, 0, tzinfo=UTC),
    )

    event_service = EventService(
        stored=stored,
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        conversations_dir=tmp_path / "conversations",
    )

    with patch(
        "openhands.agent_server.event_service.LocalConversation"
    ) as MockConversation:
        mock_conv = MagicMock()
        mock_state = MagicMock()
        mock_state.execution_status = ConversationExecutionStatus.IDLE
        mock_state.events = []
        mock_agent = MagicMock()
        mock_agent.get_all_llms.return_value = []
        mock_conv._state = mock_state
        mock_conv.state = mock_state
        mock_conv.agent = mock_agent
        mock_conv._on_event = MagicMock()
        MockConversation.return_value = mock_conv

        await event_service.start()

        # Verify LocalConversation was called with the correct tags
        MockConversation.assert_called_once()
        call_kwargs = MockConversation.call_args.kwargs
        assert call_kwargs["tags"] == tags


@pytest.mark.asyncio
async def test_event_service_start_forwards_observability_span_name(tmp_path):
    """EventService.start() must pass stored child span names to LocalConversation."""
    stored = StoredConversation(
        id=uuid4(),
        workspace=LocalWorkspace(working_dir=str(tmp_path)),
        confirmation_policy=NeverConfirm(),
        observability_span_name="pr_review_evaluation",
        created_at=datetime(2025, 1, 1, 12, 0, 0, tzinfo=UTC),
        updated_at=datetime(2025, 1, 1, 12, 30, 0, tzinfo=UTC),
    )

    event_service = EventService(
        stored=stored,
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        conversations_dir=tmp_path / "conversations",
    )

    with patch(
        "openhands.agent_server.event_service.LocalConversation"
    ) as MockConversation:
        mock_conv = MagicMock()
        mock_state = MagicMock()
        mock_state.execution_status = ConversationExecutionStatus.IDLE
        mock_state.events = []
        mock_agent = MagicMock()
        mock_agent.get_all_llms.return_value = []
        mock_conv._state = mock_state
        mock_conv.state = mock_state
        mock_conv.agent = mock_agent
        mock_conv._on_event = MagicMock()
        MockConversation.return_value = mock_conv

        await event_service.start()

        MockConversation.assert_called_once()
        call_kwargs = MockConversation.call_args.kwargs
        assert call_kwargs["observability_span_name"] == "pr_review_evaluation"


_PROJECT_KEYS = {
    "project": "0123456789abcdef0123456789abcdef",
    "turn": "asking",
    "ask": "Which one?",
    "resolved": "user",
    "resolvenote": "0.9 nothing",
}


def _start_with_tags(client, tags: dict[str, str]):
    return client.post(
        "/api/conversations",
        json={
            "agent": {
                "llm": {"model": "gpt-4o", "usage_id": "test-llm"},
                "tools": [],
            },
            "workspace": {"working_dir": "/tmp/test"},
            "tags": tags,
        },
    )


def test_a_client_cannot_start_or_fork_a_project_member(
    client, mock_conversation_service
):
    """A project's conversations are started by its coordinator, never a client."""
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )
    mock_conversation_service.projects.member_of.return_value = ProjectItem(name="P")

    try:
        started = _start_with_tags(client, _PROJECT_KEYS)
        forked = client.post(
            f"/api/conversations/{uuid4()}/fork", json={"tags": _PROJECT_KEYS}
        )

        assert started.status_code == 422
        assert "coordinator" in started.json()["detail"]
        assert forked.status_code == 422
        mock_conversation_service.start_conversation.assert_not_awaited()
        mock_conversation_service.fork_conversation.assert_not_awaited()
    finally:
        client.app.dependency_overrides.clear()


def test_project_keys_are_ordinary_tags_outside_a_project(
    client, mock_conversation_service, sample_conversation_info
):
    """With Projects off, or a project tag naming no project, the five keys
    are a client's own tags, as on main."""
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )
    mock_conversation_service.projects.member_of.return_value = None
    mock_conversation_service.start_conversation.return_value = (
        sample_conversation_info,
        True,
    )
    mock_conversation_service.fork_conversation.return_value = sample_conversation_info

    try:
        started = _start_with_tags(client, _PROJECT_KEYS)
        forked = client.post(
            f"/api/conversations/{uuid4()}/fork", json={"tags": _PROJECT_KEYS}
        )

        assert started.status_code == 201, started.text
        assert forked.status_code == 201, forked.text
        request = mock_conversation_service.start_conversation.await_args.args[0]
        assert request.tags == _PROJECT_KEYS
        fork_kwargs = mock_conversation_service.fork_conversation.await_args.kwargs
        assert fork_kwargs["tags"] == _PROJECT_KEYS
    finally:
        client.app.dependency_overrides.clear()
