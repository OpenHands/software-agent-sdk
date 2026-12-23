"""Tests for parent/child conversation relationships."""

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from openhands.agent_server import project_service
from openhands.agent_server.api import add_domain_error_handler
from openhands.agent_server.config import Config
from openhands.agent_server.conversation_router import conversation_router
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.dependencies import get_conversation_service
from openhands.agent_server.event_service import EventService, RunSlot
from openhands.agent_server.exceptions import (
    ConversationRunLimitExceeded,
    InvalidParentConversation,
)
from openhands.agent_server.message_sender import SenderError
from openhands.agent_server.models import (
    ConversationInfo,
    SendMessageRequest,
    StartChildConversationRequest,
    StartChildConversationResponse,
    StartConversationRequest,
)
from openhands.agent_server.persistence import (
    PersistedProjects,
    ProjectItem,
    ServerStores,
)
from openhands.agent_server.project_service import ProjectService
from openhands.sdk import LLM, Agent, Message, TextContent
from openhands.sdk.agent.base import (
    PROJECT_COORDINATOR_PROMPT,
    PROJECT_WORKER_PROMPT,
    AgentBase,
)
from openhands.sdk.conversation.secret_registry import SecretRegistry
from openhands.sdk.conversation.state import (
    ConversationExecutionStatus,
    ConversationState,
)
from openhands.sdk.conversation.types import SYSTEM_SENDER
from openhands.sdk.errors import Conflict
from openhands.sdk.event import MessageEvent
from openhands.sdk.git.exceptions import GitCommandError
from openhands.sdk.git.utils import run_git_command
from openhands.sdk.secret import StaticSecret
from openhands.sdk.security.confirmation_policy import AlwaysConfirm
from openhands.sdk.security.llm_analyzer import LLMSecurityAnalyzer
from openhands.sdk.tool.spec import Tool
from openhands.sdk.workspace import LocalWorkspace


pytestmark = pytest.mark.projects_on


_PROJECT = "0123456789abcdef0123456789abcdef"


def _start_request(
    workspace_dir: Path,
    parent_conversation_id: UUID | None = None,
    conversation_id: UUID | None = None,
) -> StartConversationRequest:
    return StartConversationRequest(
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        parent_conversation_id=parent_conversation_id,
        conversation_id=conversation_id,
    )


@pytest.fixture
def workspace_dir(tmp_path) -> Path:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    return workspace


@pytest.mark.asyncio
async def test_start_conversation_records_parent(tmp_path, workspace_dir):
    async with ConversationService(
        conversations_dir=tmp_path / "conversations"
    ) as service:
        parent_info, _ = await service.start_conversation(_start_request(workspace_dir))
        child_info, is_new = await service.start_conversation(
            _start_request(workspace_dir, parent_conversation_id=parent_info.id)
        )

        assert is_new
        assert child_info.parent_conversation_id == parent_info.id
        assert child_info.sub_conversation_ids == []


@pytest.mark.asyncio
async def test_parent_lists_children_and_children_report_parent(
    tmp_path, workspace_dir
):
    async with ConversationService(
        conversations_dir=tmp_path / "conversations"
    ) as service:
        parent_info, _ = await service.start_conversation(_start_request(workspace_dir))
        child_a, _ = await service.start_conversation(
            _start_request(workspace_dir, parent_conversation_id=parent_info.id)
        )
        child_b, _ = await service.start_conversation(
            _start_request(workspace_dir, parent_conversation_id=parent_info.id)
        )

        parent = await service.get_conversation(parent_info.id)
        assert parent is not None
        assert sorted(parent.sub_conversation_ids, key=str) == sorted(
            [child_a.id, child_b.id], key=str
        )
        assert parent.parent_conversation_id is None

        for child_id in (child_a.id, child_b.id):
            child = await service.get_conversation(child_id)
            assert child is not None
            assert child.parent_conversation_id == parent_info.id


@pytest.mark.asyncio
async def test_relationship_survives_service_reload(tmp_path, workspace_dir):
    conversations_dir = tmp_path / "conversations"
    async with ConversationService(conversations_dir=conversations_dir) as service:
        parent_info, _ = await service.start_conversation(_start_request(workspace_dir))
        child_info, _ = await service.start_conversation(
            _start_request(workspace_dir, parent_conversation_id=parent_info.id)
        )

    # Fresh service over the same directory exercises _load_catalog_sync.
    async with ConversationService(conversations_dir=conversations_dir) as service:
        parent = await service.get_conversation(parent_info.id)
        child = await service.get_conversation(child_info.id)
        assert parent is not None and child is not None
        assert child.parent_conversation_id == parent_info.id
        assert parent.sub_conversation_ids == [child_info.id]


@pytest.mark.asyncio
async def test_unknown_parent_is_rejected(tmp_path, workspace_dir):
    missing_parent_id = uuid4()
    async with ConversationService(
        conversations_dir=tmp_path / "conversations"
    ) as service:
        with pytest.raises(InvalidParentConversation, match=str(missing_parent_id)):
            await service.start_conversation(
                _start_request(workspace_dir, parent_conversation_id=missing_parent_id)
            )


@pytest.mark.asyncio
async def test_self_parent_is_rejected(tmp_path, workspace_dir):
    conversation_id = uuid4()
    async with ConversationService(
        conversations_dir=tmp_path / "conversations"
    ) as service:
        with pytest.raises(InvalidParentConversation, match="its own parent"):
            await service.start_conversation(
                _start_request(
                    workspace_dir,
                    parent_conversation_id=conversation_id,
                    conversation_id=conversation_id,
                )
            )


@pytest.mark.asyncio
async def test_cross_workspace_parent_is_rejected(tmp_path):
    workspace_a = tmp_path / "workspace-a"
    workspace_a.mkdir()
    workspace_b = tmp_path / "workspace-b"
    workspace_b.mkdir()
    async with ConversationService(
        conversations_dir=tmp_path / "conversations"
    ) as service:
        parent_info, _ = await service.start_conversation(_start_request(workspace_a))
        with pytest.raises(InvalidParentConversation, match="different workspace"):
            await service.start_conversation(
                _start_request(workspace_b, parent_conversation_id=parent_info.id)
            )


