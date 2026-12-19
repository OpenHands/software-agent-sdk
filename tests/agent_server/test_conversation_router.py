"""Tests for conversation_router.py endpoints."""

import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import NamedTuple
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from openhands.agent_server.api import add_domain_error_handler
from openhands.agent_server.config import Config
from openhands.agent_server.conversation_registry import ConversationRegistry
from openhands.agent_server.conversation_router import conversation_router
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.dependencies import get_conversation_service
from openhands.agent_server.event_service import EventService
from openhands.agent_server.exceptions import (
    CondensationUnavailable,
    ConversationAlreadyRunning,
    GoalAlreadyRunning,
    ServiceInactive,
)
from openhands.agent_server.launch import launch_source
from openhands.agent_server.models import (
    ConversationInfo,
    ConversationPage,
    ConversationRuntimeInfo,
    ConversationRuntimeStatus,
    ConversationSortOrder,
    SendMessageRequest,
    StartConversationRequest,
)
from openhands.agent_server.project_service import ProjectService
from openhands.agent_server.utils import utc_now
from openhands.sdk import LLM, Agent, TextContent, Tool
from openhands.sdk.agent.acp_agent import ACPAgent
from openhands.sdk.agent.base import AgentBase
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.launch import LaunchRuntime, LaunchStores, finalize
from openhands.sdk.llm import llm_profile_store
from openhands.sdk.llm.llm_profile_store import LLMProfileStore
from openhands.sdk.llm.router import MultimodalRouter
from openhands.sdk.marketplace.registry import (
    PluginNotFoundError,
    PluginResolutionError,
)
from openhands.sdk.mcp.exceptions import MCPServerStartError
from openhands.sdk.plugin import PluginFetchError
from openhands.sdk.security.llm_analyzer import LLMSecurityAnalyzer
from openhands.sdk.settings import AGENT_SETTINGS_SCHEMA_VERSION
from openhands.sdk.workspace import LocalWorkspace
from tests.agent_server.conftest import client_context, install_test_context


@pytest.fixture
def client():
    """Create a test client for the FastAPI app without authentication."""
    app = FastAPI()
    add_domain_error_handler(app)
    app.include_router(conversation_router, prefix="/api")
    # switch_llm reads the server context's config to get the optional cipher;
    # install a no-cipher one.
    install_test_context(
        app, Config(static_files_path=None, session_api_keys=[], secret_key=None)
    )
    return TestClient(app)


@pytest.fixture
def sample_conversation_id():
    """Return a sample conversation ID."""
    return uuid4()


@pytest.fixture
def sample_conversation_info():
    """Create a sample ConversationInfo for testing."""
    conversation_id = uuid4()
    now = utc_now()
    return ConversationInfo(
        id=conversation_id,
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
        created_at=now,
        updated_at=now,
    )


@pytest.fixture
def mock_conversation_service():
    """Create a mock ConversationService for testing."""
    service = AsyncMock(spec=ConversationService)
    service.projects = AsyncMock(spec=ProjectService)
    service.projects.member_of.return_value = None
    return service


@pytest.fixture
def mock_event_service():
    """Create a mock EventService for testing."""
    service = AsyncMock(spec=EventService)
    return service


@pytest.fixture
def llm_security_analyzer():
    """Create an LLMSecurityAnalyzer for testing."""
    return LLMSecurityAnalyzer()


@pytest.fixture
def sample_start_conversation_request():
    """Create a sample StartConversationRequest for testing."""
    return StartConversationRequest(
        agent=Agent(
            llm=LLM(
                model="gpt-4o",
                api_key=SecretStr("test-key"),
                usage_id="test-llm",
            ),
            tools=[Tool(name="TerminalTool")],
        ),
        workspace=LocalWorkspace(working_dir="/tmp/test"),
        initial_message=SendMessageRequest(
            role="user", content=[TextContent(text="Hello, world!")]
        ),
    )


@pytest.mark.parametrize(
    ("action", "archived"), (("archive", True), ("unarchive", False))
)
def test_set_conversation_archive_state(
    client, mock_conversation_service, sample_conversation_info, action, archived
):
    mock_conversation_service.set_conversation_archived.return_value = (
        sample_conversation_info.model_copy(
            update={"archived_at": utc_now() if archived else None}
        )
    )
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_info.id}/{action}"
        )
        assert response.status_code == 200
        assert (response.json()["archived_at"] is not None) == archived
        mock_conversation_service.set_conversation_archived.assert_awaited_once_with(
            sample_conversation_info.id, archived=archived
        )
    finally:
        client.app.dependency_overrides.clear()


def test_archive_conversation_not_found(client, mock_conversation_service):
    conversation_id = uuid4()
    mock_conversation_service.set_conversation_archived.return_value = None
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(f"/api/conversations/{conversation_id}/archive")
        assert response.status_code == 404
    finally:
        client.app.dependency_overrides.clear()


def test_search_conversations_default_params(
    client, mock_conversation_service, sample_conversation_info
):
    """Test search_conversations endpoint with default parameters."""

    # Mock the service response
    mock_page = ConversationPage(items=[sample_conversation_info], next_page_id=None)
    mock_conversation_service.search_conversations.return_value = mock_page

    # Override the dependency
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.get("/api/conversations/search")

        assert response.status_code == 200
        data = response.json()
        assert "items" in data
        assert "next_page_id" in data
        assert len(data["items"]) == 1
        assert data["items"][0]["id"] == str(sample_conversation_info.id)

        # Verify service was called with default parameters
        mock_conversation_service.search_conversations.assert_called_once_with(
            None, 100, None, ConversationSortOrder.CREATED_AT_DESC, False
        )
    finally:
        client.app.dependency_overrides.clear()


def test_search_conversations_includes_runtime_info(
    client, mock_conversation_service, sample_conversation_info
):
    mock_conversation_service.search_conversations.return_value = ConversationPage(
        items=[sample_conversation_info]
    )

    class MissingRuntimeRegistry(ConversationRegistry):
        def runtime_info(self, conversation_id: UUID) -> ConversationRuntimeInfo:
            return ConversationRuntimeInfo(
                runtime_status=ConversationRuntimeStatus.MISSING,
                can_resume=False,
            )

    context = client_context(client)
    install_test_context(
        client.app,
        conversation_registry=MissingRuntimeRegistry(context.config, context.stores),
    )
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.get("/api/conversations/search")
    finally:
        client.app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["items"][0]["runtime_info"] == {
        "runtime_status": "missing",
        "can_resume": False,
        "runtime_error": None,
    }