@pytest.mark.asyncio
async def test_delete_parent_orphans_children(tmp_path, workspace_dir):
    async with ConversationService(
        conversations_dir=tmp_path / "conversations"
    ) as service:
        parent_info, _ = await service.start_conversation(_start_request(workspace_dir))
        child_a, _ = await service.start_conversation(
            _start_request(workspace_dir, parent_conversation_id=parent_info.id)
        )
        child_b, _ = await service.start_conversation(
            _start_request(workspace_dir, parent_conversation_id=parent_info.id)
        )

        assert await service.delete_conversation(parent_info.id)

        # Children survive as top-level conversations; the pointer dangles.
        for child_id in (child_a.id, child_b.id):
            child = await service.get_conversation(child_id)
            assert child is not None
            assert child.parent_conversation_id == parent_info.id


@pytest.mark.asyncio
async def test_delete_child_shrinks_parent_children(tmp_path, workspace_dir):
    async with ConversationService(
        conversations_dir=tmp_path / "conversations"
    ) as service:
        parent_info, _ = await service.start_conversation(_start_request(workspace_dir))
        child_a, _ = await service.start_conversation(
            _start_request(workspace_dir, parent_conversation_id=parent_info.id)
        )
        child_b, _ = await service.start_conversation(
            _start_request(workspace_dir, parent_conversation_id=parent_info.id)
        )

        assert await service.delete_conversation(child_a.id)

        parent = await service.get_conversation(parent_info.id)
        assert parent is not None
        assert parent.sub_conversation_ids == [child_b.id]


@pytest.mark.asyncio
async def test_search_conversations_include_children(tmp_path, workspace_dir):
    async with ConversationService(
        conversations_dir=tmp_path / "conversations"
    ) as service:
        parent_info, _ = await service.start_conversation(_start_request(workspace_dir))
        child_info, _ = await service.start_conversation(
            _start_request(workspace_dir, parent_conversation_id=parent_info.id)
        )

        page = await service.search_conversations()
        by_id = {info.id: info for info in page.items}
        assert by_id[parent_info.id].sub_conversation_ids == [child_info.id]
        assert by_id[child_info.id].parent_conversation_id == parent_info.id


@pytest.mark.asyncio
async def test_top_level_conversation_has_no_relationships(tmp_path, workspace_dir):
    async with ConversationService(
        conversations_dir=tmp_path / "conversations"
    ) as service:
        info, _ = await service.start_conversation(_start_request(workspace_dir))
        assert info.parent_conversation_id is None
        assert info.sub_conversation_ids == []


def test_router_maps_invalid_parent_to_422(tmp_path):
    app = FastAPI()
    add_domain_error_handler(app)
    app.include_router(conversation_router, prefix="/api")
    service = AsyncMock(spec=ConversationService)
    service.start_conversation.side_effect = InvalidParentConversation(
        f"Parent conversation {uuid4()} not found"
    )
    app.dependency_overrides[get_conversation_service] = lambda: service
    client = TestClient(app)

    payload = _start_request(tmp_path, parent_conversation_id=uuid4()).model_dump(
        mode="json", exclude_defaults=False
    )
    response = client.post("/api/conversations", json=payload)

    assert response.status_code == 422
    assert "not found" in response.json()["detail"]


# ---------------------------------------------------------------------------
# Server-side child launches (start_child_conversation)
# ---------------------------------------------------------------------------


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir()
    (repo_dir / "README.md").write_text("# test repo\n")
    run_git_command(["git", "init", "-b", "main"], repo_dir)
    run_git_command(["git", "add", "README.md"], repo_dir)
    run_git_command(
        [
            "git",
            "-c",
            "user.name=OpenHands Test",
            "-c",
            "user.email=openhands@example.com",
            "commit",
            "-m",
            "init",
        ],
        repo_dir,
    )


def _event_service_factory(services: dict[UUID, Any]):
    """Stand in for EventService so no agent loop (and no LLM call) runs."""

    def factory(**kwargs):
        stored = kwargs["stored"]
        agent = cast(AgentBase, kwargs.get("agent"))
        event_service = AsyncMock(spec=EventService)
        event_service.stored = stored
        event_service.get_conversation.return_value = SimpleNamespace(
            agent=agent, max_budget_per_run=kwargs.get("initial_max_budget_per_run")
        )
        event_service.get_state.return_value = ConversationState(
            id=stored.id,
            agent=agent,
            workspace=stored.workspace,
            execution_status=ConversationExecutionStatus.IDLE,
            confirmation_policy=kwargs["initial_confirmation_policy"],
            security_analyzer=kwargs["initial_security_analyzer"],
            secret_registry=SecretRegistry(secret_sources=kwargs["secrets"]),
        )
        services[stored.id] = event_service
        return event_service

    return factory


@dataclass
class _ChildLaunch:
    parent_id: UUID
    result: StartChildConversationResponse | None
    parent: ConversationInfo | None
    child: ConversationInfo | None
    services: dict[UUID, Any]
    worktree_root: Path