def test_search_conversations_with_all_params(
    client, mock_conversation_service, sample_conversation_info
):
    """Test search_conversations endpoint with all parameters."""

    # Mock the service response
    mock_page = ConversationPage(
        items=[sample_conversation_info], next_page_id="next_page"
    )
    mock_conversation_service.search_conversations.return_value = mock_page

    # Override the dependency
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.get(
            "/api/conversations/search",
            params={
                "page_id": "test_page",
                "limit": 50,
                "status": ConversationExecutionStatus.IDLE.value,
                "sort_order": ConversationSortOrder.UPDATED_AT_DESC.value,
                "archived": True,
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert len(data["items"]) == 1
        assert data["next_page_id"] == "next_page"

        # Verify service was called with correct parameters
        mock_conversation_service.search_conversations.assert_called_once_with(
            "test_page",
            50,
            ConversationExecutionStatus.IDLE,
            ConversationSortOrder.UPDATED_AT_DESC,
            True,
        )
    finally:
        client.app.dependency_overrides.clear()


def test_search_conversations_limit_validation(client, mock_conversation_service):
    """Test search_conversations endpoint with invalid limit values."""

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        # Test limit too low (gt=0 means > 0, so 0 should fail)
        response = client.get("/api/conversations/search", params={"limit": 0})
        assert response.status_code == 422

        # Test limit too high - rejected by FastAPI validation (le=100)
        response = client.get("/api/conversations/search", params={"limit": 101})
        assert response.status_code == 422

        # Test valid limit
        mock_conversation_service.search_conversations.return_value = ConversationPage(
            items=[], next_page_id=None
        )
        response = client.get("/api/conversations/search", params={"limit": 50})
        assert response.status_code == 200
    finally:
        client.app.dependency_overrides.clear()


def test_search_conversations_empty_result(client, mock_conversation_service):
    """Test search_conversations endpoint with empty result."""

    # Mock empty response
    mock_page = ConversationPage(items=[], next_page_id=None)
    mock_conversation_service.search_conversations.return_value = mock_page

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.get("/api/conversations/search")

        assert response.status_code == 200
        data = response.json()
        assert data["items"] == []
        assert data["next_page_id"] is None
    finally:
        client.app.dependency_overrides.clear()


def test_count_conversations_no_filter(client, mock_conversation_service):
    """Test count_conversations endpoint without status filter."""

    # Mock the service response
    mock_conversation_service.count_conversations.return_value = 5

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.get("/api/conversations/count")

        assert response.status_code == 200
        assert response.json() == 5

        # Verify service was called with no status filter
        mock_conversation_service.count_conversations.assert_called_once_with(
            None, False
        )
    finally:
        client.app.dependency_overrides.clear()


def test_count_conversations_with_archived_filter(client, mock_conversation_service):
    mock_conversation_service.count_conversations.return_value = 2
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.get("/api/conversations/count", params={"archived": "true"})

        assert response.status_code == 200
        assert response.json() == 2
        mock_conversation_service.count_conversations.assert_called_once_with(
            None, True
        )
    finally:
        client.app.dependency_overrides.clear()


def test_count_conversations_with_status_filter(client, mock_conversation_service):
    """Test count_conversations endpoint with status filter."""

    # Mock the service response
    mock_conversation_service.count_conversations.return_value = 3

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.get(
            "/api/conversations/count",
            params={"status": ConversationExecutionStatus.RUNNING.value},
        )

        assert response.status_code == 200
        assert response.json() == 3

        # Verify service was called with status filter
        mock_conversation_service.count_conversations.assert_called_once_with(
            ConversationExecutionStatus.RUNNING, False
        )
    finally:
        client.app.dependency_overrides.clear()


def test_count_conversations_zero_result(client, mock_conversation_service):
    """Test count_conversations endpoint with zero result."""

    # Mock zero count response
    mock_conversation_service.count_conversations.return_value = 0

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.get("/api/conversations/count")

        assert response.status_code == 200
        assert response.json() == 0
    finally:
        client.app.dependency_overrides.clear()


class _DamagedStore(NamedTuple):
    http: httpx.AsyncClient
    conversations_dir: Path
    workspace: Path
    oldest: str
    no_state: str
    bad_meta: str
    invalid_state: str
    newest: str


@asynccontextmanager
async def _serve(conversations_dir: Path) -> AsyncIterator[httpx.AsyncClient]:
    """The conversation routes over a real service on ``conversations_dir``."""
    app = FastAPI()
    add_domain_error_handler(app)
    app.include_router(conversation_router, prefix="/api")
    async with ConversationService(conversations_dir=conversations_dir) as service:
        install_test_context(app, conversation_service=service)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as http:
            yield http


@pytest.fixture
async def damaged_store(tmp_path) -> AsyncIterator[_DamagedStore]:
    """Five conversations, three of them damaged on disk before a restart.

    ``no_state`` has no ``base_state.json``, ``invalid_state`` has one that
    fails validation but reads ``finished``, and ``bad_meta`` has a
    ``meta.json`` that does not parse. ``oldest`` and ``newest`` are readable.
    """
    conversations_dir = tmp_path / "conversations"
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "keep.txt").write_text("keep")

    ids: list[str] = []
    async with _serve(conversations_dir) as http:
        for _ in range(5):
            response = await http.post(
                "/api/conversations",
                json={
                    "workspace": {"working_dir": str(workspace)},
                    "agent": {
                        "kind": "Agent",
                        "llm": {"model": "openai/test", "usage_id": "test"},
                    },
                },
            )
            assert response.status_code == 201, response.text
            ids.append(response.json()["id"])
    oldest, no_state, bad_meta, invalid_state, newest = ids

    def stored_file(conversation_id: str, name: str) -> Path:
        return conversations_dir / UUID(conversation_id).hex / name

    stored_file(no_state, "base_state.json").unlink()
    stored_file(bad_meta, "meta.json").write_text("{not json")
    stored_file(invalid_state, "base_state.json").write_text(
        '{"execution_status": "finished", "agent": null}'
    )

    async with _serve(conversations_dir) as http:
        yield _DamagedStore(
            http=http,
            conversations_dir=conversations_dir,
            workspace=workspace,
            oldest=oldest,
            no_state=no_state,
            bad_meta=bad_meta,
            invalid_state=invalid_state,
            newest=newest,
        )


@pytest.mark.asyncio
async def test_status_count_equals_status_search_on_a_damaged_store(damaged_store):
    """For every status, the count is what the search lists across its pages.

    Regression coverage for #7157: a record whose state is unreadable was
    counted under its status but left out of the search for that status.
    """
    http = damaged_store.http
    listed: dict[ConversationExecutionStatus, list[tuple[str, str]]] = {}
    for status in ConversationExecutionStatus:
        params: dict[str, str | int] = {"status": status.value, "limit": 1}
        entries: list[tuple[str, str]] = []
        for _ in range(6):  # one page more than the store has conversations
            response = await http.get("/api/conversations/search", params=params)
            assert response.status_code == 200, response.text
            page = response.json()
            on_page = [(item["id"], "readable") for item in page["items"]]
            on_page += [(item["id"], item["reason"]) for item in page["broken_items"]]
            assert len(on_page) <= 1
            entries += on_page
            if page["next_page_id"] is None:
                break
            params["page_id"] = page["next_page_id"]
        else:
            pytest.fail(f"{status}: paging did not end")

        count = await http.get(
            "/api/conversations/count", params={"status": status.value}
        )
        assert count.json() == len(entries), status
        listed[status] = entries

    assert listed.pop(ConversationExecutionStatus.IDLE) == [
        (damaged_store.newest, "readable"),
        (damaged_store.no_state, "state"),
        (damaged_store.oldest, "readable"),
    ]
    assert listed.pop(ConversationExecutionStatus.FINISHED) == [
        (damaged_store.invalid_state, "state")
    ]
    # ``bad_meta`` has no status on disk: no status lists or counts it.
    assert not any(listed.values())


@pytest.mark.asyncio
async def test_unfiltered_listing_and_delete_on_a_damaged_store(damaged_store):
    """Without a filter every damaged record is listed, counted and deletable."""
    http = damaged_store.http
    damaged = {
        damaged_store.no_state: "state",
        damaged_store.bad_meta: "metadata",
        damaged_store.invalid_state: "state",
    }
    readable = [damaged_store.newest, damaged_store.oldest]

    page = (await http.get("/api/conversations/search")).json()
    assert [item["id"] for item in page["items"]] == readable
    assert {item["id"]: item["reason"] for item in page["broken_items"]} == damaged
    assert (await http.get("/api/conversations/count")).json() == 5

    for conversation_id in damaged:
        response = await http.delete(f"/api/conversations/{conversation_id}")
        assert response.status_code == 200, response.text
        directory = damaged_store.conversations_dir / UUID(conversation_id).hex
        assert not directory.exists()
    assert (damaged_store.workspace / "keep.txt").read_text() == "keep"

    idle = {"status": ConversationExecutionStatus.IDLE.value}
    assert (await http.get("/api/conversations/count")).json() == 2
    assert (await http.get("/api/conversations/count", params=idle)).json() == 2
    page = (await http.get("/api/conversations/search", params=idle)).json()
    assert [item["id"] for item in page["items"]] == readable
    assert page["broken_items"] == []


def test_get_conversation_success(
    client, mock_conversation_service, sample_conversation_info, sample_conversation_id
):
    """Test get_conversation endpoint with existing conversation."""

    # Mock the service response
    mock_conversation_service.get_conversation.return_value = sample_conversation_info

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.get(f"/api/conversations/{sample_conversation_id}")

        assert response.status_code == 200
        data = response.json()
        assert data["id"] == str(sample_conversation_info.id)
        assert data["title"] == sample_conversation_info.title

        # Verify service was called with correct conversation ID
        mock_conversation_service.get_conversation.assert_called_once_with(
            sample_conversation_id
        )
    finally:
        client.app.dependency_overrides.clear()


def test_get_conversation_not_found(
    client, mock_conversation_service, sample_conversation_id
):
    """Test get_conversation endpoint with non-existent conversation."""

    # Mock the service to return None (conversation not found)
    mock_conversation_service.get_conversation.return_value = None

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.get(f"/api/conversations/{sample_conversation_id}")

        assert response.status_code == 404

        # Verify service was called with correct conversation ID
        mock_conversation_service.get_conversation.assert_called_once_with(
            sample_conversation_id
        )
    finally:
        client.app.dependency_overrides.clear()


def test_get_conversation_invalid_uuid(client, mock_conversation_service):
    """Test get_conversation endpoint with invalid UUID."""

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.get("/api/conversations/invalid-uuid")

        assert response.status_code == 422  # Validation error for invalid UUID
    finally:
        client.app.dependency_overrides.clear()


def test_batch_get_conversations_success(
    client, mock_conversation_service, sample_conversation_info
):
    """Test batch_get_conversations endpoint with valid IDs."""

    # Create additional conversation info for testing
    conversation_id_1 = uuid4()
    conversation_id_2 = uuid4()

    # Mock the service response - return one found, one None
    mock_conversation_service.batch_get_conversations.return_value = [
        sample_conversation_info,
        None,
    ]

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.get(
            "/api/conversations",
            params={"ids": [str(conversation_id_1), str(conversation_id_2)]},
        )

        assert response.status_code == 200
        data = response.json()
        assert len(data) == 2
        assert data[0]["id"] == str(sample_conversation_info.id)
        assert data[1] is None

        # Verify service was called with correct IDs
        mock_conversation_service.batch_get_conversations.assert_called_once_with(
            [conversation_id_1, conversation_id_2]
        )
    finally:
        client.app.dependency_overrides.clear()


def test_batch_get_conversations_empty_list(client, mock_conversation_service):
    """Test batch_get_conversations endpoint with empty ID list."""

    # Mock empty response
    mock_conversation_service.batch_get_conversations.return_value = []

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        # FastAPI requires at least one value for query parameters that expect a list
        # So we'll test with a single valid UUID instead
        test_id = str(uuid4())
        mock_conversation_service.batch_get_conversations.return_value = [None]

        response = client.get("/api/conversations", params={"ids": [test_id]})

        assert response.status_code == 200
        data = response.json()
        assert data == [None]

        # Verify service was called
        mock_conversation_service.batch_get_conversations.assert_called_once()
    finally:
        client.app.dependency_overrides.clear()


def test_batch_get_conversations_too_many_ids(client, mock_conversation_service):
    """Test batch_get_conversations endpoint with too many IDs."""

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        # 100 ids exceed the 99-id limit: a 422 naming the limit, not a 500
        many_ids = [str(uuid4()) for _ in range(100)]
        response = client.get("/api/conversations", params={"ids": many_ids})
        assert response.status_code == 422
        assert "at most 99 items" in response.text
        mock_conversation_service.batch_get_conversations.assert_not_called()

        # Test with 99 IDs (should work)
        mock_conversation_service.batch_get_conversations.return_value = [None] * 99
        valid_ids = [str(uuid4()) for _ in range(99)]
        response = client.get("/api/conversations", params={"ids": valid_ids})
        assert response.status_code == 200
        assert response.json() == [None] * 99
    finally:
        client.app.dependency_overrides.clear()


def test_batch_get_conversations_openapi_declares_id_limit(client):
    """The 99-id limit is part of the published schema, not only enforced."""
    operation = client.app.openapi()["paths"]["/api/conversations"]["get"]
    ids_param = next(p for p in operation["parameters"] if p["name"] == "ids")
    assert ids_param["schema"]["maxItems"] == 99


def test_batch_get_conversations_invalid_uuid(client, mock_conversation_service):
    """Test batch_get_conversations endpoint with invalid UUID."""

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.get("/api/conversations", params={"ids": ["invalid-uuid"]})

        assert response.status_code == 422  # Validation error for invalid UUID
    finally:
        client.app.dependency_overrides.clear()


def test_start_conversation_new(
    client, mock_conversation_service, sample_conversation_info
):
    """Test start_conversation endpoint creating a new conversation."""

    # Mock the service response - new conversation created
    mock_conversation_service.start_conversation.return_value = (
        sample_conversation_info,
        True,
    )

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        # Create request data with proper serialization
        request_data = {
            "agent": {
                "kind": "Agent",
                "llm": {
                    "model": "gpt-4o",
                    "api_key": "test-key",
                    "usage_id": "test-llm",
                },
                "tools": [{"name": "TerminalTool"}],
            },
            "workspace": {"working_dir": "/tmp/test"},
            "initial_message": {
                "role": "user",
                "content": [{"type": "text", "text": "Hello, world!"}],
            },
        }

        response = client.post("/api/conversations", json=request_data)

        assert response.status_code == 201  # Created
        data = response.json()
        assert data["id"] == str(sample_conversation_info.id)
        assert data["title"] == sample_conversation_info.title

        # Verify service was called
        mock_conversation_service.start_conversation.assert_called_once()
    finally:
        client.app.dependency_overrides.clear()


def test_start_conversation_merges_observability_headers(
    client, mock_conversation_service, sample_conversation_info
):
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
                "kind": "Agent",
                "llm": {"model": "gpt-4o", "api_key": "test-key"},
                "tools": [{"name": "TerminalTool"}],
            },
            "workspace": {"working_dir": "/tmp/test"},
            "observability_metadata": {"caller": "body"},
        }

        response = client.post(
            "/api/conversations",
            json=request_data,
            headers={
                "X-OpenHands-Observability-Metadata": (
                    '{"automation.id":"a1","caller":"header"}'
                ),
                "X-OpenHands-Observability-Span-Name": "automation.conversation",
                "X-OpenHands-Observability-Tags": "automation,webhook",
                "X-OpenHands-Observability-Parent-Span-Context": "parent-context",
            },
        )

        assert response.status_code == 201
        request = mock_conversation_service.start_conversation.call_args.args[0]
        assert request.observability_metadata == {
            "automation.id": "a1",
            "caller": "body",
        }
        assert request.observability_span_name == "automation.conversation"
        assert request.observability_tags == ["automation", "webhook"]
        assert request.observability_parent_span_context == "parent-context"
    finally:
        client.app.dependency_overrides.clear()