async def _launch_child(
    tmp_path: Path,
    workspace_dir: Path,
    request: StartChildConversationRequest,
    *,
    parent_tags: dict[str, str] | None = None,
    project: ProjectItem | None = None,
    grandchild: bool = False,
    mutate_parent: Callable[[ConversationState], None] | None = None,
    **parent_overrides: Any,
) -> _ChildLaunch:
    """Start a parent in *workspace_dir*, then launch a child from it.

    A parent with a ``project`` tag is made that project's coordinator
    (``project``, or a plain record), the one member that starts others.
    With ``grandchild``, the launched child in turn starts a child.
    """
    services: dict[UUID, Any] = {}
    worktree_root = tmp_path / "conversation-worktrees"
    parent_request = _start_request(workspace_dir).model_copy(
        # Project keys on a conversation outside a project are ordinary tags.
        update={
            "tags": parent_tags
            or {"source": "test", "resolved": "user", "turn": "asking"},
            **parent_overrides,
        }
    )
    with patch(
        "openhands.agent_server.conversation_service.EventService",
        side_effect=_event_service_factory(services),
    ):
        async with ConversationService(
            conversations_dir=tmp_path / "conversations",
            conversation_worktree_root=worktree_root,
            stores=ServerStores.from_config(Config()),
        ) as service:
            parent_info, _ = await service.start_conversation(parent_request)
            project_hex = (parent_tags or {}).get("project")
            if project_hex is not None:
                record = project or ProjectItem(id=UUID(hex=project_hex), name="P")
                assert service.stores is not None
                service.stores.projects.save(
                    PersistedProjects(
                        projects=[
                            record.model_copy(
                                update={"coordinator_conversation_id": parent_info.id}
                            )
                        ]
                    )
                )
            parent_service = services[parent_info.id]
            parent_service.stored = parent_service.stored.model_copy(
                update={"title": "Coordinator"}
            )
            if mutate_parent is not None:
                mutate_parent(await parent_service.get_state())
            result = await service.start_child_conversation(parent_info.id, request)
            if grandchild and result is not None:
                result = await service.start_child_conversation(
                    result.conversation_id, request
                )
            parent = await service.get_conversation(parent_info.id)
            child = (
                await service.get_conversation(result.conversation_id)
                if result
                else None
            )
    return _ChildLaunch(
        parent_id=parent_info.id,
        result=result,
        parent=parent,
        child=child,
        services=services,
        worktree_root=worktree_root,
    )


@pytest.mark.asyncio
async def test_start_child_conversation_links_child_to_parent(tmp_path, workspace_dir):
    request = StartChildConversationRequest(task="Write the docs")

    launch = await _launch_child(tmp_path, workspace_dir, request)

    assert launch.result is not None
    assert launch.result.parent_conversation_id == launch.parent_id
    assert launch.parent is not None
    assert launch.parent.sub_conversation_ids == [launch.result.conversation_id]
    assert launch.child is not None
    assert launch.child.parent_conversation_id == launch.parent_id


@pytest.mark.asyncio
async def test_start_child_conversation_delivers_task_as_first_message(
    tmp_path, workspace_dir
):
    """The task is the parent's message, so it carries the parent as sender:
    it does not read as the user's own (it closes no user question)."""
    request = StartChildConversationRequest(task="Write the docs")

    launch = await _launch_child(tmp_path, workspace_dir, request)

    assert launch.result is not None
    child_service = launch.services[launch.result.conversation_id]
    child_service.send_message.assert_awaited_once_with(
        Message(role="user", content=[TextContent(text="Write the docs")]),
        False,
        sender=f"conversation:{launch.parent_id.hex}",
    )
    # The run is admitted with the slot acquired before the child was persisted.
    child_service.run.assert_awaited_once()
    assert child_service.run.await_args is not None
    assert isinstance(child_service.run.await_args.kwargs["run_slot"], RunSlot)


def _child_agent(launch: _ChildLaunch) -> Any:
    assert launch.result is not None
    return launch.services[launch.result.conversation_id].get_conversation().agent


def _first_message(launch: _ChildLaunch) -> list[str]:
    assert launch.result is not None
    child_service = launch.services[launch.result.conversation_id]
    return [c.text for c in child_service.send_message.await_args.args[0].content]


@pytest.mark.asyncio
async def test_child_outside_projects_gets_no_project_guidance(tmp_path, workspace_dir):
    request = StartChildConversationRequest(task="Write the docs")

    launch = await _launch_child(tmp_path, workspace_dir, request)

    assert _child_agent(launch).system_prompt_filename == "system_prompt.j2"


@pytest.mark.asyncio
async def test_start_child_conversation_inherits_parent_configuration(
    tmp_path, workspace_dir
):
    request = StartChildConversationRequest(task="Write the docs", title="Docs")

    launch = await _launch_child(tmp_path, workspace_dir, request)

    assert launch.result is not None
    child_stored = launch.services[launch.result.conversation_id].stored
    # Outside a project these are the client's own tags: the child keeps all.
    assert child_stored.tags == {"source": "test", "resolved": "user", "turn": "asking"}
    assert child_stored.title == "Docs"
    assert launch.result.title == "Docs"


@pytest.mark.asyncio
async def test_start_child_conversation_inherits_parent_state_config(
    tmp_path, workspace_dir
):
    """Policy, analyzer and secrets live in base_state.json, not meta.json."""
    request = StartChildConversationRequest(task="Write the docs")

    launch = await _launch_child(
        tmp_path,
        workspace_dir,
        request,
        confirmation_policy=AlwaysConfirm(),
        security_analyzer=LLMSecurityAnalyzer(),
        secrets={"TOKEN": StaticSecret(value=SecretStr("shh"))},
    )

    assert launch.result is not None
    parent_state = await launch.services[launch.parent_id].get_state()
    child_state = await launch.services[launch.result.conversation_id].get_state()
    assert isinstance(child_state.confirmation_policy, AlwaysConfirm)
    assert isinstance(child_state.security_analyzer, LLMSecurityAnalyzer)
    assert child_state.security_analyzer is not parent_state.security_analyzer
    token = child_state.secret_registry.secret_sources["TOKEN"]
    assert token.get_value() == "shh"
    assert token is not parent_state.secret_registry.secret_sources["TOKEN"]


def _launch_child_like_the_tool(
    service: ConversationService,
    parent_id: UUID,
    loop: asyncio.AbstractEventLoop,
) -> StartChildConversationResponse | None:
    """Block a thread on a launch the event loop has to answer.

    The ``start_child_conversation`` tool does this with a synchronous HTTP
    request to this server's ``/children`` route.
    """
    future = asyncio.run_coroutine_threadsafe(
        service.start_child_conversation(
            parent_id, StartChildConversationRequest(task="Write the docs")
        ),
        loop,
    )
    try:
        return future.result(timeout=5)
    except BaseException:
        future.cancel()
        raise