def test_start_conversation_body_observability_overrides_headers(
    client, mock_conversation_service, sample_conversation_info
):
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
                "kind": "Agent",
                "llm": {"model": "gpt-4o", "api_key": "test-key"},
                "tools": [{"name": "TerminalTool"}],
            },
            "workspace": {"working_dir": "/tmp/test"},
            "observability_span_name": "body.span",
            "observability_tags": ["body_tag"],
        }

        response = client.post(
            "/api/conversations",
            json=request_data,
            headers={
                "X-OpenHands-Observability-Span-Name": "header.span",
                "X-OpenHands-Observability-Tags": "header_tag",
            },
        )

        assert response.status_code == 201
        request = mock_conversation_service.start_conversation.call_args.args[0]
        assert request.observability_span_name == "body.span"
        assert request.observability_tags == ["body_tag"]
    finally:
        client.app.dependency_overrides.clear()


def test_start_conversation_existing(
    client, mock_conversation_service, sample_conversation_info
):
    """Test start_conversation endpoint with existing conversation."""

    # Mock the service response - existing conversation returned
    mock_conversation_service.start_conversation.return_value = (
        sample_conversation_info,
        False,
    )

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        # Create request data with proper serialization
        request_data = {
            "agent": {
                "kind": "Agent",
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

        assert response.status_code == 200  # OK (existing)
        data = response.json()
        assert data["id"] == str(sample_conversation_info.id)

        # Verify service was called
        mock_conversation_service.start_conversation.assert_called_once()
    finally:
        client.app.dependency_overrides.clear()


def _launched_agent(request: StartConversationRequest) -> AgentBase:
    def no_stores() -> LaunchStores:
        raise AssertionError("an agent_settings launch reads no store")

    return finalize(
        launch_source(request, no_stores, None), LaunchRuntime(browser_available=True)
    ).agent


def test_start_conversation_accepts_openhands_agent_settings(
    client, mock_conversation_service
):
    now = utc_now()
    info = ConversationInfo(
        id=uuid4(),
        agent=Agent(llm=LLM(model="settings-model", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir="/tmp/test"),
        execution_status=ConversationExecutionStatus.IDLE,
        title="Settings Conversation",
        created_at=now,
        updated_at=now,
    )
    mock_conversation_service.start_conversation.return_value = (info, True)
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            "/api/conversations",
            json={
                "agent_settings": {
                    "schema_version": 1,
                    "agent_kind": "llm",
                    "llm": {"model": "settings-model", "usage_id": "test-llm"},
                    "tools": [],
                    "verification": {
                        "confirmation_mode": True,
                        "security_analyzer": "llm",
                    },
                },
                "workspace": {"working_dir": "/tmp/test"},
            },
        )

        assert response.status_code == 201
        request = mock_conversation_service.start_conversation.call_args.args[0]
        assert request.agent is None
        assert (
            request.model_dump(mode="json")["agent_settings"] == request.agent_settings
        )
        agent = _launched_agent(request)
        assert agent.kind == "Agent"
        assert agent.llm.model == "settings-model"
    finally:
        client.app.dependency_overrides.clear()


def test_start_conversation_agent_settings_uses_sdk_default_tools(
    client, mock_conversation_service, monkeypatch, tmp_path
):
    profile_dir = tmp_path / "profiles"
    profile_dir.mkdir()
    monkeypatch.setattr(llm_profile_store, "_DEFAULT_PROFILE_DIR", profile_dir)
    LLMProfileStore(base_dir=profile_dir).save(
        "fast", LLM(model="fast-model", usage_id="fast")
    )

    now = utc_now()
    info = ConversationInfo(
        id=uuid4(),
        agent=Agent(llm=LLM(model="settings-model", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir="/tmp/test"),
        execution_status=ConversationExecutionStatus.IDLE,
        title="Settings Conversation",
        created_at=now,
        updated_at=now,
    )
    mock_conversation_service.start_conversation.return_value = (info, True)
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            "/api/conversations",
            json={
                "agent_settings": {
                    "schema_version": 1,
                    "agent_kind": "llm",
                    "llm": {"model": "settings-model", "usage_id": "test-llm"},
                    "enable_switch_llm_tool": True,
                    "tools": [
                        {"name": "terminal", "params": {}},
                        {"name": "file_editor", "params": {}},
                        {"name": "task_tracker", "params": {}},
                        {"name": "browser_tool_set", "params": {}},
                    ],
                },
                "workspace": {"working_dir": "/tmp/test"},
            },
        )

        assert response.status_code == 201
        request = mock_conversation_service.start_conversation.call_args.args[0]
        agent = _launched_agent(request)
        assert "SwitchLLMTool" in agent.include_default_tools
        assert {tool.name for tool in agent.tools} == {
            "terminal",
            "file_editor",
            "task_tracker",
            "browser_tool_set",
        }
    finally:
        client.app.dependency_overrides.clear()


def test_start_conversation_accepts_acp_agent(client, mock_conversation_service):
    now = utc_now()
    acp_info = ConversationInfo(
        id=uuid4(),
        agent=ACPAgent(acp_command=["echo", "test"]),
        workspace=LocalWorkspace(working_dir="/tmp/test"),
        execution_status=ConversationExecutionStatus.IDLE,
        title="ACP Conversation",
        created_at=now,
        updated_at=now,
    )
    mock_conversation_service.start_conversation.return_value = (acp_info, True)
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            "/api/conversations",
            json={
                "agent": {
                    "kind": "ACPAgent",
                    "acp_command": ["echo", "test"],
                },
                "workspace": {"working_dir": "/tmp/test"},
            },
        )

        assert response.status_code == 201
        assert response.json()["agent"]["kind"] == "ACPAgent"
        mock_conversation_service.start_conversation.assert_called_once()
    finally:
        client.app.dependency_overrides.clear()


def test_start_conversation_accepts_acp_agent_settings(
    client, mock_conversation_service
):
    now = utc_now()
    acp_info = ConversationInfo(
        id=uuid4(),
        agent=ACPAgent(acp_command=["echo", "settings"]),
        workspace=LocalWorkspace(working_dir="/tmp/test"),
        execution_status=ConversationExecutionStatus.IDLE,
        title="ACP Conversation",
        created_at=now,
        updated_at=now,
    )
    mock_conversation_service.start_conversation.return_value = (acp_info, True)
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            "/api/conversations",
            json={
                "agent_settings": {
                    "schema_version": AGENT_SETTINGS_SCHEMA_VERSION,
                    "agent_kind": "acp",
                    "acp_server": "custom",
                    "acp_command": ["echo", "settings"],
                    "acp_args": ["--verbose"],
                    "acp_model": "acp-test-model",
                    "acp_session_mode": "bypassPermissions",
                    "acp_prompt_timeout": 123.0,
                },
                "workspace": {"working_dir": "/tmp/test"},
            },
        )

        assert response.status_code == 201
        request = mock_conversation_service.start_conversation.call_args.args[0]
        agent = _launched_agent(request)
        assert isinstance(agent, ACPAgent)
        assert agent.acp_command == ["echo", "settings"]
        assert agent.acp_args == ["--verbose"]
        assert agent.acp_model == "acp-test-model"
        assert agent.acp_session_mode == "bypassPermissions"
        assert agent.acp_prompt_timeout == 123.0

    finally:
        client.app.dependency_overrides.clear()


@pytest.mark.parametrize(
    "agent_settings",
    [
        {"agent_kind": "invalid"},
        "not-a-settings-object",
    ],
)
def test_start_conversation_rejects_invalid_agent_settings(
    client, mock_conversation_service, agent_settings
):
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            "/api/conversations",
            json={
                "agent_settings": agent_settings,
                "workspace": {"working_dir": "/tmp/test"},
            },
        )

        assert response.status_code == 422
        mock_conversation_service.start_conversation.assert_not_called()
    finally:
        client.app.dependency_overrides.clear()


def test_start_conversation_agent_takes_precedence_over_agent_settings(
    client, mock_conversation_service
):
    now = utc_now()
    info = ConversationInfo(
        id=uuid4(),
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir="/tmp/test"),
        execution_status=ConversationExecutionStatus.IDLE,
        created_at=now,
        updated_at=now,
    )
    mock_conversation_service.start_conversation.return_value = (info, True)
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            "/api/conversations",
            json={
                "agent": {
                    "llm": {"model": "gpt-4o", "usage_id": "test-llm"},
                    "tools": [],
                },
                "agent_settings": {"agent_kind": "invalid"},
                "workspace": {"working_dir": "/tmp/test"},
            },
        )

        assert response.status_code == 201
        request = mock_conversation_service.start_conversation.call_args.args[0]
        assert request.agent.kind == "Agent"
    finally:
        client.app.dependency_overrides.clear()


def test_start_conversation_rejects_acp_agent_without_kind(
    client, mock_conversation_service
):
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            "/api/conversations",
            json={
                "agent": {"acp_command": ["echo", "test"]},
                "workspace": {"working_dir": "/tmp/test"},
            },
        )

        assert response.status_code == 422
        mock_conversation_service.start_conversation.assert_not_called()
    finally:
        client.app.dependency_overrides.clear()


def test_start_conversation_invalid_request(client, mock_conversation_service):
    """Test start_conversation endpoint with invalid request data."""

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        # Test with missing required fields
        invalid_request = {"invalid": "data"}

        response = client.post("/api/conversations", json=invalid_request)

        assert response.status_code == 422  # Validation error
    finally:
        client.app.dependency_overrides.clear()


@pytest.mark.parametrize("value", ["plain-value", 5, None, True])
def test_start_conversation_non_object_secret_is_422(
    client, mock_conversation_service, value
):
    """A secret value that is not an object is a 422, never a 500."""

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        request = {
            "agent": {
                "kind": "Agent",
                "llm": {"model": "gpt-4o", "api_key": "k", "usage_id": "test-llm"},
                "tools": [],
            },
            "workspace": {"working_dir": "/tmp/test"},
            "secrets": {"PLAIN": value},
        }

        response = client.post("/api/conversations", json=request)

        assert response.status_code == 422
        assert response.json()["detail"][0]["loc"] == ["body", "secrets", "PLAIN"]
        mock_conversation_service.start_conversation.assert_not_called()
    finally:
        client.app.dependency_overrides.clear()


@pytest.mark.parametrize("value", [5, None, True])
def test_update_secrets_non_string_value_is_422(
    client, mock_conversation_service, mock_event_service, sample_conversation_id, value
):
    """A number, null or boolean secret value is a 422, never a 500."""

    mock_conversation_service.get_event_service.return_value = mock_event_service
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/secrets",
            json={"secrets": {"BAD": value}},
        )

        assert response.status_code == 422
        assert response.json()["detail"][0]["loc"] == ["body", "secrets", "BAD"]
        mock_event_service.update_secrets.assert_not_called()
    finally:
        client.app.dependency_overrides.clear()


def test_start_conversation_minimal_request(
    client, mock_conversation_service, sample_conversation_info
):
    """Test start_conversation endpoint with minimal valid request."""

    # Mock the service response
    mock_conversation_service.start_conversation.return_value = (
        sample_conversation_info,
        True,
    )

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        # Create minimal valid request
        minimal_request = {
            "agent": {
                "kind": "Agent",
                "llm": {
                    "model": "gpt-4o",
                    "api_key": "test-key",
                    "usage_id": "test-llm",
                },
                "tools": [{"name": "TerminalTool"}],
            },
            "workspace": {"working_dir": "/tmp/test"},
        }

        response = client.post("/api/conversations", json=minimal_request)

        assert response.status_code == 201
        data = response.json()
        assert data["id"] == str(sample_conversation_info.id)
    finally:
        client.app.dependency_overrides.clear()


def test_start_conversation_legacy_request_without_agent_kind(
    client, mock_conversation_service, sample_conversation_info
):
    """v1 conversation creation should preserve the pre-ACP agent shape."""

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
        mock_conversation_service.start_conversation.assert_called_once()
    finally:
        client.app.dependency_overrides.clear()


def test_pause_conversation_success(
    client, mock_conversation_service, sample_conversation_id
):
    """Test pause_conversation endpoint with successful pause."""

    # Mock the service response - pause successful
    mock_conversation_service.pause_conversation.return_value = True

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(f"/api/conversations/{sample_conversation_id}/pause")

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True

        # Verify service was called with correct conversation ID
        mock_conversation_service.pause_conversation.assert_called_once_with(
            sample_conversation_id
        )
    finally:
        client.app.dependency_overrides.clear()


def test_pause_conversation_not_found(
    client, mock_conversation_service, sample_conversation_id
):
    """An unknown conversation is the 404 the route declares, not a 400."""

    mock_conversation_service.pause_conversation.return_value = False

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(f"/api/conversations/{sample_conversation_id}/pause")

        assert response.status_code == 404

        # Verify service was called
        mock_conversation_service.pause_conversation.assert_called_once_with(
            sample_conversation_id
        )
    finally:
        client.app.dependency_overrides.clear()


def test_interrupt_conversation_not_found(
    client, mock_conversation_service, sample_conversation_id
):
    """An unknown conversation is the 404 the route declares, not a 400."""

    mock_conversation_service.interrupt_conversation.return_value = False

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(f"/api/conversations/{sample_conversation_id}/interrupt")

        assert response.status_code == 404
        mock_conversation_service.interrupt_conversation.assert_called_once_with(
            sample_conversation_id
        )
    finally:
        client.app.dependency_overrides.clear()


def test_delete_conversation_success(
    client, mock_conversation_service, sample_conversation_id
):
    """Test delete_conversation endpoint with successful deletion."""

    # Mock the service response - deletion successful
    mock_conversation_service.delete_conversation.return_value = True

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.delete(f"/api/conversations/{sample_conversation_id}")

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True

        # Verify service was called with correct conversation ID
        mock_conversation_service.delete_conversation.assert_called_once_with(
            sample_conversation_id
        )
    finally:
        client.app.dependency_overrides.clear()


def test_delete_conversation_not_found(
    client, mock_conversation_service, sample_conversation_id
):
    """An unknown or already deleted conversation is 404, not 400."""

    mock_conversation_service.delete_conversation.return_value = False

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.delete(f"/api/conversations/{sample_conversation_id}")

        assert response.status_code == 404

        # Verify service was called
        mock_conversation_service.delete_conversation.assert_called_once_with(
            sample_conversation_id
        )
    finally:
        client.app.dependency_overrides.clear()


def test_run_conversation_success(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """Test run_conversation endpoint with successful run."""

    # Mock the service responses
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.run.return_value = None  # Successful run

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(f"/api/conversations/{sample_conversation_id}/run")

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True

        # Verify services were called
        mock_conversation_service.get_event_service.assert_called_once_with(
            sample_conversation_id
        )
        mock_event_service.run.assert_called_once()
    finally:
        client.app.dependency_overrides.clear()


def test_run_conversation_not_found(
    client, mock_conversation_service, sample_conversation_id
):
    """Test run_conversation endpoint when conversation is not found."""

    # Mock the service response - conversation not found
    mock_conversation_service.get_event_service.return_value = None

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(f"/api/conversations/{sample_conversation_id}/run")

        assert response.status_code == 404

        # Verify service was called
        mock_conversation_service.get_event_service.assert_called_once_with(
            sample_conversation_id
        )
    finally:
        client.app.dependency_overrides.clear()


def test_start_goal_in_conversation_success(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """/goal endpoint forwards the objective to the event service."""
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.start_goal_loop.return_value = None

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )
    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/goal",
            json={"objective": "build x"},
        )
        assert response.status_code == 200
        assert response.json()["success"] is True
        mock_event_service.start_goal_loop.assert_awaited_once_with(
            "build x", max_iterations=10
        )
    finally:
        client.app.dependency_overrides.clear()


def test_start_goal_in_conversation_not_found(
    client, mock_conversation_service, sample_conversation_id
):
    """/goal returns 404 when the conversation is unknown."""
    mock_conversation_service.get_event_service.return_value = None

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )
    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/goal",
            json={"objective": "build x"},
        )
        assert response.status_code == 404
    finally:
        client.app.dependency_overrides.clear()


def test_start_goal_in_conversation_rejects_busy_loop(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """/goal returns 409 when a goal loop or conversation run is active."""
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.start_goal_loop.side_effect = GoalAlreadyRunning()

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )
    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/goal",
            json={"objective": "build x"},
        )
        assert response.status_code == 409
    finally:
        client.app.dependency_overrides.clear()


def test_stop_goal_in_conversation_success(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """/goal/stop endpoint forwards to the event service."""
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.stop_goal_loop.return_value = True

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )
    try:
        response = client.post(f"/api/conversations/{sample_conversation_id}/goal/stop")
        assert response.status_code == 200
        assert response.json()["success"] is True
        mock_event_service.stop_goal_loop.assert_awaited_once()
    finally:
        client.app.dependency_overrides.clear()


def test_stop_goal_in_conversation_not_found(
    client, mock_conversation_service, sample_conversation_id
):
    """/goal/stop returns 404 when the conversation is unknown."""
    mock_conversation_service.get_event_service.return_value = None

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )
    try:
        response = client.post(f"/api/conversations/{sample_conversation_id}/goal/stop")
        assert response.status_code == 404
    finally:
        client.app.dependency_overrides.clear()


def test_resume_goal_in_conversation_success(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """/goal/resume endpoint forwards to the event service."""
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.resume_goal_loop.return_value = None

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )
    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/goal/resume"
        )
        assert response.status_code == 200
        assert response.json()["success"] is True
        mock_event_service.resume_goal_loop.assert_awaited_once()
    finally:
        client.app.dependency_overrides.clear()


def test_resume_goal_in_conversation_not_found(
    client, mock_conversation_service, sample_conversation_id
):
    """/goal/resume returns 404 when the conversation is unknown."""
    mock_conversation_service.get_event_service.return_value = None

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )
    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/goal/resume"
        )
        assert response.status_code == 404
    finally:
        client.app.dependency_overrides.clear()


def test_resume_goal_in_conversation_no_resumable(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """/goal/resume returns 400 when there is nothing to resume."""
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.resume_goal_loop.side_effect = ValueError("no_resumable_goal")

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )
    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/goal/resume"
        )
        assert response.status_code == 400
    finally:
        client.app.dependency_overrides.clear()


def test_switch_acp_model_success(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """switch_acp_model endpoint forwards the model to the event service."""
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.switch_acp_model.return_value = None

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )
    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/switch_acp_model",
            json={"model": "haiku"},
        )
        assert response.status_code == 200
        assert response.json()["success"] is True
        mock_event_service.switch_acp_model.assert_awaited_once_with("haiku")
    finally:
        client.app.dependency_overrides.clear()


@pytest.mark.parametrize(
    ("side_effect", "status_code"),
    [(None, 200), (ValueError("not offered"), 400), (TimeoutError("slow"), 504)],
)
def test_switch_acp_effort(
    client,
    mock_conversation_service,
    mock_event_service,
    sample_conversation_id,
    side_effect,
    status_code,
):
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.switch_acp_effort.side_effect = side_effect

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )
    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/switch_acp_effort",
            json={"effort": "high"},
        )
        assert response.status_code == status_code
        mock_event_service.switch_acp_effort.assert_awaited_once_with("high")
    finally:
        client.app.dependency_overrides.clear()


def test_switch_acp_model_not_found(
    client, mock_conversation_service, sample_conversation_id
):
    """switch_acp_model returns 404 when the conversation is unknown."""
    mock_conversation_service.get_event_service.return_value = None

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )
    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/switch_acp_model",
            json={"model": "haiku"},
        )
        assert response.status_code == 404
    finally:
        client.app.dependency_overrides.clear()


@pytest.mark.parametrize(
    ("model", "error_message"),
    [
        pytest.param(
            "haiku",
            "switch_acp_model is only supported for ACP conversations.",
            id="non_acp",
        ),
        # The event service raises the shared ``inactive_service`` ValueError for
        # a closed or never-started conversation.
        pytest.param("haiku", "inactive_service", id="inactive_service"),
        # ``ACPAgent.set_acp_model`` translates ``acp.exceptions.RequestError``
        # (e.g. method-not-found, invalid model id) into a ValueError, so a
        # protocol-level rejection is a 400 rather than an opaque 500.
        pytest.param(
            "bogus",
            "ACP server rejected model switch to 'bogus': method not found",
            id="protocol_error",
        ),
    ],
)
def test_switch_acp_model_value_error_returns_400(
    client,
    mock_conversation_service,
    mock_event_service,
    sample_conversation_id,
    model,
    error_message,
):
    """A ValueError from the event service maps to 400."""
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.switch_acp_model.side_effect = ValueError(error_message)

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )
    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/switch_acp_model",
            json={"model": model},
        )
        assert response.status_code == 400
    finally:
        client.app.dependency_overrides.clear()


def test_switch_acp_model_pre_session_returns_200(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """A switch before the first run() is a 200, not a 409.

    Regression for #3763: the SDK now persists (defers) a pre-session switch
    instead of raising, so the route no longer maps it to 409 "ACP session not
    initialized yet". The event service returns normally (the deferral is
    applied when the first session starts).
    """
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.switch_acp_model.return_value = None

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )
    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/switch_acp_model",
            json={"model": "haiku"},
        )
        assert response.status_code == 200
        mock_event_service.switch_acp_model.assert_awaited_once_with("haiku")
    finally:
        client.app.dependency_overrides.clear()


def test_switch_acp_model_timeout_returns_504(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """A TimeoutError (wedged/slow ACP server) maps to 504, not 500.

    ``ACPAgent.set_acp_model`` bounds the provider model-selection round-trip
    with ``acp_prompt_timeout``; an expired call raises ``TimeoutError``, which
    the route surfaces as a Gateway Timeout rather than an opaque 500.
    """
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.switch_acp_model.side_effect = TimeoutError(
        "ACP server did not answer model switch within 600s"
    )

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )
    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/switch_acp_model",
            json={"model": "haiku"},
        )
        assert response.status_code == 504
    finally:
        client.app.dependency_overrides.clear()