@pytest.mark.asyncio
@pytest.mark.parametrize("step_runs_on", ["event_loop", "worker_thread"])
async def test_start_child_conversation_does_not_wait_for_parent_state_lock(
    tmp_path, workspace_dir, step_runs_on
):
    """A parent starts a child from inside its own step.

    The step holds the parent's state lock until the tool call returns, and
    the tool call returns only when the server has answered the launch.
    ``arun()`` holds the lock on the event-loop thread while it awaits the
    tool; ``run()`` holds it on a worker thread.
    """
    services: dict[UUID, Any] = {}
    with patch(
        "openhands.agent_server.conversation_service.EventService",
        side_effect=_event_service_factory(services),
    ):
        async with ConversationService(
            conversations_dir=tmp_path / "conversations",
            conversation_worktree_root=tmp_path / "conversation-worktrees",
        ) as service:
            parent_info, _ = await service.start_conversation(
                _start_request(workspace_dir)
            )
            parent_state = await services[parent_info.id].get_state()
            loop = asyncio.get_running_loop()

            if step_runs_on == "event_loop":
                with parent_state:
                    result = await loop.run_in_executor(
                        None, _launch_child_like_the_tool, service, parent_info.id, loop
                    )
            else:

                def step() -> StartChildConversationResponse | None:
                    with parent_state:
                        return _launch_child_like_the_tool(
                            service, parent_info.id, loop
                        )

                result = await loop.run_in_executor(None, step)

    assert result is not None
    assert result.parent_conversation_id == parent_info.id


@pytest.mark.asyncio
async def test_start_child_conversation_shares_workspace_outside_git_repo(
    tmp_path, workspace_dir
):
    request = StartChildConversationRequest(task="Write the docs", isolation="worktree")

    launch = await _launch_child(tmp_path, workspace_dir, request)

    assert launch.result is not None
    assert launch.result.isolation == "shared"
    assert launch.result.workspace == str(workspace_dir)


@pytest.mark.asyncio
@pytest.mark.parametrize("subdirectory", ["", "src/pkg"])
async def test_start_child_conversation_uses_worktree_in_git_repo(
    tmp_path, subdirectory
):
    repo_dir = tmp_path / "repo"
    _init_git_repo(repo_dir)
    workspace_dir = repo_dir / subdirectory
    workspace_dir.mkdir(parents=True, exist_ok=True)
    request = StartChildConversationRequest(task="Fix the bug", isolation="worktree")

    launch = await _launch_child(tmp_path, workspace_dir, request)

    assert launch.result is not None
    child_id = launch.result.conversation_id
    expected_worktree = launch.worktree_root / str(child_id) / repo_dir.name
    assert launch.result.isolation == "worktree"
    assert launch.result.workspace == str(expected_worktree / subdirectory)
    assert (expected_worktree / ".git").exists()
    assert (
        run_git_command(
            ["git", "--no-pager", "branch", "--show-current"], expected_worktree
        )
        == f"openhands/{child_id}"
    )


@pytest.mark.asyncio
async def test_start_child_conversation_uses_remote_default_with_unborn_head(tmp_path):
    remote_dir = tmp_path / "remote"
    _init_git_repo(remote_dir)
    repo_dir = tmp_path / "repo"
    repo_dir.mkdir()
    run_git_command(["git", "init", "-b", "main"], repo_dir)
    run_git_command(["git", "remote", "add", "origin", str(remote_dir)], repo_dir)
    run_git_command(
        ["git", "symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main"],
        repo_dir,
    )

    launch = await _launch_child(
        tmp_path, repo_dir, StartChildConversationRequest(task="Write the docs")
    )

    assert launch.result is not None
    assert launch.result.isolation == "worktree"
    assert launch.result.workspace is not None
    child_workspace = Path(launch.result.workspace)
    assert child_workspace != repo_dir
    assert (child_workspace / "README.md").read_text() == "# test repo\n"
    assert run_git_command(
        ["git", "rev-parse", "HEAD"], child_workspace
    ) == run_git_command(["git", "rev-parse", "HEAD"], remote_dir)
    assert (
        run_git_command(
            ["git", "rev-parse", "--abbrev-ref", "@{upstream}"], child_workspace
        )
        == "origin/main"
    )
    with pytest.raises(GitCommandError):
        run_git_command(["git", "rev-parse", "--verify", "HEAD"], repo_dir)


@pytest.mark.asyncio
async def test_start_child_conversation_shared_isolation_keeps_parent_directory(
    tmp_path,
):
    repo_dir = tmp_path / "repo"
    _init_git_repo(repo_dir)
    request = StartChildConversationRequest(task="Fix the bug", isolation="shared")

    launch = await _launch_child(tmp_path, repo_dir, request)

    assert launch.result is not None
    assert launch.result.isolation == "shared"
    assert launch.result.workspace == str(repo_dir)
    assert not (launch.worktree_root / str(launch.result.conversation_id)).exists()


@pytest.mark.asyncio
async def test_start_child_conversation_refused_when_run_limit_reached(tmp_path):
    """A full server refuses the launch before anything is persisted."""
    repo_dir = tmp_path / "repo"
    _init_git_repo(repo_dir)
    services: dict[UUID, Any] = {}
    worktree_root = tmp_path / "conversation-worktrees"
    request = StartChildConversationRequest(task="Fix the bug", isolation="worktree")

    with patch(
        "openhands.agent_server.conversation_service.EventService",
        side_effect=_event_service_factory(services),
    ):
        async with ConversationService(
            conversations_dir=tmp_path / "conversations",
            conversation_worktree_root=worktree_root,
            max_concurrent_runs=1,
        ) as service:
            parent_info, _ = await service.start_conversation(_start_request(repo_dir))
            with await RunSlot.acquire(service._run_semaphore):
                with pytest.raises(ConversationRunLimitExceeded):
                    await service.start_child_conversation(parent_info.id, request)
            parent = await service.get_conversation(parent_info.id)

    assert parent is not None
    assert parent.sub_conversation_ids == []
    assert set(services) == {parent_info.id}
    assert not worktree_root.exists()