def test_run_conversation_already_running(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """Test run_conversation endpoint when conversation is already running."""

    # Mock the service responses
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.run.side_effect = ConversationAlreadyRunning()

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(f"/api/conversations/{sample_conversation_id}/run")

        assert response.status_code == 409  # Conflict
        data = response.json()
        assert "already running" in data["detail"]

        # Verify services were called
        mock_conversation_service.get_event_service.assert_called_once_with(
            sample_conversation_id
        )
        mock_event_service.run.assert_called_once()
    finally:
        client.app.dependency_overrides.clear()


def test_run_conversation_other_error(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """Test run_conversation endpoint with other ValueError."""

    # Mock the service responses
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.run.side_effect = ValueError("some other error")

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(f"/api/conversations/{sample_conversation_id}/run")

        assert response.status_code == 400  # Bad Request
        data = response.json()
        assert data["detail"] == "some other error"
    finally:
        client.app.dependency_overrides.clear()


def test_add_conversation_mcp_servers_success(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.add_mcp_servers.return_value = None
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/mcp",
            json={"mcp_servers": {"docs": {"command": "true"}}},
        )

        assert response.status_code == 200
        assert response.json()["success"] is True
        mock_event_service.add_mcp_servers.assert_called_once()
        servers = mock_event_service.add_mcp_servers.call_args.args[0]
        assert set(servers) == {"docs"}
        assert servers["docs"].command == "true"
    finally:
        client.app.dependency_overrides.clear()


def test_add_conversation_mcp_servers_not_found(
    client, mock_conversation_service, sample_conversation_id
):
    mock_conversation_service.get_event_service.return_value = None
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/mcp",
            json={"mcp_servers": {"docs": {"command": "true"}}},
        )

        assert response.status_code == 404
    finally:
        client.app.dependency_overrides.clear()


def test_add_conversation_mcp_servers_decrypts_oauth_state(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    from base64 import urlsafe_b64encode

    from openhands.sdk.utils.cipher import Cipher

    secret_key = urlsafe_b64encode(b"m" * 32).decode("ascii")
    cipher = Cipher(secret_key)
    encrypted_access_token = cipher.encrypt(SecretStr("linear-access-token"))
    assert encrypted_access_token is not None
    install_test_context(
        client.app,
        Config(
            static_files_path=None,
            session_api_keys=[],
            secret_key=SecretStr(secret_key),
        ),
    )
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.add_mcp_servers.return_value = None
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/mcp",
            json={
                "mcp_servers": {
                    "linear": {
                        "transport": "http",
                        "url": "https://mcp.linear.app/mcp",
                        "auth": {
                            "strategy": "oauth2",
                            "state": {
                                "tokens": {"access_token": encrypted_access_token}
                            },
                        },
                    }
                }
            },
        )

        assert response.status_code == 200
        servers = mock_event_service.add_mcp_servers.call_args.args[0]
        auth = servers["linear"].auth
        assert auth is not None
        state = auth.state
        assert state is not None
        tokens = state.tokens
        assert tokens is not None
        access_token = tokens.access_token
        assert access_token is not None
        assert access_token.get_secret_value() == "linear-access-token"
    finally:
        client.app.dependency_overrides.clear()


def test_add_conversation_mcp_servers_invalid(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.add_mcp_servers.side_effect = ValueError("legacy protocol")
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/mcp",
            json={"mcp_servers": {"old": {"command": "true"}}},
        )

        assert response.status_code == 400
        assert response.json()["detail"] == "legacy protocol"
    finally:
        client.app.dependency_overrides.clear()


def test_add_conversation_mcp_servers_start_failure_is_invalid(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.add_mcp_servers.side_effect = MCPServerStartError(
        "dies", "Could not start MCP server dies: Connection closed"
    )
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/mcp",
            json={"mcp_servers": {"dies": {"command": "true"}}},
        )

        assert response.status_code == 400
        assert response.json()["detail"] == (
            "Could not start MCP server dies: Connection closed"
        )
    finally:
        client.app.dependency_overrides.clear()


def test_update_conversation_secrets_success(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """Test update_conversation_secrets endpoint with successful update."""

    # Mock the service responses
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.update_secrets.return_value = None

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        # Use proper secret source format
        request_data = {
            "secrets": {
                "API_KEY": {"kind": "StaticSecret", "value": "secret-value"},
                "TOKEN": {"kind": "StaticSecret", "value": "token-value"},
            }
        }

        response = client.post(
            f"/api/conversations/{sample_conversation_id}/secrets", json=request_data
        )

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True

        # Verify services were called
        mock_conversation_service.get_event_service.assert_called_once_with(
            sample_conversation_id
        )
        mock_event_service.update_secrets.assert_called_once()
    finally:
        client.app.dependency_overrides.clear()


def test_update_conversation_secrets_not_found(
    client, mock_conversation_service, sample_conversation_id
):
    """Test update_conversation_secrets endpoint when conversation is not found."""

    # Mock the service response - conversation not found
    mock_conversation_service.get_event_service.return_value = None

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        request_data = {
            "secrets": {"API_KEY": {"kind": "StaticSecret", "value": "secret-value"}}
        }

        response = client.post(
            f"/api/conversations/{sample_conversation_id}/secrets", json=request_data
        )

        assert response.status_code == 404

        # Verify service was called
        mock_conversation_service.get_event_service.assert_called_once_with(
            sample_conversation_id
        )
    finally:
        client.app.dependency_overrides.clear()


def test_set_conversation_confirmation_policy_success(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """Test set_conversation_confirmation_policy endpoint with successful update."""

    # Mock the service responses
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.set_confirmation_policy.return_value = None

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        request_data = {"policy": {"kind": "NeverConfirm"}}

        response = client.post(
            f"/api/conversations/{sample_conversation_id}/confirmation_policy",
            json=request_data,
        )

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True

        # Verify services were called
        mock_conversation_service.get_event_service.assert_called_once_with(
            sample_conversation_id
        )
        mock_event_service.set_confirmation_policy.assert_called_once()
    finally:
        client.app.dependency_overrides.clear()


def test_set_conversation_confirmation_policy_not_found(
    client, mock_conversation_service, sample_conversation_id
):
    """Test set_conversation_confirmation_policy endpoint when conversation is not found."""  # noqa: E501

    # Mock the service response - conversation not found
    mock_conversation_service.get_event_service.return_value = None

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        request_data = {"policy": {"kind": "NeverConfirm"}}

        response = client.post(
            f"/api/conversations/{sample_conversation_id}/confirmation_policy",
            json=request_data,
        )

        assert response.status_code == 404

        # Verify service was called
        mock_conversation_service.get_event_service.assert_called_once_with(
            sample_conversation_id
        )
    finally:
        client.app.dependency_overrides.clear()


def test_update_conversation_success(
    client, mock_conversation_service, sample_conversation_id
):
    """Test update_conversation endpoint with successful update."""

    # Mock the service response - update successful
    mock_conversation_service.projects.update_conversation_from_client.return_value = (
        True
    )

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        request_data = {"title": "Updated Conversation Title"}

        response = client.patch(
            f"/api/conversations/{sample_conversation_id}", json=request_data
        )

        assert response.status_code == 200
        data = response.json()
        assert data["success"] is True

        # Verify service was called with correct parameters
        mock_conversation_service.projects.update_conversation_from_client.assert_called_once()
        call_args = (
            mock_conversation_service.projects.update_conversation_from_client.call_args
        )
        assert call_args[0][0] == sample_conversation_id
        assert call_args[0][1].title == "Updated Conversation Title"
    finally:
        client.app.dependency_overrides.clear()


def test_update_conversation_not_found(
    client, mock_conversation_service, sample_conversation_id
):
    """An unknown conversation is 404, not 200 with success=false."""

    mock_conversation_service.projects.update_conversation_from_client.return_value = (
        False
    )

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        request_data = {"title": "Updated Title"}

        response = client.patch(
            f"/api/conversations/{sample_conversation_id}", json=request_data
        )

        assert response.status_code == 404

        # Verify service was called
        mock_conversation_service.projects.update_conversation_from_client.assert_called_once()
    finally:
        client.app.dependency_overrides.clear()


def test_update_conversation_invalid_title(
    client, mock_conversation_service, sample_conversation_id
):
    """Test update_conversation endpoint with invalid title."""

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        # Test with empty title
        request_data = {"title": ""}
        response = client.patch(
            f"/api/conversations/{sample_conversation_id}", json=request_data
        )
        assert response.status_code == 422  # Validation error

        # Test with too long title
        long_title = "x" * 201  # Exceeds max_length=200
        request_data = {"title": long_title}
        response = client.patch(
            f"/api/conversations/{sample_conversation_id}", json=request_data
        )
        assert response.status_code == 422  # Validation error
    finally:
        client.app.dependency_overrides.clear()


@pytest.mark.parametrize("title", ["   ", "\t\n"])
def test_update_conversation_whitespace_only_title_rejected(
    client, mock_conversation_service, sample_conversation_id, title
):
    """A whitespace-only title is rejected like an empty one (422) and the
    service is never called, so the stored title is kept."""

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.patch(
            f"/api/conversations/{sample_conversation_id}", json={"title": title}
        )
        assert response.status_code == 422
        mock_conversation_service.update_conversation.assert_not_called()
    finally:
        client.app.dependency_overrides.clear()


def test_generate_title_endpoint_removed_from_openapi(client):
    response = client.get("/openapi.json")
    assert response.status_code == 200

    openapi_schema = response.json()
    assert (
        "/api/conversations/{conversation_id}/generate_title"
        not in openapi_schema["paths"]
    )


def test_start_conversation_with_tool_module_qualnames(
    client, mock_conversation_service, sample_conversation_info
):
    """Test start_conversation endpoint with tool_module_qualnames field."""

    # Mock the service response
    mock_conversation_service.start_conversation.return_value = (
        sample_conversation_info,
        True,
    )

    # Override the dependency
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        request_data = {
            "agent": {
                "kind": "Agent",
                "llm": {
                    "model": "gpt-4o",
                    "api_key": "test-key",
                    "usage_id": "test-llm",
                },
                "tools": [
                    {"name": "glob"},
                    {"name": "grep"},
                    {"name": "planning_file_editor"},
                ],
            },
            "workspace": {"working_dir": "/tmp/test"},
            "tool_module_qualnames": {
                "glob": "openhands.tools.glob.definition",
                "grep": "openhands.tools.grep.definition",
                "planning_file_editor": (
                    "openhands.tools.planning_file_editor.definition"
                ),
            },
        }

        response = client.post("/api/conversations", json=request_data)

        assert response.status_code == 201
        data = response.json()
        assert data["id"] == str(sample_conversation_info.id)

        # Verify service was called
        mock_conversation_service.start_conversation.assert_called_once()
        call_args = mock_conversation_service.start_conversation.call_args
        request_arg = call_args[0][0]
        assert hasattr(request_arg, "tool_module_qualnames")
        assert request_arg.tool_module_qualnames == {
            "glob": "openhands.tools.glob.definition",
            "grep": "openhands.tools.grep.definition",
            "planning_file_editor": ("openhands.tools.planning_file_editor.definition"),
        }
    finally:
        client.app.dependency_overrides.clear()


def test_start_conversation_without_tool_module_qualnames(
    client, mock_conversation_service, sample_conversation_info
):
    """Test start_conversation endpoint without tool_module_qualnames field."""

    # Mock the service response
    mock_conversation_service.start_conversation.return_value = (
        sample_conversation_info,
        True,
    )

    # Override the dependency
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        request_data = {
            "agent": {
                "kind": "Agent",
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
        data = response.json()
        assert data["id"] == str(sample_conversation_info.id)

        # Verify service was called
        mock_conversation_service.start_conversation.assert_called_once()
        call_args = mock_conversation_service.start_conversation.call_args
        request_arg = call_args[0][0]
        assert hasattr(request_arg, "tool_module_qualnames")
        # Should default to empty dict
        assert request_arg.tool_module_qualnames == {}
    finally:
        client.app.dependency_overrides.clear()


def test_start_conversation_autotitle_defaults_to_true(
    client, mock_conversation_service, sample_conversation_info
):
    """autotitle defaults to True when not supplied in the request."""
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
                "kind": "Agent",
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
        assert request_arg.autotitle is True
    finally:
        client.app.dependency_overrides.clear()


def test_start_conversation_autotitle_false(
    client, mock_conversation_service, sample_conversation_info
):
    """autotitle=False is forwarded correctly to the service."""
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
                "kind": "Agent",
                "llm": {
                    "model": "gpt-4o",
                    "api_key": "test-key",
                    "usage_id": "test-llm",
                },
                "tools": [{"name": "TerminalTool"}],
            },
            "workspace": {"working_dir": "/tmp/test"},
            "autotitle": False,
        }
        response = client.post("/api/conversations", json=request_data)

        assert response.status_code == 201
        call_args = mock_conversation_service.start_conversation.call_args
        request_arg = call_args[0][0]
        assert request_arg.autotitle is False
    finally:
        client.app.dependency_overrides.clear()


def test_set_conversation_security_analyzer_success(
    client,
    sample_conversation_id,
    mock_conversation_service,
    mock_event_service,
    llm_security_analyzer,
):
    """Test successful setting of security analyzer via API endpoint."""
    # Setup mocks
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.set_security_analyzer.return_value = None

    # Override dependency
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    # Make request
    response = client.post(
        f"/api/conversations/{sample_conversation_id}/security_analyzer",
        json={"security_analyzer": llm_security_analyzer.model_dump()},
    )

    # Verify response
    assert response.status_code == 200
    assert response.json() == {"success": True}

    # Verify service calls
    mock_conversation_service.get_event_service.assert_called_once_with(
        sample_conversation_id
    )
    mock_event_service.set_security_analyzer.assert_called_once()


def test_set_conversation_security_analyzer_with_none(
    client, sample_conversation_id, mock_conversation_service, mock_event_service
):
    """Test setting security analyzer to None via API endpoint."""
    # Setup mocks
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.set_security_analyzer.return_value = None

    # Override dependency
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    # Make request with None analyzer
    response = client.post(
        f"/api/conversations/{sample_conversation_id}/security_analyzer",
        json={"security_analyzer": None},
    )

    # Verify response
    assert response.status_code == 200
    assert response.json() == {"success": True}

    # Verify service calls
    mock_conversation_service.get_event_service.assert_called_once_with(
        sample_conversation_id
    )
    mock_event_service.set_security_analyzer.assert_called_once_with(None)


def test_security_analyzer_endpoint_with_malformed_analyzer_data(
    client, sample_conversation_id, mock_conversation_service, mock_event_service
):
    """Test endpoint behavior with malformed security analyzer data."""
    # Setup mocks
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.set_security_analyzer.return_value = None

    # Override dependency
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    # Test with invalid analyzer type (should be rejected)
    response = client.post(
        f"/api/conversations/{sample_conversation_id}/security_analyzer",
        json={"security_analyzer": {"kind": "InvalidAnalyzerType"}},
    )

    # Should return validation error for unknown analyzer type
    assert response.status_code == 422
    response_data = response.json()
    assert "detail" in response_data


def test_update_secrets_with_string_values(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """Test update_secrets endpoint accepts plain string values."""

    # Mock the services
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.update_secrets.return_value = None

    # Override dependency
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        # Test with plain string secrets (should be auto-converted)
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/secrets",
            json={
                "secrets": {
                    "API_KEY": "plain-secret-value",
                    "TOKEN": "another-secret",
                }
            },
        )

        assert response.status_code == 200
        assert response.json() == {"success": True}

        # Verify the event service was called (secrets should be converted internally)
        mock_event_service.update_secrets.assert_called_once()
        call_args = mock_event_service.update_secrets.call_args

        # Verify secrets were converted to proper SecretSource objects
        secrets_dict = call_args[0][0]  # secrets parameter
        assert "API_KEY" in secrets_dict
        assert "TOKEN" in secrets_dict

    finally:
        client.app.dependency_overrides.clear()


def test_update_secrets_with_mixed_formats(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """Test update_secrets endpoint accepts mixed secret formats."""

    # Mock the services
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.update_secrets.return_value = None

    # Override dependency
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        # Test with mixed formats: plain strings and proper SecretSource objects
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/secrets",
            json={
                "secrets": {
                    "PLAIN_SECRET": "plain-value",
                    "STATIC_SECRET": {
                        "kind": "StaticSecret",
                        "value": "static-value",
                    },
                    "LOOKUP_SECRET": {
                        "kind": "LookupSecret",
                        "url": "https://example.com/secret",
                    },
                }
            },
        )

        assert response.status_code == 200
        assert response.json() == {"success": True}

        # Verify the event service was called
        mock_event_service.update_secrets.assert_called_once()
        call_args = mock_event_service.update_secrets.call_args

        # Verify all secrets are present
        secrets_dict = call_args[0][0]  # secrets parameter
        assert "PLAIN_SECRET" in secrets_dict
        assert "STATIC_SECRET" in secrets_dict
        assert "LOOKUP_SECRET" in secrets_dict

    finally:
        client.app.dependency_overrides.clear()


# --- switch_profile endpoint tests ---


def test_switch_conversation_profile_success(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """Test switch_conversation_profile endpoint with a valid profile."""
    mock_conversation = MagicMock()
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.get_conversation.return_value = mock_conversation

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/switch_profile",
            json={"profile_name": "gpt"},
        )

        assert response.status_code == 200
        assert response.json()["success"] is True

        mock_conversation_service.get_event_service.assert_called_once_with(
            sample_conversation_id
        )
        mock_event_service.get_conversation.assert_called_once()
        mock_conversation.switch_profile.assert_called_once_with("gpt")
    finally:
        client.app.dependency_overrides.clear()


def test_switch_conversation_profile_not_found(
    client, mock_conversation_service, sample_conversation_id
):
    """Test switch_conversation_profile endpoint when conversation is not found."""
    mock_conversation_service.get_event_service.return_value = None

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/switch_profile",
            json={"profile_name": "gpt"},
        )

        assert response.status_code == 404
        mock_conversation_service.get_event_service.assert_called_once_with(
            sample_conversation_id
        )
    finally:
        client.app.dependency_overrides.clear()


def test_switch_conversation_profile_nonexistent_profile(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """Test switch_conversation_profile when the profile does not exist on disk."""
    mock_conversation = MagicMock()
    mock_conversation.switch_profile.side_effect = FileNotFoundError(
        "Profile 'missing' not found"
    )
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.get_conversation.return_value = mock_conversation

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/switch_profile",
            json={"profile_name": "missing"},
        )

        assert response.status_code == 404
        assert "missing" in response.json()["detail"]
        mock_conversation.switch_profile.assert_called_once_with("missing")
    finally:
        client.app.dependency_overrides.clear()


def test_switch_conversation_profile_corrupted_profile(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """Test switch_conversation_profile when the profile is corrupted or invalid."""
    mock_conversation = MagicMock()
    mock_conversation.switch_profile.side_effect = ValueError("Invalid profile format")
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.get_conversation.return_value = mock_conversation

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/switch_profile",
            json={"profile_name": "corrupted"},
        )

        assert response.status_code == 400
        assert "Invalid profile format" in response.json()["detail"]
        mock_conversation.switch_profile.assert_called_once_with("corrupted")
    finally:
        client.app.dependency_overrides.clear()


def test_load_conversation_plugin_success(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """The /load_plugin endpoint forwards the plugin ref to EventService."""
    mock_conversation_service.get_event_service.return_value = mock_event_service
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/load_plugin",
            json={"plugin_ref": "review-bot@team"},
        )

        assert response.status_code == 200
        mock_event_service.load_plugin.assert_awaited_once_with("review-bot@team")
    finally:
        client.app.dependency_overrides.clear()


def test_load_conversation_plugin_not_found(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """The /load_plugin endpoint maps plugin resolution errors to 404."""
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.load_plugin.side_effect = PluginNotFoundError("missing")
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/load_plugin",
            json={"plugin_ref": "missing"},
        )

        assert response.status_code == 404
        assert "missing" in response.json()["detail"]
    finally:
        client.app.dependency_overrides.clear()


def test_load_conversation_plugin_malformed_ref_returns_400(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """The /load_plugin endpoint maps malformed plugin refs to 400."""
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.load_plugin.side_effect = PluginResolutionError(
        "Plugin reference must use 'plugin-name@marketplace-name'"
    )
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/load_plugin",
            json={"plugin_ref": "review-bot@"},
        )

        assert response.status_code == 400
        assert "Plugin reference must use" in response.json()["detail"]
    finally:
        client.app.dependency_overrides.clear()


def test_load_conversation_plugin_fetch_error_returns_400(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """The /load_plugin endpoint maps plugin fetch failures to 400."""
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.load_plugin.side_effect = PluginFetchError("fetch failed")
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/load_plugin",
            json={"plugin_ref": "review-bot@team"},
        )

        assert response.status_code == 400
        assert "fetch failed" in response.json()["detail"]
    finally:
        client.app.dependency_overrides.clear()


def test_load_conversation_plugin_file_not_found_returns_400(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """The /load_plugin endpoint maps plugin load failures to 400."""
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.load_plugin.side_effect = FileNotFoundError("missing plugin dir")
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/load_plugin",
            json={"plugin_ref": "review-bot@team"},
        )

        assert response.status_code == 400
        assert "missing plugin dir" in response.json()["detail"]
    finally:
        client.app.dependency_overrides.clear()


def test_load_conversation_plugin_conversation_not_found(
    client, mock_conversation_service, sample_conversation_id
):
    """The /load_plugin endpoint returns 404 when the conversation is missing."""
    mock_conversation_service.get_event_service.return_value = None
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/load_plugin",
            json={"plugin_ref": "review-bot@team"},
        )

        assert response.status_code == 404
    finally:
        client.app.dependency_overrides.clear()


def test_load_conversation_plugin_inactive_service_returns_400(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """The /load_plugin endpoint maps inactive runtime state to 400."""
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.load_plugin.side_effect = ServiceInactive()
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/load_plugin",
            json={"plugin_ref": "review-bot@team"},
        )

        assert response.status_code == 400
        assert "inactive_service" in response.json()["detail"]
    finally:
        client.app.dependency_overrides.clear()


def test_switch_conversation_llm_success(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """The /switch_llm endpoint forwards the inline LLM to switch_llm,
    bypassing the profile store (#3017).
    """
    mock_conversation = MagicMock()
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.get_conversation.return_value = mock_conversation

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    llm_payload = {
        "model": "openai/gpt-4o",
        "api_key": "sk-test",
        "usage_id": "caller-supplied-id",
    }

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/switch_llm",
            json={"llm": llm_payload},
        )

        assert response.status_code == 200
        mock_conversation.switch_llm.assert_called_once()
        forwarded_llm = mock_conversation.switch_llm.call_args.args[0]
        assert isinstance(forwarded_llm, LLM)
        assert forwarded_llm.model == "openai/gpt-4o"
        assert forwarded_llm.usage_id == "caller-supplied-id"
    finally:
        client.app.dependency_overrides.clear()


def test_switch_conversation_llm_decrypts_encrypted_api_key(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """When the server has a cipher and the client posts an encrypted api_key
    (the natural FE flow: GET profile with X-Expose-Secrets: encrypted, then
    forward into switch_llm), the router decrypts before applying. Regression
    for #3164.
    """
    from base64 import urlsafe_b64encode

    from openhands.sdk.utils.cipher import Cipher

    secret_key = urlsafe_b64encode(b"a" * 32).decode("ascii")
    cipher = Cipher(secret_key)
    encrypted_api_key = cipher.encrypt(SecretStr("plaintext-api-key"))
    assert encrypted_api_key is not None

    # Install a cipher-enabled config on the test app for this test.
    install_test_context(
        client.app,
        Config(
            static_files_path=None,
            session_api_keys=[],
            secret_key=SecretStr(secret_key),
        ),
    )

    mock_conversation = MagicMock()
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.get_conversation.return_value = mock_conversation

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/switch_llm",
            json={
                "llm": {
                    "model": "openai/gpt-4o",
                    "api_key": encrypted_api_key,
                    "usage_id": "caller-supplied-id",
                }
            },
        )

        assert response.status_code == 200
        forwarded_llm = mock_conversation.switch_llm.call_args.args[0]
        assert isinstance(forwarded_llm, LLM)
        assert isinstance(forwarded_llm.api_key, SecretStr)
        assert forwarded_llm.api_key.get_secret_value() == "plaintext-api-key"
    finally:
        client.app.dependency_overrides.clear()


def test_switch_conversation_llm_plaintext_with_cipher_passes_through(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """A plaintext api_key must pass through untouched even when the server
    has a cipher configured (no Fernet prefix → no decrypt attempted).
    Regression guard for #3164: backward-compat for app-servers that supply
    plaintext keys.
    """
    from base64 import urlsafe_b64encode

    secret_key = urlsafe_b64encode(b"a" * 32).decode("ascii")
    install_test_context(
        client.app,
        Config(
            static_files_path=None,
            session_api_keys=[],
            secret_key=SecretStr(secret_key),
        ),
    )

    mock_conversation = MagicMock()
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.get_conversation.return_value = mock_conversation

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/switch_llm",
            json={
                "llm": {
                    "model": "openai/gpt-4o",
                    "api_key": "sk-plaintext",
                    "usage_id": "caller-supplied-id",
                }
            },
        )

        assert response.status_code == 200
        forwarded_llm = mock_conversation.switch_llm.call_args.args[0]
        assert isinstance(forwarded_llm.api_key, SecretStr)
        assert forwarded_llm.api_key.get_secret_value() == "sk-plaintext"
    finally:
        client.app.dependency_overrides.clear()


def test_switch_conversation_llm_acp_agent_returns_400(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """A refused switch_llm (an ACP conversation, #4158) is a 400, not a 500."""
    mock_conversation = MagicMock()
    mock_conversation.switch_llm.side_effect = ValueError(
        "switch_llm and switch_profile are not supported for ACP conversations; "
        "use switch_acp_model instead."
    )
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.get_conversation.return_value = mock_conversation

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/switch_llm",
            json={
                "llm": {
                    "model": "openai/gpt-4o",
                    "api_key": "sk-test",
                    "usage_id": "x",
                }
            },
        )

        assert response.status_code == 400
        assert "switch_acp_model" in response.json()["detail"]
    finally:
        client.app.dependency_overrides.clear()


def test_switch_conversation_llm_not_found(
    client, mock_conversation_service, sample_conversation_id
):
    """The /switch_llm endpoint returns 404 when the conversation is missing."""
    mock_conversation_service.get_event_service.return_value = None

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/switch_llm",
            json={
                "llm": {
                    "model": "openai/gpt-4o",
                    "api_key": "sk-test",
                    "usage_id": "x",
                }
            },
        )

        assert response.status_code == 404
    finally:
        client.app.dependency_overrides.clear()