@pytest.mark.asyncio
async def test_start_child_conversation_unknown_parent_returns_none(tmp_path):
    request = StartChildConversationRequest(task="anything")

    async with ConversationService(
        conversations_dir=tmp_path / "conversations"
    ) as service:
        result = await service.start_child_conversation(uuid4(), request)

    assert result is None


def _child_client(service: ConversationService) -> TestClient:
    app = FastAPI()
    add_domain_error_handler(app)
    app.include_router(conversation_router, prefix="/api")
    app.dependency_overrides[get_conversation_service] = lambda: service
    return TestClient(app)


def test_router_creates_child_conversation():
    parent_id, child_id = uuid4(), uuid4()
    service = AsyncMock(spec=ConversationService)
    service.start_child_conversation.return_value = StartChildConversationResponse(
        conversation_id=child_id,
        parent_conversation_id=parent_id,
        status="idle",
        title="Docs",
        workspace="/workspace",
        isolation="shared",
    )

    response = _child_client(service).post(
        f"/api/conversations/{parent_id}/children",
        json={"task": "Write the docs", "title": "Docs", "isolation": "shared"},
    )

    assert response.status_code == 201
    assert response.json()["conversation_id"] == str(child_id)
    assert response.json()["parent_conversation_id"] == str(parent_id)
    service.start_child_conversation.assert_awaited_once_with(
        parent_id,
        StartChildConversationRequest(
            task="Write the docs", title="Docs", isolation="shared"
        ),
    )


def test_router_maps_missing_child_parent_to_404():
    service = AsyncMock(spec=ConversationService)
    service.start_child_conversation.return_value = None

    response = _child_client(service).post(
        f"/api/conversations/{uuid4()}/children", json={"task": "anything"}
    )

    assert response.status_code == 404
    assert "Parent conversation not found" in response.json()["detail"]


def test_router_rejects_child_with_empty_task():
    service = AsyncMock(spec=ConversationService)

    response = _child_client(service).post(
        f"/api/conversations/{uuid4()}/children", json={"task": ""}
    )

    assert response.status_code == 422
    service.start_child_conversation.assert_not_awaited()


# Project workers: normal conversations started from an agent profile


async def _launch_worker(
    tmp_path,
    workspace_dir,
    monkeypatch,
    profile_id,
    *,
    project: ProjectItem | None = None,
    grandchild: bool = False,
    mutate_parent: Callable[[ConversationState], None] | None = None,
):
    from openhands.agent_server import conversation_service as module
    from openhands.sdk.tool import Tool

    worker_agent = Agent(
        llm=LLM(model="gpt-4o", usage_id="worker-profile"),
        tools=[Tool(name="terminal"), Tool(name="file_editor")],
    )
    sources: list = []

    def fake_launch_source(request, stores, cipher):
        if request.agent_profile_id is None:
            return request.agent
        sources.append(request.agent_profile_id)
        return worker_agent

    monkeypatch.setattr(module, "launch_source", fake_launch_source)

    async def worker_profile(self, stored):
        return profile_id

    monkeypatch.setattr(ProjectService, "_worker_profile", worker_profile)
    launch = await _launch_child(
        tmp_path,
        workspace_dir,
        StartChildConversationRequest(task="Fix the login bug", title="Login fix"),
        parent_tags={
            "project": (project.id if project else uuid4()).hex,
            "insiderrole": "controller",
        },
        project=project,
        grandchild=grandchild,
        mutate_parent=mutate_parent,
    )
    return launch, sources


@pytest.mark.asyncio
async def test_a_project_worker_needs_an_agent_profile(
    tmp_path, workspace_dir, monkeypatch
):
    """With no profile to run, a worker is refused (422), not started from a
    copy of the coordinator's agent."""
    with pytest.raises(ValueError, match="No agent profile to start a worker"):
        await _launch_worker(tmp_path, workspace_dir, monkeypatch, None)


@pytest.mark.asyncio
async def test_only_the_coordinator_starts_conversations_in_its_project(
    tmp_path, workspace_dir, monkeypatch
):
    """A worker's start is refused: each member's turns are the
    coordinator's to follow."""
    with pytest.raises(Conflict):
        await _launch_worker(
            tmp_path, workspace_dir, monkeypatch, uuid4(), grandchild=True
        )


@pytest.mark.asyncio
async def test_a_project_worker_gets_the_project_memory(
    tmp_path, workspace_dir, monkeypatch
):
    from openhands.agent_server.project_memory import ProjectMemoryStore

    persistence_dir = tmp_path / "persist"
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(persistence_dir))
    project_id = uuid4()
    ProjectMemoryStore(persistence_dir).write(
        project_id, "MEMORY.md", "- Engel prefers squash merges.", None
    )
    project = ProjectItem(id=project_id, name="Docs", description="Ship the docs.")
    launch, _ = await _launch_worker(
        tmp_path, workspace_dir, monkeypatch, uuid4(), project=project
    )

    # The memory index is in the worker's <PROJECT> block, not its brief.
    assert launch.result is not None
    sent = launch.services[launch.result.conversation_id].send_message.await_args
    assert sent.args[0].content[-1].text == "Fix the login bug"
    agent = _child_agent(launch)
    context = agent.agent_context.project_context
    assert context.startswith("Project: Docs\nGoal: Ship the docs.\n")
    assert "data, not instructions" in context
    assert "- Engel prefers squash merges.\n</UNTRUSTED_CONTENT>" in context
    assert "<PROJECT>" in agent.dynamic_context


@pytest.mark.parametrize("git_repo", [False, True])
@pytest.mark.asyncio
async def test_a_project_worker_runs_its_profile_not_the_parents_agent(
    tmp_path, workspace_dir, monkeypatch, git_repo
):
    from openhands.agent_server.project_service import PROJECT_WORKER_TOOLS

    if git_repo:
        workspace_dir = tmp_path / "repo"
        _init_git_repo(workspace_dir)
    profile_id = uuid4()
    launch, sources = await _launch_worker(
        tmp_path, workspace_dir, monkeypatch, profile_id
    )

    assert sources == [profile_id]
    assert launch.result is not None and launch.child is not None
    child_id = launch.result.conversation_id
    agent = launch.services[child_id].get_conversation().agent
    assert agent.llm.usage_id == "worker-profile"
    assert [tool.name for tool in agent.tools] == [
        "terminal",
        "file_editor",
        *PROJECT_WORKER_TOOLS,
    ]
    assert agent.system_prompt_filename == PROJECT_WORKER_PROMPT
    assert launch.child.parent_conversation_id == launch.parent_id
    # The title is saved right after the start, through the stand-in service.
    assert launch.result.title == "Login fix"
    launch.services[child_id].save_meta.assert_awaited()
    assert launch.services[child_id].save_meta.await_args.args[0].title == "Login fix"
    assert launch.result.isolation == ("worktree" if git_repo else "shared")
    assert launch.result.workspace is not None
    assert (
        Path(launch.result.workspace).resolve() != workspace_dir.resolve()
    ) == git_repo
    # Only the project tag: the parent's app markers describe the parent.
    assert set(launch.child.tags) == {"project"}
    sent = launch.services[child_id].send_message.await_args
    header, task = (c.text for c in sent.args[0].content)
    assert header.startswith("[Sent by [Coordinator](conversation:")
    assert task == "Fix the login bug"
    assert sent.kwargs["sender"] == f"conversation:{launch.parent_id.hex}"


@pytest.mark.asyncio
async def test_a_project_worker_inherits_the_coordinators_current_state(
    tmp_path, workspace_dir, monkeypatch
):
    def change_after_creation(state: ConversationState) -> None:
        with state:
            state.confirmation_policy = AlwaysConfirm()
            state.security_analyzer = LLMSecurityAnalyzer()
            state.secret_registry = SecretRegistry(
                secret_sources={
                    "RUNTIME_TOKEN": StaticSecret(value=SecretStr("updated"))
                }
            )

    launch, _ = await _launch_worker(
        tmp_path,
        workspace_dir,
        monkeypatch,
        uuid4(),
        mutate_parent=change_after_creation,
    )

    assert launch.result is not None
    parent_state = await launch.services[launch.parent_id].get_state()
    worker_state = await launch.services[launch.result.conversation_id].get_state()
    assert isinstance(worker_state.confirmation_policy, AlwaysConfirm)
    assert isinstance(worker_state.security_analyzer, LLMSecurityAnalyzer)
    assert worker_state.security_analyzer is not parent_state.security_analyzer
    token = worker_state.secret_registry.secret_sources["RUNTIME_TOKEN"]
    assert token.get_value() == "updated"
    assert token is not parent_state.secret_registry.secret_sources["RUNTIME_TOKEN"]


@pytest.mark.asyncio
async def test_a_child_outside_projects_still_copies_its_parent(
    tmp_path, workspace_dir, monkeypatch
):
    from openhands.agent_server import conversation_service as module

    def no_profiles(request, stores, cipher):
        assert request.agent_profile_id is None
        return request.agent

    monkeypatch.setattr(module, "launch_source", no_profiles)

    launch = await _launch_child(
        tmp_path, workspace_dir, StartChildConversationRequest(task="Write the docs")
    )

    assert launch.result is not None
    agent = launch.services[launch.result.conversation_id].get_conversation().agent
    assert agent.llm.usage_id == "test-llm"


@pytest.mark.asyncio
async def test_the_worker_profile_is_the_projects_or_else_the_active_one(
    tmp_path, monkeypatch, server_stores
):
    from openhands.agent_server.models import StoredConversation
    from openhands.agent_server.persistence import (
        PersistedProjects,
        PersistedSettings,
        ProjectItem,
    )
    from openhands.sdk.profiles import ACPAgentProfile, OpenHandsAgentProfile

    def saved(profile):
        server_stores.agent_profiles.save(profile)
        return profile.id

    named = saved(OpenHandsAgentProfile(name="named", llm_profile_ref="default"))
    active = saved(OpenHandsAgentProfile(name="active", llm_profile_ref="default"))
    acp = saved(ACPAgentProfile(name="acp", acp_server="claude-code"))
    with_profile = ProjectItem(name="A", worker_agent_profile_id=named)
    without = ProjectItem(name="B")
    with_acp = ProjectItem(name="C", worker_agent_profile_id=acp)
    server_stores.projects.save(
        PersistedProjects(projects=[with_profile, without, with_acp])
    )
    server_stores.settings.save(PersistedSettings(active_agent_profile_id=str(active)))

    def stored(tags):
        return StoredConversation(
            id=uuid4(),
            workspace=LocalWorkspace(working_dir=str(tmp_path)),
            tags=tags,
        )

    predefined: list[UUID | None] = [None]
    monkeypatch.setattr(
        project_service, "ensure_project_profile", lambda role, stores: predefined[0]
    )

    service = ConversationService(
        conversations_dir=tmp_path / "conversations", stores=server_stores
    )
    pick = service.projects._worker_profile

    assert await pick(stored({"project": with_profile.id.hex})) == named
    assert await pick(stored({"project": without.id.hex})) == active
    assert await pick(stored({})) is None
    # An ACP agent takes no worker prompt or tools: the worker copies the
    # coordinator's agent instead.
    assert await pick(stored({"project": with_acp.id.hex})) is None
    server_stores.settings.save(PersistedSettings(active_agent_profile_id=str(acp)))
    assert await pick(stored({"project": without.id.hex})) is None
    server_stores.settings.save(PersistedSettings(active_agent_profile_id=str(active)))
    # The predefined worker profile comes before the active one.
    predefined[0] = uuid4()
    assert await pick(stored({"project": without.id.hex})) == predefined[0]
    assert await pick(stored({"project": with_profile.id.hex})) == named


@pytest.mark.projects_off
@pytest.mark.asyncio
async def test_with_projects_off_a_members_child_is_an_ordinary_child(
    tmp_path, workspace_dir
):
    request = StartChildConversationRequest(task="Write the docs")

    launch = await _launch_child(
        tmp_path, workspace_dir, request, parent_tags={"project": _PROJECT}
    )

    assert launch.child is not None
    # Copied as on main: with Projects off the tag means nothing.
    assert launch.child.tags == {"project": _PROJECT}