def test_switch_conversation_reasoning_effort_success(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    mock_conversation_service.get_event_service.return_value = mock_event_service
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/switch_reasoning_effort",
            json={"effort": "low"},
        )

        assert response.status_code == 200
        mock_event_service.switch_reasoning_effort.assert_awaited_once_with("low")
    finally:
        client.app.dependency_overrides.clear()


def test_switch_conversation_reasoning_effort_allows_null_default(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    mock_conversation_service.get_event_service.return_value = mock_event_service
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/switch_reasoning_effort",
            json={"effort": None},
        )

        assert response.status_code == 200
        mock_event_service.switch_reasoning_effort.assert_awaited_once_with(None)
    finally:
        client.app.dependency_overrides.clear()


def test_switch_conversation_reasoning_effort_invalid_returns_400(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    mock_event_service.switch_reasoning_effort.side_effect = ValueError(
        "The current model does not support configurable reasoning effort."
    )
    mock_conversation_service.get_event_service.return_value = mock_event_service
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/switch_reasoning_effort",
            json={"effort": "low"},
        )

        assert response.status_code == 400
        assert "does not support" in response.json()["detail"]
    finally:
        client.app.dependency_overrides.clear()


def test_switch_conversation_reasoning_effort_not_found(
    client, mock_conversation_service, sample_conversation_id
):
    mock_conversation_service.get_event_service.return_value = None
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/switch_reasoning_effort",
            json={"effort": "low"},
        )

        assert response.status_code == 404
    finally:
        client.app.dependency_overrides.clear()