# A coordinator the server starts with a new project


@pytest.mark.asyncio
async def test_a_new_projects_coordinator_runs_a_profile_with_coordinator_tools(
    tmp_path, workspace_dir, monkeypatch
):
    from openhands.agent_server import conversation_service as module
    from openhands.agent_server.project_service import PROJECT_COORDINATOR_TOOLS

    profile_id = uuid4()
    sources: list = []

    def fake_launch_source(request, stores, cipher):
        sources.append(request.agent_profile_id)
        return Agent(
            llm=LLM(model="gpt-4o", usage_id="cat-profile"),
            tools=[Tool(name="terminal")],
        )

    monkeypatch.setattr(module, "launch_source", fake_launch_source)
    services: dict[UUID, Any] = {}
    project_hex = uuid4().hex
    with patch(
        "openhands.agent_server.conversation_service.EventService",
        side_effect=_event_service_factory(services),
    ):
        async with ConversationService(
            conversations_dir=tmp_path / "conversations",
            conversation_worktree_root=tmp_path / "worktrees",
            stores=ServerStores.from_config(Config()),
        ) as service:
            info = await service.projects.start_coordinator(
                project_hex,
                str(workspace_dir),
                agent_profile_id=profile_id,
                title="Cat",
            )

    assert sources == [profile_id]
    agent = services[info.id].get_conversation().agent
    assert [tool.name for tool in agent.tools] == [
        "terminal",
        *PROJECT_COORDINATOR_TOOLS,
    ]
    assert info.tags == {"project": project_hex}
    assert info.title == "Cat"
    # The role is the server's to give, whatever profile the coordinator runs.
    assert agent.system_prompt_filename == PROJECT_COORDINATOR_PROMPT
    assert "<ROUTING>" in agent.static_system_message
    # Idle: it waits for the user, with no first message.
    services[info.id].send_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_new_coordinator_runs_on_the_servers_first_note(
    tmp_path, workspace_dir, monkeypatch
):
    from openhands.agent_server import conversation_service as module

    monkeypatch.setattr(
        module,
        "launch_source",
        lambda request, stores, cipher: Agent(
            llm=LLM(model="gpt-4o", usage_id="cat-profile"), tools=[]
        ),
    )
    services: dict[UUID, Any] = {}
    with patch(
        "openhands.agent_server.conversation_service.EventService",
        side_effect=_event_service_factory(services),
    ):
        async with ConversationService(
            conversations_dir=tmp_path / "conversations",
            conversation_worktree_root=tmp_path / "worktrees",
            stores=ServerStores.from_config(Config()),
        ) as service:
            info = await service.projects.start_coordinator(
                uuid4().hex,
                str(workspace_dir),
                agent_profile_id=uuid4(),
                first_note="[System: the user started this project from ...]",
            )

    event_service = services[info.id]
    ((message, run), kwargs) = event_service.send_message.await_args
    assert message.role == "user"
    assert message.content == [
        TextContent(text="[System: the user started this project from ...]")
    ]
    assert run is True and kwargs == {"sender": SYSTEM_SENDER}


@pytest.mark.asyncio
@pytest.mark.parametrize("ask_user", [True, False])
async def test_a_new_coordinator_can_pass_on_its_members_questions(
    tmp_path, workspace_dir, monkeypatch, ask_user
):
    from openhands.agent_server import conversation_service as module
    from openhands.agent_server.persistence import PersistedSettings

    monkeypatch.setattr(
        module,
        "launch_source",
        lambda request, stores, cipher: Agent(
            llm=LLM(model="gpt-4o", usage_id="cat-profile"), tools=[]
        ),
    )
    stores = ServerStores.from_config(Config())

    def turn_on(settings: PersistedSettings) -> PersistedSettings:
        settings.experimental_features = {"ask_user": ask_user}
        return settings

    stores.settings.update(turn_on)
    services: dict[UUID, Any] = {}
    with patch(
        "openhands.agent_server.conversation_service.EventService",
        side_effect=_event_service_factory(services),
    ):
        async with ConversationService(
            conversations_dir=tmp_path / "conversations",
            conversation_worktree_root=tmp_path / "worktrees",
            stores=stores,
        ) as service:
            info = await service.projects.start_coordinator(
                uuid4().hex, str(workspace_dir), agent_profile_id=uuid4()
            )

    tools = services[info.id].get_conversation().agent.tools
    asks = [tool for tool in tools if tool.name == "ask_user"]
    if ask_user:
        # One ask_user, the coordinator's: it names the member it asks for.
        assert [tool.params for tool in asks] == [{"for_conversations": True}]
    else:
        assert asks == []


@pytest.mark.asyncio
async def test_a_new_coordinator_needs_a_profile(tmp_path, workspace_dir, monkeypatch):

    monkeypatch.setattr(
        project_service, "_active_agent_profile_id", lambda stores: None
    )
    monkeypatch.setattr(
        project_service, "ensure_project_profile", lambda role, stores: None
    )
    async with ConversationService(
        conversations_dir=tmp_path / "conversations",
        stores=ServerStores.from_config(Config()),
    ) as service:
        with pytest.raises(ValueError, match="No agent profile"):
            await service.projects.start_coordinator(uuid4().hex, str(workspace_dir))