def test_switch_conversation_llm_resolves_provider_connection(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """A provider_connection_id is resolved into the connection's api_key /
    base_url before the LLM is installed — regression for OpenHands/OpenHands#17206
    (switching to a linked OpenRouter profile lost credentials)."""
    # The server's own connection store; its profile store resolves from it.
    client_context(client).stores.provider_connections.create(
        _provider_connection("or-conn", api_key="or-secret", base_url=None),
        cipher=None,
    )

    mock_conversation = MagicMock()
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.get_conversation.return_value = mock_conversation
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/switch_llm",
            json={
                "llm": {
                    "model": "openrouter/z-ai/glm-5.3-flash",
                    "provider_connection_id": "or-conn",
                    "usage_id": "caller-supplied-id",
                }
            },
        )

        assert response.status_code == 200
        mock_conversation.switch_llm.assert_called_once()
        forwarded = mock_conversation.switch_llm.call_args.args[0]
        assert isinstance(forwarded, LLM)
        assert forwarded.provider_connection_id == "or-conn"
        assert isinstance(forwarded.api_key, SecretStr)
        assert forwarded.api_key.get_secret_value() == "or-secret"
    finally:
        client.app.dependency_overrides.clear()


def test_switch_conversation_llm_resolves_encrypted_provider_connection(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """Encrypted-at-rest provider credentials are decrypted with the server's
    cipher before the LLM is installed."""
    from base64 import urlsafe_b64encode

    from openhands.sdk.utils.cipher import Cipher

    secret_key = urlsafe_b64encode(b"a" * 32).decode("ascii")
    cipher = Cipher(secret_key)
    context = install_test_context(
        client.app,
        Config(
            static_files_path=None,
            session_api_keys=[],
            secret_key=SecretStr(secret_key),
        ),
    )

    # The server's own connection store; its profile store resolves from it.
    context.stores.provider_connections.create(
        _provider_connection(
            "or-conn",
            api_key="plaintext-or-secret",
            base_url="https://openrouter.ai/api/v1",
        ),
        cipher=cipher,
    )

    mock_conversation = MagicMock()
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.get_conversation.return_value = mock_conversation
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/switch_llm",
            json={
                "llm": {
                    "model": "openrouter/z-ai/glm-5.3-flash",
                    "provider_connection_id": "or-conn",
                    "usage_id": "caller-supplied-id",
                }
            },
        )

        assert response.status_code == 200
        forwarded = mock_conversation.switch_llm.call_args.args[0]
        assert isinstance(forwarded.api_key, SecretStr)
        assert forwarded.api_key.get_secret_value() == "plaintext-or-secret"
        assert forwarded.base_url == "https://openrouter.ai/api/v1"
    finally:
        client.app.dependency_overrides.clear()


def test_switch_conversation_llm_inline_key_without_provider_connection(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """An inline api_key with no provider_connection_id is applied unchanged
    (byte-identical old path)."""
    mock_conversation = MagicMock()
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.get_conversation.return_value = mock_conversation
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/switch_llm",
            json={
                "llm": {
                    "model": "openai/gpt-4o",
                    "api_key": "sk-test",
                    "usage_id": "caller-supplied-id",
                }
            },
        )

        assert response.status_code == 200
        forwarded = mock_conversation.switch_llm.call_args.args[0]
        assert forwarded.api_key.get_secret_value() == "sk-test"
        assert forwarded.provider_connection_id is None
    finally:
        client.app.dependency_overrides.clear()


def test_switch_conversation_llm_missing_provider_connection_rejects_before_switch(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    """A dangling provider_connection_id (and no inline key) surfaces 422 before
    the working LLM is replaced."""
    # The server's connection store is empty: nothing named ``ghost-conn``.
    mock_conversation = MagicMock()
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.get_conversation.return_value = mock_conversation
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/switch_llm",
            json={
                "llm": {
                    "model": "openrouter/z-ai/glm-5.3-flash",
                    "provider_connection_id": "ghost-conn",
                    "usage_id": "caller-supplied-id",
                }
            },
        )

        assert response.status_code == 422
        assert "ghost-conn" in response.json()["detail"]
        mock_conversation.switch_llm.assert_not_called()
    finally:
        client.app.dependency_overrides.clear()


# --- model_router endpoint tests ---


def _server_test_router() -> MultimodalRouter:
    return MultimodalRouter(
        llms_for_routing={
            MultimodalRouter.PRIMARY_MODEL_KEY: LLM(model="primary-model"),
            MultimodalRouter.SECONDARY_MODEL_KEY: LLM(model="secondary-model"),
        }
    ).with_manual_route(MultimodalRouter.SECONDARY_MODEL_KEY)