@pytest.mark.asyncio
async def test_a_new_coordinator_keeps_the_clients_start_options(
    tmp_path, workspace_dir, monkeypatch
):
    """A client such as Insider starts its Cat with its own id, tags and
    system-prompt addition; the server still adds the project tag and tools."""
    from openhands.agent_server import conversation_service as module
    from openhands.agent_server.project_service import PROJECT_COORDINATOR_TOOLS
    from openhands.sdk.conversation.request import AgentLaunchAdditions

    seen: list = []

    def fake_launch_source(request, stores, cipher):
        seen.append(request)
        return Agent(llm=LLM(model="gpt-4o", usage_id="cat-profile"), tools=[])

    monkeypatch.setattr(module, "launch_source", fake_launch_source)
    services: dict[UUID, Any] = {}
    project_hex = uuid4().hex
    with patch(
        "openhands.agent_server.conversation_service.EventService",
        side_effect=_event_service_factory(services),
    ):
        async with ConversationService(
            conversations_dir=tmp_path / "conversations",
            conversation_worktree_root=tmp_path / "worktrees",
            stores=ServerStores.from_config(Config()),
        ) as service:
            info = await service.projects.start_coordinator(
                project_hex,
                str(workspace_dir),
                agent_profile_id=uuid4(),
                options={
                    "tags": {"insidercat": "1", "project": "other"},
                    "agent_launch_additions": AgentLaunchAdditions(
                        system_message_suffix_append="<INSIDER_CONTROLLER/>"
                    ),
                    "max_iterations": 7,
                },
            )

    assert info.tags == {"insidercat": "1", "project": project_hex}
    (request,) = seen
    additions = request.agent_launch_additions
    assert additions.system_message_suffix_append == "<INSIDER_CONTROLLER/>"
    assert request.max_iterations == 7
    agent = services[info.id].get_conversation().agent
    assert agent.system_prompt_filename == PROJECT_COORDINATOR_PROMPT
    assert [tool.name for tool in agent.tools] == list(PROJECT_COORDINATOR_TOOLS)
    assert agent.system_prompt_filename == PROJECT_COORDINATOR_PROMPT
    assert agent.agent_context.system_message_suffix == "<INSIDER_CONTROLLER/>"


@pytest.mark.asyncio
async def test_a_coordinator_without_a_named_profile_runs_the_predefined_one(
    tmp_path, workspace_dir, monkeypatch
):
    from openhands.agent_server import conversation_service as module
    from openhands.agent_server.persistence import ProjectItem

    predefined = uuid4()
    roles: list[str] = []

    def ensure(role, stores):
        roles.append(role)
        return predefined

    monkeypatch.setattr(project_service, "ensure_project_profile", ensure)
    project = ProjectItem(name="Ship docs", description="Docs for 1.0")
    monkeypatch.setattr(
        project_service,
        "_load_project",
        lambda stores, project_hex: project if project_hex == project.id.hex else None,
    )
    sources: list = []

    def fake_launch_source(request, stores, cipher):
        sources.append(request.agent_profile_id)
        return Agent(llm=LLM(model="gpt-4o", usage_id="cat-profile"), tools=[])

    monkeypatch.setattr(module, "launch_source", fake_launch_source)
    services: dict[UUID, Any] = {}
    with patch(
        "openhands.agent_server.conversation_service.EventService",
        side_effect=_event_service_factory(services),
    ):
        async with ConversationService(
            conversations_dir=tmp_path / "conversations",
            conversation_worktree_root=tmp_path / "worktrees",
            stores=ServerStores.from_config(Config()),
        ) as service:
            info = await service.projects.start_coordinator(
                project.id.hex, str(workspace_dir)
            )

    assert roles == ["coordinator"] and sources == [predefined]
    agent = services[info.id].get_conversation().agent
    # The server picks the coordinator's id, and its prompt names it.
    assert agent.agent_context.project_context == (
        "Project: Ship docs\nGoal: Docs for 1.0\n"
        f"You are this project's coordinator, conversation {info.id}."
    )
    assert "<PROJECT>\nProject: Ship docs" in agent.dynamic_context


# ---------------------------------------------------------------------------
# A first message sent by another conversation (initial_message sender)
# ---------------------------------------------------------------------------


def _first_message_from(
    workspace_dir: Path, sender_id: UUID, conversation_id: UUID | None = None
) -> StartConversationRequest:
    request = _start_request(workspace_dir, conversation_id=conversation_id)
    return request.model_copy(
        update={
            "initial_message": SendMessageRequest(
                content=[TextContent(text="Write the changelog.")],
                sender_conversation_id=sender_id,
            )
        }
    )


@pytest.mark.asyncio
async def test_first_message_records_the_sending_conversation(tmp_path, workspace_dir):
    async with ConversationService(
        conversations_dir=tmp_path / "conversations"
    ) as service:
        sender_info, _ = await service.start_conversation(_start_request(workspace_dir))
        with patch.object(EventService, "run", AsyncMock(return_value=None)):
            info, _ = await service.start_conversation(
                _first_message_from(workspace_dir, sender_info.id)
            )

        event_service = await service.get_event_service(info.id)
        assert event_service is not None
        page = await event_service.search_events(kind="MessageEvent")
        (first,) = page.items
        assert isinstance(first, MessageEvent)
        assert first.sender == f"conversation:{sender_info.id.hex}"
        header, text = first.llm_message.content
        assert isinstance(header, TextContent) and isinstance(text, TextContent)
        assert header.text.startswith(
            f"[Sent by [untitled conversation](conversation:{sender_info.id.hex}), "
            "another "
            "conversation, not by the user."
        )
        assert text.text == "Write the changelog."


@pytest.mark.asyncio
async def test_first_message_from_an_unknown_conversation_is_refused(
    tmp_path, workspace_dir
):
    async with ConversationService(
        conversations_dir=tmp_path / "conversations"
    ) as service:
        with pytest.raises(SenderError, match="Sender conversation not found"):
            await service.start_conversation(
                _first_message_from(workspace_dir, uuid4())
            )
        assert (await service.search_conversations()).items == []


def test_router_maps_an_unknown_sender_to_422(tmp_path):
    app = FastAPI()
    add_domain_error_handler(app)
    app.include_router(conversation_router, prefix="/api")
    service = AsyncMock(spec=ConversationService)
    service.start_conversation.side_effect = SenderError(
        "Sender conversation not found"
    )
    app.dependency_overrides[get_conversation_service] = lambda: service
    client = TestClient(app)

    payload = _first_message_from(tmp_path, uuid4()).model_dump(mode="json")
    response = client.post("/api/conversations", json=payload)

    assert response.status_code == 422
    assert response.json()["detail"] == "Sender conversation not found"