def test_get_conversation_model_router_status(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    mock_conversation = MagicMock()
    mock_conversation.agent = Agent(llm=_server_test_router(), tools=[])
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.get_conversation.return_value = mock_conversation
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.get(
            f"/api/conversations/{sample_conversation_id}/model_router"
        )

        assert response.status_code == 200
        assert response.json() == {
            "enabled": True,
            "selection": {
                "mode": "manual",
                "manual_route_name": "secondary",
            },
            "last_route_name": None,
            "routes": [
                {"name": "primary", "model": "primary-model", "label": "primary"},
                {"name": "secondary", "model": "secondary-model", "label": "secondary"},
            ],
        }
    finally:
        client.app.dependency_overrides.clear()


def test_update_conversation_model_router_manual_selection(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    mock_conversation = MagicMock()
    mock_conversation.agent = Agent(llm=_server_test_router(), tools=[])
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.get_conversation.return_value = mock_conversation
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.patch(
            f"/api/conversations/{sample_conversation_id}/model_router",
            json={
                "selection": {
                    "mode": "manual",
                    "manual_route_name": "primary",
                }
            },
        )

        assert response.status_code == 200
        mock_conversation.update_model_router_selection.assert_called_once()
        selection = mock_conversation.update_model_router_selection.call_args.args[0]
        assert selection.mode == "manual"
        assert selection.manual_route_name == "primary"
    finally:
        client.app.dependency_overrides.clear()


def test_update_conversation_model_router_auto_selection(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    mock_conversation = MagicMock()
    mock_conversation.agent = Agent(llm=_server_test_router(), tools=[])
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.get_conversation.return_value = mock_conversation
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.patch(
            f"/api/conversations/{sample_conversation_id}/model_router",
            json={"selection": {"mode": "auto"}},
        )

        assert response.status_code == 200
        mock_conversation.update_model_router_selection.assert_called_once()
        selection = mock_conversation.update_model_router_selection.call_args.args[0]
        assert selection.mode == "auto"
        assert selection.manual_route_name is None
    finally:
        client.app.dependency_overrides.clear()


def test_add_conversation_model_router_route(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    mock_conversation = MagicMock()
    mock_conversation.agent = Agent(
        llm=_server_test_router().with_route("reviewer", LLM(model="reviewer-model")),
        tools=[],
    )
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.get_conversation.return_value = mock_conversation
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/model_router/routes",
            json={"profile_name": "reviewer-profile", "route_name": "reviewer"},
        )

        assert response.status_code == 200
        mock_event_service.add_model_router_route.assert_awaited_once()
        assert mock_event_service.add_model_router_route.call_args.args == (
            "reviewer-profile",
        )
        assert mock_event_service.add_model_router_route.call_args.kwargs == {
            "route_name": "reviewer",
            "base_route_name": "default",
        }
        assert response.json()["routes"][-1] == {
            "name": "reviewer",
            "model": "reviewer-model",
            "label": "reviewer",
        }
    finally:
        client.app.dependency_overrides.clear()


def test_add_conversation_model_router_route_defaults_route_name(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    mock_conversation = MagicMock()
    mock_conversation.agent = Agent(
        llm=_server_test_router().with_route(
            "reviewer-profile", LLM(model="reviewer-model")
        ),
        tools=[],
    )
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.get_conversation.return_value = mock_conversation
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/model_router/routes",
            json={"profile_name": "reviewer-profile"},
        )

        assert response.status_code == 200
        assert mock_event_service.add_model_router_route.call_args.args == (
            "reviewer-profile",
        )
        assert (
            mock_event_service.add_model_router_route.call_args.kwargs["route_name"]
            == "reviewer-profile"
        )
    finally:
        client.app.dependency_overrides.clear()


def test_add_conversation_model_router_route_not_found(
    client, mock_conversation_service, sample_conversation_id
):
    mock_conversation_service.get_event_service.return_value = None
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/model_router/routes",
            json={"profile_name": "reviewer-profile", "route_name": "reviewer"},
        )

        assert response.status_code == 404
    finally:
        client.app.dependency_overrides.clear()


def test_add_conversation_model_router_route_missing_profile(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.add_model_router_route.side_effect = FileNotFoundError()
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/model_router/routes",
            json={"profile_name": "missing"},
        )

        assert response.status_code == 404
        assert "Profile 'missing' not found" in response.json()["detail"]
    finally:
        client.app.dependency_overrides.clear()


def test_add_conversation_model_router_route_invalid(
    client, mock_conversation_service, mock_event_service, sample_conversation_id
):
    mock_conversation_service.get_event_service.return_value = mock_event_service
    mock_event_service.add_model_router_route.side_effect = ValueError(
        "Model router route already exists: reviewer"
    )
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/model_router/routes",
            json={"profile_name": "reviewer-profile", "route_name": "reviewer"},
        )

        assert response.status_code == 400
        assert "already exists" in response.json()["detail"]
    finally:
        client.app.dependency_overrides.clear()


def _provider_connection(connection_id: str, *, api_key: str, base_url: str | None):
    from openhands.sdk.llm.provider_connection_store import ProviderConnection

    now = int(time.time())
    return ProviderConnection(
        id=connection_id,
        display_name=connection_id,
        provider="custom",
        api_key=SecretStr(api_key),
        base_url=base_url,
        created_at=now,
        updated_at=now,
    )


def test_fork_conversation_success(
    client, mock_conversation_service, sample_conversation_info, sample_conversation_id
):
    """Test fork endpoint returns 201 with forked conversation info."""
    mock_conversation_service.fork_conversation.return_value = sample_conversation_info

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/fork",
            json={"title": "Forked", "reset_metrics": True},
        )

        assert response.status_code == 201
        data = response.json()
        assert data["id"] == str(sample_conversation_info.id)
        mock_conversation_service.fork_conversation.assert_called_once()
    finally:
        client.app.dependency_overrides.clear()


def test_fork_conversation_not_found(
    client, mock_conversation_service, sample_conversation_id
):
    """Test fork returns 404 when source conversation doesn't exist."""
    mock_conversation_service.fork_conversation.return_value = None

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/fork",
            json={},
        )

        assert response.status_code == 404
    finally:
        client.app.dependency_overrides.clear()


def test_fork_conversation_duplicate_id_returns_409(
    client, mock_conversation_service, sample_conversation_id
):
    """Test fork returns 409 when the requested fork ID already exists."""
    mock_conversation_service.fork_conversation.side_effect = ValueError(
        f"Conversation with id {sample_conversation_id} already exists"
    )

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/fork",
            json={"id": str(sample_conversation_id)},
        )

        assert response.status_code == 409
    finally:
        client.app.dependency_overrides.clear()


def test_fork_conversation_from_event_id_passed_through(
    client, mock_conversation_service, sample_conversation_info, sample_conversation_id
):
    """fork with from_event_id forwards the branch point to the service."""
    mock_conversation_service.fork_conversation.return_value = sample_conversation_info

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/fork",
            json={"from_event_id": "evt-123"},
        )

        assert response.status_code == 201
        _, kwargs = mock_conversation_service.fork_conversation.call_args
        assert kwargs["from_event_id"] == "evt-123"
    finally:
        client.app.dependency_overrides.clear()


def test_fork_conversation_unknown_from_event_id_returns_404(
    client, mock_conversation_service, sample_conversation_id
):
    """fork with an unknown from_event_id surfaces as a 404."""
    mock_conversation_service.fork_conversation.side_effect = ValueError(
        "Unknown from_event_id: evt-missing"
    )

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/fork",
            json={"from_event_id": "evt-missing"},
        )

        assert response.status_code == 404
    finally:
        client.app.dependency_overrides.clear()


def test_navigate_conversation_success(
    client, mock_conversation_service, sample_conversation_info, sample_conversation_id
):
    """navigate returns the updated conversation info and forwards event_id."""
    mock_conversation_service.navigate_conversation.return_value = (
        sample_conversation_info
    )

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/navigate",
            json={"event_id": "evt-42"},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["id"] == str(sample_conversation_info.id)
        _, kwargs = mock_conversation_service.navigate_conversation.call_args
        assert kwargs["event_id"] == "evt-42"
    finally:
        client.app.dependency_overrides.clear()


def test_ask_agent_unknown_conversation_returns_404(
    client, mock_conversation_service, sample_conversation_id
):
    """ask_agent returns 404, not 500, when the conversation does not exist."""
    mock_conversation_service.ask_agent.return_value = None

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/ask_agent",
            json={"question": "hi"},
        )

        assert response.status_code == 404
        assert response.json()["detail"] == "Conversation not found"
    finally:
        client.app.dependency_overrides.clear()


@pytest.mark.parametrize("failure_mode", ["missing_conversation", "unknown_event"])
def test_navigate_conversation_returns_404(
    client, mock_conversation_service, sample_conversation_id, failure_mode
):
    """navigate returns 404 for a missing conversation or an unknown event."""
    if failure_mode == "missing_conversation":
        mock_conversation_service.navigate_conversation.return_value = None
    else:
        mock_conversation_service.navigate_conversation.side_effect = ValueError(
            "Unknown event_id: evt-missing"
        )

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(
            f"/api/conversations/{sample_conversation_id}/navigate",
            json={"event_id": "evt-42"},
        )

        assert response.status_code == 404
    finally:
        client.app.dependency_overrides.clear()


def test_start_conversation_client_tool_registration_error_returns_422(
    client, mock_conversation_service
):
    """Client tool registration input errors yield 422, not 500."""
    from openhands.sdk.tool.client_tool import ClientToolRegistrationError

    mock_conversation_service.start_conversation.side_effect = (
        ClientToolRegistrationError(
            "Client tool name 'terminal' collides with an existing non-client tool."
        )
    )

    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    request = StartConversationRequest(
        agent=Agent(
            llm=LLM(model="gpt-4o", api_key=SecretStr("test-key"), usage_id="t"),
            tools=[],
        ),
        workspace=LocalWorkspace(working_dir="/tmp/test"),
    )

    try:
        response = client.post(
            "/api/conversations",
            json=request.model_dump(mode="json"),
        )

        assert response.status_code == 422
        assert "collides with an existing non-client tool" in response.json()["detail"]
    finally:
        client.app.dependency_overrides.clear()


def test_start_conversation_unavailable_agent_tool_returns_422(
    client, mock_conversation_service
):
    """An agent tool whose module the server cannot import yields 422, not 500."""
    from openhands.agent_server.exceptions import UnavailableAgentTool

    mock_conversation_service.start_conversation.side_effect = UnavailableAgentTool(
        "The agent uses tools whose modules the agent server cannot import: "
        "'qa_ghost_tool' (qa_ghost: No module named 'qa_ghost')"
    )
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )
    request = StartConversationRequest(
        agent=Agent(
            llm=LLM(model="gpt-4o", api_key=SecretStr("test-key"), usage_id="t"),
            tools=[],
        ),
        workspace=LocalWorkspace(working_dir="/tmp/test"),
    )

    try:
        response = client.post(
            "/api/conversations", json=request.model_dump(mode="json")
        )

        assert response.status_code == 422
        assert "'qa_ghost_tool'" in response.json()["detail"]
    finally:
        client.app.dependency_overrides.clear()


@pytest.mark.parametrize("method,suffix", [("get", ""), ("post", "/reprovision")])
def test_runtime_requires_existing_conversation(
    client, mock_conversation_service, method, suffix
):
    mock_conversation_service.get_conversation.return_value = None
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )
    response = client.request(method, f"/api/conversations/{uuid4()}/runtime{suffix}")
    assert response.status_code == 404


def test_start_conversation_on_archived_id_returns_conflict(
    client, mock_conversation_service
):
    """Archived start/resume is a 409, matching the Docker runtime.

    Previously the archived record was re-composed into a 200 response for a
    conversation that was never started.
    """
    from openhands.agent_server.conversation_service import ConversationArchivedError

    mock_conversation_service.start_conversation.side_effect = (
        ConversationArchivedError(
            "Conversation is archived; unarchive it before using its runtime"
        )
    )
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    request = StartConversationRequest(
        agent=Agent(
            llm=LLM(model="gpt-4o", api_key=SecretStr("test-key"), usage_id="t"),
            tools=[],
        ),
        workspace=LocalWorkspace(working_dir="/tmp/test"),
        conversation_id=uuid4(),
    )

    try:
        response = client.post(
            "/api/conversations",
            json=request.model_dump(mode="json"),
        )

        assert response.status_code == 409
        assert "archived" in response.json()["detail"]
    finally:
        client.app.dependency_overrides.clear()


def test_condense_conversation_without_condenser_returns_409(
    client, mock_conversation_service, sample_conversation_id
):
    """condense answers 409 with the cause when the agent cannot condense."""
    mock_conversation_service.condense.side_effect = CondensationUnavailable(
        "Cannot condense conversation: No condenser configured"
    )
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )

    try:
        response = client.post(f"/api/conversations/{sample_conversation_id}/condense")

        assert response.status_code == 409
        assert response.json()["detail"] == (
            "Cannot condense conversation: No condenser configured"
        )
    finally:
        client.app.dependency_overrides.clear()


def test_unload_conversations(client, mock_conversation_service):
    mock_conversation_service.unload_conversations.return_value = (2, 1)
    client.app.dependency_overrides[get_conversation_service] = lambda: (
        mock_conversation_service
    )
    try:
        response = client.post("/api/conversations/unload", json={"timeout_seconds": 7})
        assert response.status_code == 200
        assert response.json() == {"unloaded": 2, "trajectories_pending": 1}
        mock_conversation_service.unload_conversations.assert_awaited_once_with(7.0)
        assert (
            client.post(
                "/api/conversations/unload", json={"timeout_seconds": 0}
            ).status_code
            == 422
        )
    finally:
        client.app.dependency_overrides.clear()
