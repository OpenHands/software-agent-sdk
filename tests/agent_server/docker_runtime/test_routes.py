import asyncio
import json
import os
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, call
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from starlette.requests import Request
from starlette.responses import Response
from starlette.routing import Match

from openhands.agent_server.api import add_domain_error_handler, create_app
from openhands.agent_server.config import Config
from openhands.agent_server.conversation_router import (
    conversation_catalog_router,
    get_conversation,
)
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.docker_runtime import routers
from openhands.agent_server.docker_runtime.provisioning import RuntimeProvisioningStore
from openhands.agent_server.docker_runtime.registry import (
    ConversationContainer,
    DockerConversationRegistry,
)
from openhands.agent_server.docker_runtime.routers import (
    delete_conversation,
    docker_conversation_router,
    docker_session_sockets_router,
    docker_sockets_router,
    proxy_conversation,
)
from openhands.agent_server.event_router import event_read_router
from openhands.agent_server.models import (
    ConversationInfo,
    StoredConversation,
    UpdateSecretsRequest,
)
from openhands.agent_server.persistence import PersistedSettings, ServerStores
from openhands.agent_server.server_context import server_context_of
from openhands.sdk import LLM, Agent
from openhands.sdk.conversation.request import ConversationContainerOptions
from openhands.sdk.conversation.state import ConversationState
from openhands.sdk.errors import Unprocessable
from openhands.sdk.git.utils import run_git_command
from openhands.sdk.profiles.agent_profile import LaunchedAgentProfile
from openhands.sdk.secret import LookupSecret
from openhands.sdk.security.confirmation_policy import NeverConfirm
from openhands.sdk.utils import utc_now
from openhands.sdk.workspace import LocalWorkspace
from tests.agent_server.conftest import install_test_context


def _app_with(registry: DockerConversationRegistry, service: AsyncMock) -> FastAPI:
    """An app whose server context holds ``registry`` and ``service``."""
    app = FastAPI()
    install_test_context(
        app, conversation_registry=registry, conversation_service=service
    )
    return app


def test_docker_mode_replaces_local_conversation_execution_routes(tmp_path):
    app = create_app(
        Config(
            conversation_runtime="docker",
            conversations_path=tmp_path / "conversations",
            workspace_path=tmp_path / "workspaces",
            secret_key=SecretStr("outer-key"),
        )
    )
    paths = [getattr(route, "path", "") for route in app.routes]
    assert "/api/conversations" in paths
    assert "/sockets/events/{conversation_id}" in paths
    assert "/sockets/session/{conversation_id}" in paths
    assert "/sockets/bash-events" in paths
    assert "/api/conversations/{conversation_id}/{tail:path}" in paths
    assert "/api/conversations/{conversation_id}/events/search" in paths
    assert "/api/conversations/{conversation_id}" in paths
    assert "/api/host/bash/execute_bash_command" not in paths
    assert "/api/bash/execute_bash_command" in paths

    scope = {
        "type": "http",
        "path": f"/api/conversations/{uuid4()}",
        "root_path": "",
        "method": "PATCH",
    }
    matched = [
        route
        for route in app.routes
        if hasattr(route, "matches") and route.matches(scope)[0] is Match.FULL
    ]
    assert getattr(matched[0], "endpoint").__name__ == "proxy_conversation_root"

    scope["method"] = "GET"
    matched = [
        route
        for route in app.routes
        if hasattr(route, "matches") and route.matches(scope)[0] is Match.FULL
    ]
    assert getattr(matched[0], "endpoint").__name__ == "get_conversation"

    event_scope = {
        "type": "http",
        "path": f"/api/conversations/{uuid4()}/events/search",
        "root_path": "",
        "method": "GET",
    }
    matched = [
        route
        for route in app.routes
        if hasattr(route, "matches") and route.matches(event_scope)[0] is Match.FULL
    ]
    assert getattr(matched[0], "endpoint").__name__ == "search_conversation_events"

    session_scope = {
        "type": "websocket",
        "path": f"/sockets/session/{uuid4()}",
        "root_path": "",
    }
    matched = [
        route
        for route in app.routes
        if hasattr(route, "matches") and route.matches(session_scope)[0] is Match.FULL
    ]
    assert getattr(matched[0], "endpoint").__name__ == "proxy_session"

    # Static collection paths must reach their real handlers before the
    # Docker ``/{conversation_id}`` catch-all tries to parse them as UUIDs.
    client = TestClient(app)
    for path in ("/api/conversations/search", "/api/conversations/count"):
        assert client.get(path).status_code != 422


def test_root_conversation_proxy_preserves_canonical_path(tmp_path, monkeypatch):
    config = Config(
        conversations_path=tmp_path / "conversations",
        secret_key=SecretStr("outer-key"),
    )
    app = FastAPI()
    add_domain_error_handler(app)
    install_test_context(
        app,
        conversation_registry=DockerConversationRegistry(
            config, ServerStores.from_config(config)
        ),
        conversation_service=AsyncMock(),
    )
    app.include_router(docker_conversation_router, prefix="/api")
    conversation_id = uuid4()
    captured = {}

    async def container(*_args):
        return SimpleNamespace(host="http://inner", api_key="inner-key")

    async def proxy(*_args, **kwargs):
        captured.update(kwargs)
        return Response()

    monkeypatch.setattr(
        "openhands.agent_server.docker_runtime.routers._container", container
    )
    monkeypatch.setattr(
        "openhands.agent_server.docker_runtime.routers.proxy_http", proxy
    )

    with TestClient(app) as client:
        response = client.patch(
            f"/api/conversations/{conversation_id}", json={"title": "Updated"}
        )

    assert response.status_code == 200
    assert captured["upstream_path"] == f"/api/conversations/{conversation_id}"


@pytest.mark.parametrize("is_git_repository", [False, True])
def test_worktree_start_forwards_only_mounted_host_paths(
    tmp_path, monkeypatch, is_git_repository
):
    repository = tmp_path / "repository"
    repository.mkdir()
    if is_git_repository:
        run_git_command(["git", "init", "-b", "main"], repository)
    config = Config(
        conversations_path=tmp_path / "conversations",
        workspace_path=tmp_path / "workspaces",
        secret_key=SecretStr("outer-key"),
    )
    app = FastAPI()
    add_domain_error_handler(app)
    registry = DockerConversationRegistry(config, ServerStores.from_config(config))
    service = AsyncMock()
    install_test_context(
        app, conversation_registry=registry, conversation_service=service
    )
    app.include_router(docker_conversation_router, prefix="/api")
    monkeypatch.setattr(
        registry,
        "get_or_create",
        AsyncMock(
            return_value=SimpleNamespace(host="http://inner", api_key="inner-key")
        ),
    )
    captured = {}

    def receive(request):
        captured.update(json.loads(request.content))
        return httpx.Response(201, json={})

    client_class = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client_class(transport=httpx.MockTransport(receive), **kwargs),
    )
    with TestClient(app) as client:
        response = client.post(
            "/api/conversations",
            json={
                "worktree": True,
                "workspace": {"kind": "LocalWorkspace", "working_dir": str(repository)},
                "agent": {"kind": "Agent", "llm": {"model": "test"}},
            },
        )
    assert response.status_code == 201
    expected = str(repository) if is_git_repository else "/workspace"
    assert captured["workspace"]["working_dir"] == expected


def test_runtime_credentials_and_release_use_the_existing_sdk_contract(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / "persistence"))
    config = Config(
        conversations_path=tmp_path / "conversations",
        secret_key=SecretStr("outer-key"),
    )
    conversation_id = uuid4()
    identity = RuntimeProvisioningStore(config).create(conversation_id)
    conversation_dir = config.conversations_path / conversation_id.hex
    conversation_dir.mkdir(parents=True)
    (conversation_dir / "meta.json").write_text("{}")
    stopped = []

    async def stop(conversation_id):
        stopped.append(conversation_id)

    app = FastAPI()
    add_domain_error_handler(app)
    registry = DockerConversationRegistry(config, ServerStores.from_config(config))
    registry.stop = stop
    service = AsyncMock()
    install_test_context(
        app, conversation_registry=registry, conversation_service=service
    )
    app.include_router(docker_conversation_router, prefix="/api")
    with TestClient(app) as client:
        response = client.post(
            f"/api/conversations/{conversation_id}/runtime/credentials"
        )
        assert response.json() == {
            "session_api_key": identity.api_key.get_secret_value()
        }
        assert (
            client.delete(f"/api/conversations/{conversation_id}/runtime").status_code
            == 204
        )
    assert stopped == [conversation_id]
    service.refresh_persisted_conversation.assert_awaited_once_with(conversation_id)


def test_runtime_release_prunes_cache_but_keeps_conversation_state(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / "persistence"))
    config = Config(
        conversations_path=tmp_path / "conversations",
        secret_key=SecretStr("outer-key"),
    )
    registry = DockerConversationRegistry(config, ServerStores.from_config(config))
    conversation_id = uuid4()
    registry.provisioning.create(conversation_id)
    conversation_dir = registry.conversation_dir(conversation_id)
    conversation_dir.mkdir(parents=True)
    (conversation_dir / "meta.json").write_text("{}")
    (conversation_dir / "base_state.json").write_text(
        json.dumps({"execution_status": "finished"})
    )
    runtime_dir = registry.provisioning.runtime_dir(conversation_id)
    cache = runtime_dir / "persistence" / ".cache" / "uv"
    cache.mkdir(parents=True)
    (runtime_dir / "workspace" / "main.py").write_text("print('hi')")
    stopped = []
    monkeypatch.setattr(
        ConversationContainer, "stop", lambda self: stopped.append(self.container_id)
    )
    registry._containers[conversation_id] = ConversationContainer(
        "http://inner", "inner-key", "inner-container"
    )

    app = FastAPI()
    add_domain_error_handler(app)
    service = AsyncMock()
    install_test_context(
        app, conversation_registry=registry, conversation_service=service
    )
    app.include_router(docker_conversation_router, prefix="/api")
    with TestClient(app) as client:
        response = client.delete(f"/api/conversations/{conversation_id}/runtime")

    assert response.status_code == 204
    assert stopped == ["inner-container"]
    assert not (runtime_dir / "persistence" / ".cache").exists()
    assert (runtime_dir / "workspace" / "main.py").read_text() == "print('hi')"
    assert (conversation_dir / "meta.json").is_file()
    assert registry.provisioning.manifest_path(conversation_id).is_file()


def test_runtime_info_marks_legacy_local_conversation_non_resumable(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / "persistence"))
    config = Config(
        conversations_path=tmp_path / "conversations",
        secret_key=SecretStr("outer-key"),
    )
    registry = DockerConversationRegistry(config, ServerStores.from_config(config))
    legacy_id = uuid4()
    legacy_dir = registry.conversation_dir(legacy_id)
    legacy_dir.mkdir(parents=True)
    (legacy_dir / "meta.json").write_text("{}")

    docker_id = uuid4()
    registry.provisioning.create(docker_id)
    docker_dir = registry.conversation_dir(docker_id)
    docker_dir.mkdir(parents=True)
    (docker_dir / "meta.json").write_text("{}")

    app = FastAPI()
    add_domain_error_handler(app)
    install_test_context(app, conversation_registry=registry)
    app.include_router(docker_conversation_router, prefix="/api")
    with TestClient(app) as client:
        legacy = client.get(f"/api/conversations/{legacy_id}/runtime")
        docker = client.get(f"/api/conversations/{docker_id}/runtime")

    assert legacy.status_code == 200
    assert legacy.json() == {
        "runtime_status": "missing",
        "can_resume": False,
        "runtime_error": None,
    }
    assert docker.status_code == 200
    assert docker.json() == {
        "runtime_status": "missing",
        "can_resume": True,
        "runtime_error": None,
    }


def test_archive_stops_runtime_and_unarchive_stays_cold(tmp_path, monkeypatch):
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / "persistence"))
    config = Config(
        conversations_path=tmp_path / "conversations",
        secret_key=SecretStr("outer-key"),
    )
    conversation_id = uuid4()
    registry = DockerConversationRegistry(config, ServerStores.from_config(config))
    registry.provisioning.create(conversation_id)
    transitions = []
    registry.stop = AsyncMock(side_effect=lambda _: transitions.append("stop"))
    archived_at = utc_now()
    conversation = ConversationInfo(
        id=conversation_id,
        workspace=LocalWorkspace(working_dir="/workspace"),
        agent=Agent(llm=LLM(model="test-model"), tools=[]),
    )
    service = AsyncMock()

    async def set_archived(_, *, archived):
        transitions.append("archive" if archived else "unarchive")
        return (
            conversation.model_copy(update={"archived_at": archived_at})
            if archived
            else conversation
        )

    service.set_conversation_archived.side_effect = set_archived

    app = FastAPI()
    add_domain_error_handler(app)
    install_test_context(
        app, conversation_registry=registry, conversation_service=service
    )
    app.include_router(docker_conversation_router, prefix="/api")
    with TestClient(app) as client:
        archived = client.post(f"/api/conversations/{conversation_id}/archive")
        unarchived = client.post(f"/api/conversations/{conversation_id}/unarchive")

    assert archived.status_code == 200
    assert archived.json()["archived_at"] == archived_at.isoformat().replace(
        "+00:00", "Z"
    )
    assert unarchived.status_code == 200
    assert unarchived.json()["archived_at"] is None
    registry.stop.assert_awaited_once_with(conversation_id)
    service.set_conversation_archived.assert_has_awaits(
        [
            call(conversation_id, archived=True),
            call(conversation_id, archived=False),
        ]
    )
    assert transitions == ["stop", "archive", "unarchive"]


@pytest.mark.asyncio
async def test_archive_keeps_metadata_written_by_stopping_runtime(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / "persistence"))
    config = Config(
        conversations_path=tmp_path / "conversations",
        secret_key=SecretStr("outer-key"),
    )
    conversation_id = uuid4()
    registry = DockerConversationRegistry(config, ServerStores.from_config(config))
    registry.provisioning.create(conversation_id)
    directory = registry.conversation_dir(conversation_id)
    directory.mkdir(parents=True)
    stored = StoredConversation(
        id=conversation_id,
        workspace=LocalWorkspace(working_dir="/workspace"),
        confirmation_policy=NeverConfirm(),
    )
    (directory / "meta.json").write_text(stored.model_dump_json())
    (directory / "base_state.json").write_text(
        ConversationState(
            id=conversation_id,
            agent=Agent(llm=LLM(model="test-model"), tools=[]),
            workspace=stored.workspace,
            confirmation_policy=stored.confirmation_policy,
        ).model_dump_json()
    )

    async def inner_runtime_shutdown(_):
        runtime_stored = stored.model_copy(update={"title": "Title set by runtime"})
        (directory / "meta.json").write_text(runtime_stored.model_dump_json())

    registry.stop = AsyncMock(side_effect=inner_runtime_shutdown)

    app = FastAPI()
    add_domain_error_handler(app)
    app.include_router(docker_conversation_router, prefix="/api")
    async with ConversationService(
        conversations_dir=config.conversations_path
    ) as service:
        install_test_context(
            app, conversation_registry=registry, conversation_service=service
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                f"/api/conversations/{conversation_id}/archive"
            )

    assert response.status_code == 200
    assert response.json()["title"] == "Title set by runtime"
    persisted = json.loads((directory / "meta.json").read_text())
    assert persisted["title"] == "Title set by runtime"
    assert persisted["archived_at"] is not None


def test_archived_conversation_cannot_start_a_runtime(tmp_path, monkeypatch):
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / "persistence"))
    config = Config(
        conversations_path=tmp_path / "conversations",
        secret_key=SecretStr("outer-key"),
    )
    conversation_id = uuid4()
    registry = DockerConversationRegistry(config, ServerStores.from_config(config))
    registry.provisioning.create(conversation_id)
    directory = registry.conversation_dir(conversation_id)
    directory.mkdir(parents=True)
    (directory / "meta.json").write_text('{"archived_at":"2026-08-14T00:00:00+00:00"}')

    app = FastAPI()
    add_domain_error_handler(app)
    install_test_context(
        app, conversation_registry=registry, conversation_service=AsyncMock()
    )
    app.include_router(docker_conversation_router, prefix="/api")
    with TestClient(app) as client:
        start = client.post(
            "/api/conversations", json={"conversation_id": str(conversation_id)}
        )
        reprovision = client.post(
            f"/api/conversations/{conversation_id}/runtime/reprovision"
        )
        proxy = client.get(f"/api/conversations/{conversation_id}/run")

    assert start.status_code == 409
    assert reprovision.status_code == 409
    assert proxy.status_code == 409
    assert registry.get(conversation_id) is None


def test_docker_event_history_reads_persistence_without_starting_a_container(
    tmp_path, monkeypatch
):
    config = Config(
        conversations_path=tmp_path / "conversations",
        secret_key=SecretStr("outer-key"),
    )
    conversation_id = uuid4()
    registry = DockerConversationRegistry(config, ServerStores.from_config(config))
    registry.provisioning.create(conversation_id)
    registry.get_or_create = AsyncMock()
    event_service = SimpleNamespace(
        search_events=AsyncMock(return_value={"items": [], "next_page_id": None})
    )
    app = FastAPI()
    add_domain_error_handler(app)
    service = AsyncMock()
    service.get_persisted_event_service.return_value = event_service
    install_test_context(
        app, conversation_registry=registry, conversation_service=service
    )
    app.include_router(event_read_router, prefix="/api")

    with TestClient(app) as client:
        response = client.get(
            f"/api/conversations/{conversation_id}/events/search?limit=50"
        )

    assert response.status_code == 200
    assert response.json() == {"items": [], "next_page_id": None}
    service.get_persisted_event_service.assert_awaited_once_with(conversation_id)
    service.get_event_service.assert_not_awaited()
    registry.get_or_create.assert_not_awaited()


def test_delete_stops_runtime_before_removing_outer_owned_state(tmp_path, monkeypatch):
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / "persistence"))
    config = Config(
        conversations_path=tmp_path / "conversations",
        secret_key=SecretStr("outer-key"),
    )
    conversation_id = uuid4()
    registry = DockerConversationRegistry(config, ServerStores.from_config(config))
    registry.provisioning.create(conversation_id)
    conversation_dir = registry.conversation_dir(conversation_id)
    conversation_dir.mkdir(parents=True)
    (conversation_dir / "meta.json").write_text("{}")
    runtime_dir = registry.provisioning.runtime_dir(conversation_id)
    (runtime_dir / "persistence").mkdir()
    registry.stop = AsyncMock()

    app = FastAPI()
    add_domain_error_handler(app)
    service = AsyncMock()
    install_test_context(
        app, conversation_registry=registry, conversation_service=service
    )
    app.include_router(docker_conversation_router, prefix="/api")
    with TestClient(app) as client:
        response = client.delete(f"/api/conversations/{conversation_id}")

    assert response.status_code == 200
    registry.stop.assert_awaited_once_with(conversation_id)
    service.refresh_persisted_conversation.assert_awaited_once_with(conversation_id)
    assert not conversation_dir.exists()
    assert not runtime_dir.exists()


@pytest.mark.parametrize(
    "head_state",
    ["expected", "switched", "detached", "unregistered", "missing-repository"],
)
def test_delete_unregisters_host_worktree_before_removing_runtime(
    tmp_path, monkeypatch, head_state
):
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / "persistence"))
    repository = tmp_path / "repository"
    repository.mkdir()
    run_git_command(["git", "init", "-b", "main"], repository)
    run_git_command(["git", "config", "user.name", "Test User"], repository)
    run_git_command(["git", "config", "user.email", "test@example.com"], repository)
    run_git_command(["git", "commit", "--allow-empty", "-m", "initial"], repository)

    config = Config(
        conversations_path=tmp_path / "conversations",
        secret_key=SecretStr("outer-key"),
    )
    conversation_id = uuid4()
    registry = DockerConversationRegistry(config, ServerStores.from_config(config))
    identity = registry.provisioning.create(
        conversation_id, workspace_path=repository
    ).model_copy(update={"worktree_repository_path": repository})
    registry.provisioning.save(identity)
    conversation_dir = registry.conversation_dir(conversation_id)
    conversation_dir.mkdir(parents=True)
    (conversation_dir / "meta.json").write_text("{}")
    runtime_dir = registry.provisioning.runtime_dir(conversation_id)
    worktree_root = runtime_dir / "worktrees" / str(conversation_id) / repository.name
    worktree_root.parent.mkdir(parents=True)
    branch = f"openhands/{conversation_id}"
    sibling_root = tmp_path / "sibling" / repository.name
    run_git_command(
        ["git", "worktree", "add", "-b", "sibling", str(sibling_root), "main"],
        repository,
    )
    run_git_command(
        ["git", "worktree", "add", "-b", branch, str(worktree_root), "main"],
        repository,
    )
    if head_state == "switched":
        run_git_command(["git", "switch", "-c", "agent-changed-branch"], worktree_root)
    elif head_state == "detached":
        run_git_command(["git", "checkout", "--detach"], worktree_root)
    elif head_state == "unregistered":
        run_git_command(
            ["git", "worktree", "remove", "--force", str(worktree_root)], repository
        )
        worktree_root.mkdir()
    elif head_state == "missing-repository":
        repository.rename(tmp_path / "moved-repository")
    registry.stop = AsyncMock()

    app = FastAPI()
    add_domain_error_handler(app)
    service = AsyncMock()
    install_test_context(
        app, conversation_registry=registry, conversation_service=service
    )
    app.include_router(docker_conversation_router, prefix="/api")
    with TestClient(app) as client:
        response = client.delete(f"/api/conversations/{conversation_id}")

    assert response.status_code == 200
    assert not runtime_dir.exists()
    assert not registry.provisioning.manifest_path(conversation_id).exists()
    assert not conversation_dir.exists()
    if head_state != "missing-repository":
        worktree_state = run_git_command(
            ["git", "worktree", "list", "--porcelain"], repository
        )
        assert str(worktree_root) not in worktree_state
        assert "prunable" not in worktree_state
        # The agent's commits stay reachable, as for a deleted local conversation.
        assert run_git_command(["git", "branch", "--list", branch], repository)
        assert run_git_command(["git", "branch", "--show-current"], sibling_root) == (
            "sibling"
        )


def test_cleanup_worktree_is_idempotent(tmp_path, monkeypatch):
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / "persistence"))
    repository = tmp_path / "repository"
    repository.mkdir()
    run_git_command(["git", "init", "-b", "main"], repository)
    run_git_command(["git", "config", "user.name", "Test User"], repository)
    run_git_command(["git", "config", "user.email", "test@example.com"], repository)
    run_git_command(["git", "commit", "--allow-empty", "-m", "initial"], repository)

    config = Config(
        conversations_path=tmp_path / "conversations",
        secret_key=SecretStr("outer-key"),
    )
    conversation_id = uuid4()
    registry = DockerConversationRegistry(config, ServerStores.from_config(config))
    identity = registry.provisioning.create(
        conversation_id, workspace_path=repository
    ).model_copy(update={"worktree_repository_path": repository})
    registry.provisioning.save(identity)
    worktree_root = (
        registry.provisioning.runtime_dir(conversation_id)
        / "worktrees"
        / str(conversation_id)
        / repository.name
    )
    worktree_root.parent.mkdir(parents=True)
    branch = f"openhands/{conversation_id}"
    run_git_command(
        ["git", "worktree", "add", "-b", branch, str(worktree_root), "main"],
        repository,
    )
    # A child conversation launched with worktree isolation in the container.
    child_root = worktree_root.parent.parent / str(uuid4()) / repository.name
    child_root.parent.mkdir(parents=True)
    run_git_command(
        ["git", "worktree", "add", "-b", "child", str(child_root), "main"],
        repository,
    )

    registry.cleanup_worktree(conversation_id)
    registry.cleanup_worktree(conversation_id)

    worktree_state = run_git_command(
        ["git", "worktree", "list", "--porcelain"], repository
    )
    assert str(worktree_root) not in worktree_state
    assert str(child_root) not in worktree_state
    assert "prunable" not in worktree_state
    assert run_git_command(["git", "branch", "--list", branch], repository)


def test_failed_delete_keeps_docker_ownership_until_state_is_removed(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / "persistence"))
    config = Config(
        conversations_path=tmp_path / "conversations",
        secret_key=SecretStr("outer-key"),
    )
    conversation_id = uuid4()
    registry = DockerConversationRegistry(config, ServerStores.from_config(config))
    registry.provisioning.create(conversation_id)
    conversation_dir = registry.conversation_dir(conversation_id)
    conversation_dir.mkdir(parents=True)
    (conversation_dir / "meta.json").write_text("{}")
    registry.stop = AsyncMock()
    original_rmtree = routers.safe_rmtree

    def fail_conversation_delete(path):
        if path == conversation_dir:
            raise OSError("state removal failed")
        original_rmtree(path)

    monkeypatch.setattr(routers, "safe_rmtree", fail_conversation_delete)
    app = FastAPI()
    add_domain_error_handler(app)
    service = AsyncMock()
    install_test_context(
        app, conversation_registry=registry, conversation_service=service
    )
    app.include_router(docker_conversation_router, prefix="/api")

    with TestClient(app, raise_server_exceptions=False) as client:
        response = client.delete(f"/api/conversations/{conversation_id}")

    assert response.status_code == 500
    assert (conversation_dir / "meta.json").is_file()
    assert registry.provisioning.manifest_path(conversation_id).is_file()


@pytest.mark.asyncio
async def test_delete_blocks_runtime_restart_while_container_stops(tmp_path):
    config = Config(
        conversations_path=tmp_path / "conversations",
        secret_key=SecretStr("outer-key"),
    )
    conversation_id = uuid4()
    registry = DockerConversationRegistry(config, ServerStores.from_config(config))
    registry.provisioning.create(conversation_id)
    conversation_dir = registry.conversation_dir(conversation_id)
    conversation_dir.mkdir(parents=True)
    (conversation_dir / "meta.json").write_text("{}")
    stop_started = asyncio.Event()
    allow_stop = asyncio.Event()

    async def stop(conversation_id):
        stop_started.set()
        await allow_stop.wait()

    registry.stop = stop

    deletion = asyncio.create_task(
        delete_conversation(
            conversation_id,
            conversation_registry=registry,
            conversation_service=AsyncMock(),
        )
    )
    await stop_started.wait()
    with pytest.raises(RuntimeError, match="Conversation is being deleted"):
        await registry.get_or_create(conversation_id)
    allow_stop.set()

    response = await deletion
    assert response.status_code == 200
    assert not registry.provisioning.manifest_path(conversation_id).exists()


@pytest.mark.asyncio
async def test_secret_updates_are_materialized_and_profile_scoped(
    tmp_path, monkeypatch
):
    config = Config(
        conversations_path=tmp_path / "conversations",
        secret_key=SecretStr("outer-key"),
    )
    registry = DockerConversationRegistry(config, ServerStores.from_config(config))
    conversation_id = uuid4()
    identity = registry.provisioning.create(conversation_id).model_copy(
        update={
            "launched_agent_profile": LaunchedAgentProfile(
                agent_profile_id=uuid4(), revision=1, secret_refs=["ALLOWED"]
            )
        }
    )
    registry.provisioning.save(identity)
    looked_up = []

    def get_value(secret):
        looked_up.append(secret.url)
        return f"resolved-{secret.url.rsplit('/', 1)[-1]}"

    monkeypatch.setattr(LookupSecret, "get_value", get_value)
    captured = {}

    async def container(*_args):
        return SimpleNamespace(host="http://inner", api_key="inner-key")

    async def proxy(*_args, **kwargs):
        captured.update(kwargs)
        return Response()

    monkeypatch.setattr(
        "openhands.agent_server.docker_runtime.routers._container", container
    )
    monkeypatch.setattr(
        "openhands.agent_server.docker_runtime.routers.proxy_http", proxy
    )
    payload = {
        "secrets": {
            name: LookupSecret(
                url=f"http://outer/api/settings/secrets/{name}"
            ).model_dump(mode="json", context={"expose_secrets": True})
            for name in ("ALLOWED", "DENIED")
        }
    }
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {
            "type": "http.request",
            "body": json.dumps(payload).encode(),
            "more_body": False,
        }

    service = AsyncMock()
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": f"/api/conversations/{conversation_id}/secrets",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
            "app": _app_with(registry, service),
        },
        receive,
    )
    await proxy_conversation(
        conversation_id,
        "secrets",
        request,
        conversation_registry=registry,
        conversation_service=service,
    )

    forwarded = UpdateSecretsRequest.model_validate_json(captured["body"])
    assert set(forwarded.secrets) == {"ALLOWED"}
    assert forwarded.secrets["ALLOWED"].get_value() == "resolved-ALLOWED"
    assert looked_up == ["http://outer/api/settings/secrets/ALLOWED"]
    service.refresh_persisted_conversation.assert_awaited_once_with(conversation_id)


def _docker_start_app(
    tmp_path, monkeypatch
) -> tuple[FastAPI, DockerConversationRegistry]:
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / "persistence"))
    config = Config(
        conversations_path=tmp_path / "conversations",
        workspace_path=tmp_path / "workspaces",
        secret_key=SecretStr("outer-key"),
    )
    registry = DockerConversationRegistry(config, ServerStores.from_config(config))
    app = FastAPI()
    add_domain_error_handler(app)
    service = AsyncMock()
    install_test_context(
        app, conversation_registry=registry, conversation_service=service
    )
    app.include_router(docker_conversation_router, prefix="/api")
    return app, registry


@pytest.mark.parametrize("existing", [False, True])
def test_a_rejected_start_stops_only_a_container_it_created(
    tmp_path, monkeypatch, existing
):
    app, registry = _docker_start_app(tmp_path, monkeypatch)
    conversation_id = uuid4()
    if existing:
        registry.provisioning.create(conversation_id)
        conversation_dir = registry.conversation_dir(conversation_id)
        conversation_dir.mkdir(parents=True, exist_ok=True)
        (conversation_dir / "meta.json").write_text("{}")
    stopped = []

    async def get_or_create(_conversation_id):
        return SimpleNamespace(host="http://inner", api_key="inner-key")

    async def stop(stopped_id):
        stopped.append(stopped_id)

    async def post(self, url, **kwargs):
        return httpx.Response(500, request=httpx.Request("POST", url))

    monkeypatch.setattr(registry, "get_or_create", get_or_create)
    monkeypatch.setattr(registry, "stop", stop)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)

    with TestClient(app) as client:
        response = client.post(
            "/api/conversations",
            json={
                "conversation_id": str(conversation_id),
                "agent": {"kind": "Agent", "llm": {"model": "test"}},
            },
        )

    assert response.status_code == 500
    assert stopped == ([] if existing else [conversation_id])
    assert not registry.has_active_leases(conversation_id)


@pytest.mark.asyncio
async def test_failed_child_does_not_pin_or_reuse_a_managed_workspace(
    tmp_path, monkeypatch
):
    _, registry = _docker_start_app(tmp_path, monkeypatch)
    parent, child = uuid4(), uuid4()
    registry.provisioning.create(parent)
    registry.conversation_dir(parent).mkdir(parents=True)
    (registry.conversation_dir(parent) / "meta.json").write_text("{}")
    body = {
        "conversation_id": str(child),
        "parent_conversation_id": str(parent),
        "agent": {"kind": "Agent", "llm": {"model": "test"}},
    }
    accepted = False

    async def get_or_create(_conversation_id):
        async with registry.runtime_idle(parent) as idle:
            assert not idle
        return SimpleNamespace(host="http://inner", api_key="inner-key")

    async def post(self, url, **kwargs):
        if accepted:
            registry.conversation_dir(child).mkdir(parents=True)
            (registry.conversation_dir(child) / "meta.json").write_text("{}")
        return httpx.Response(201 if accepted else 422)

    monkeypatch.setattr(registry, "get_or_create", get_or_create)
    monkeypatch.setattr(registry, "stop", AsyncMock())
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    status, _, _ = await routers.start_docker_conversation(body, registry)
    assert status == 422
    assert not registry.has_active_leases(child)
    async with registry.runtime_idle(parent) as idle:
        assert idle

    # A failed attempt may leave credentials for retry, never an entitlement
    # to start an unrelated conversation in the original parent's checkout.
    with pytest.raises(Unprocessable, match="cannot change parents"):
        await routers.start_docker_conversation(
            dict(body, parent_conversation_id=None), registry
        )
    accepted = True
    status, _, _ = await routers.start_docker_conversation(body, registry)
    assert status == 201
    accepted = False
    status, _, _ = await routers.start_docker_conversation(body, registry)
    assert status == 422
    assert not registry.has_active_leases(child)
    async with registry.runtime_idle(parent) as idle:
        assert not idle
    assert registry.provisioning.load(child).parent_conversation_id == parent


def test_docker_child_inherits_parent_checkout_and_keeps_its_own_state(
    tmp_path, monkeypatch
):
    app, registry = _docker_start_app(tmp_path, monkeypatch)
    parent, child = uuid4(), uuid4()
    checkout = tmp_path / "checkout"
    registry.provisioning.create(parent, checkout)
    registry.conversation_dir(parent).mkdir(parents=True)
    (registry.conversation_dir(parent) / "meta.json").write_text("{}")
    forwarded = []

    async def post(self, url, **kwargs):
        forwarded.append(kwargs["json"])
        return httpx.Response(201, json={"id": str(child)})

    monkeypatch.setattr(
        registry,
        "get_or_create",
        AsyncMock(
            return_value=SimpleNamespace(host="http://inner", api_key="inner-key")
        ),
    )
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    with TestClient(app) as client:
        response = client.post(
            "/api/conversations",
            json={
                "conversation_id": str(child),
                "parent_conversation_id": str(parent),
                "agent": {"kind": "Agent", "llm": {"model": "test"}},
            },
        )
    assert response.status_code == 201
    assert registry.workspace_dir(child) == checkout
    assert registry.provisioning.load(child).parent_conversation_id == parent
    assert registry.conversation_dir(child) != registry.conversation_dir(parent)
    assert forwarded[0]["parent_conversation_id"].replace("-", "") == parent.hex
    assert forwarded[0]["workspace"]["working_dir"] == "/workspace"


@pytest.mark.parametrize("invalid", ["unknown", "self", "different", "expired"])
def test_docker_rejects_invalid_parent_before_provisioning(
    tmp_path, monkeypatch, invalid
):
    app, registry = _docker_start_app(tmp_path, monkeypatch)
    child = uuid4()
    parent = child if invalid == "self" else uuid4()
    payload = {
        "conversation_id": str(child),
        "parent_conversation_id": str(parent),
        "agent": {"kind": "Agent", "llm": {"model": "test"}},
    }
    if invalid in ("different", "expired"):
        registry.provisioning.create(parent)
        registry.conversation_dir(parent).mkdir(parents=True)
        (registry.conversation_dir(parent) / "meta.json").write_text("{}")
        if invalid == "different":
            payload["workspace"] = {"working_dir": str(tmp_path / "different")}
        else:
            registry.expired_marker(parent).write_text("{}")

    start = AsyncMock(side_effect=AssertionError("must not launch"))
    monkeypatch.setattr(registry, "get_or_create", start)
    monkeypatch.setattr(registry, "stop", AsyncMock())
    with TestClient(app) as client:
        response = client.post("/api/conversations", json=payload)
    assert response.status_code == 422
    start.assert_not_awaited()
    assert not registry.provisioning.manifest_path(child).exists()


def test_a_successful_start_returns_the_inner_status_and_releases_its_lease(
    tmp_path, monkeypatch
):
    app, registry = _docker_start_app(tmp_path, monkeypatch)
    conversation_id = uuid4()

    async def get_or_create(_conversation_id):
        return SimpleNamespace(host="http://inner", api_key="inner-key")

    async def post(self, url, **kwargs):
        return httpx.Response(
            201,
            json={"id": str(conversation_id)},
            request=httpx.Request("POST", url),
        )

    monkeypatch.setattr(registry, "get_or_create", get_or_create)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)

    with TestClient(app) as client:
        response = client.post(
            "/api/conversations",
            json={
                "conversation_id": str(conversation_id),
                "agent": {"kind": "Agent", "llm": {"model": "test"}},
            },
        )

    assert response.status_code == 201
    assert response.json()["id"] == str(conversation_id)
    assert not registry.has_active_leases(conversation_id)
    service = server_context_of(app).conversation_service
    assert isinstance(service, AsyncMock)
    service.refresh_persisted_conversation.assert_awaited_once_with(conversation_id)


def test_a_symlinked_conversation_dir_is_rejected(tmp_path, monkeypatch):
    app, registry = _docker_start_app(tmp_path, monkeypatch)
    conversation_id = uuid4()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    registry.config.conversations_path.mkdir(parents=True, exist_ok=True)
    (registry.config.conversations_path / conversation_id.hex).symlink_to(elsewhere)

    with TestClient(app) as client:
        response = client.post(
            "/api/conversations",
            json={
                "conversation_id": str(conversation_id),
                "agent": {"kind": "Agent", "llm": {"model": "test"}},
            },
        )

    assert response.status_code == 422


def test_a_retried_start_records_the_latest_container_options(tmp_path, monkeypatch):
    app, registry = _docker_start_app(tmp_path, monkeypatch)
    conversation_id = uuid4()

    async def get_or_create(_conversation_id):
        return SimpleNamespace(host="http://inner", api_key="inner-key")

    async def post(self, url, **kwargs):
        return httpx.Response(500, request=httpx.Request("POST", url))

    monkeypatch.setattr(registry, "get_or_create", get_or_create)
    monkeypatch.setattr(registry, "stop", AsyncMock())
    monkeypatch.setattr(httpx.AsyncClient, "post", post)

    with TestClient(app) as client:
        # The first start is saved but fails in the container, so the retry
        # may still change the options.
        for container in ({"memory": "2g"}, {"memory": "4g", "browser": False}):
            response = client.post(
                "/api/conversations",
                json={
                    "conversation_id": str(conversation_id),
                    "agent": {"kind": "Agent", "llm": {"model": "test"}},
                    "container": container,
                },
            )
            assert response.status_code == 500

    assert registry.provisioning.load(
        conversation_id
    ).container == ConversationContainerOptions(memory="4g", browser=False)


def test_invalid_container_options_are_rejected(tmp_path, monkeypatch):
    app, registry = _docker_start_app(tmp_path, monkeypatch)
    conversation_id = uuid4()

    with TestClient(app) as client:
        response = client.post(
            "/api/conversations",
            json={
                "conversation_id": str(conversation_id),
                "agent": {"kind": "Agent", "llm": {"model": "test"}},
                "container": {"cpus": 0},
            },
        )

    assert response.status_code == 422
    assert registry.provisioning.load_optional(conversation_id) is None


@pytest.mark.asyncio
async def test_expiration_is_independent_of_archive_and_unarchive(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / "persistence"))
    config = Config(
        conversations_path=tmp_path / "conversations",
        workspace_path=tmp_path / "workspaces",
        secret_key=SecretStr("outer-key"),
        conversation_storage_retention_days=1,
    )
    registry = DockerConversationRegistry(config, ServerStores.from_config(config))
    conversation_id = uuid4()
    identity = registry.provisioning.create(conversation_id)
    workspace = identity.workspace_path
    (workspace / "main.py").write_text("print('retained until expiry')")
    directory = registry.conversation_dir(conversation_id)
    directory.mkdir(parents=True)
    stored = StoredConversation(
        id=conversation_id,
        workspace=LocalWorkspace(working_dir=str(workspace)),
        confirmation_policy=NeverConfirm(),
    )
    (directory / "meta.json").write_text(stored.model_dump_json())
    state = directory / "base_state.json"
    state.write_text(
        ConversationState(
            id=conversation_id,
            agent=Agent(llm=LLM(model="test-model"), tools=[]),
            workspace=stored.workspace,
            confirmation_policy=stored.confirmation_policy,
        ).model_dump_json()
    )
    old = time.time() - 2 * 86400
    os.utime(state, (old, old))

    def reject_container_start(_):
        pytest.fail("expired runtime must never start a container")

    monkeypatch.setattr(registry, "_build_container", reject_container_start)
    app = FastAPI()
    add_domain_error_handler(app)
    app.include_router(conversation_catalog_router, prefix="/api")
    app.add_api_route("/api/conversations/{conversation_id}", get_conversation)
    app.include_router(event_read_router, prefix="/api")
    app.include_router(docker_conversation_router, prefix="/api")
    service = ConversationService(conversations_dir=config.conversations_path)
    registry.configure_service(service)
    async with service:
        install_test_context(
            app, conversation_registry=registry, conversation_service=service
        )
        await registry.reclaimer.run_pass()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            info = (await client.get(f"/api/conversations/{conversation_id}")).json()
            assert info["archived_at"] is None
            assert info["runtime_info"]["can_resume"] is False
            assert info["runtime_info"]["runtime_error"]["code"] == "runtime_expired"
            assert not workspace.exists()
            active = (await client.get("/api/conversations/search")).json()["items"]
            assert [item["id"] for item in active] == [str(conversation_id)]

            archived = await client.post(
                f"/api/conversations/{conversation_id}/archive"
            )
            assert archived.status_code == 200
            assert archived.json()["archived_at"] is not None
            assert (await client.get("/api/conversations/search")).json()["items"] == []
            archived_items = (
                await client.get("/api/conversations/search", params={"archived": True})
            ).json()["items"]
            assert [item["id"] for item in archived_items] == [str(conversation_id)]

            restored = await client.post(
                f"/api/conversations/{conversation_id}/unarchive"
            )
            assert restored.status_code == 200
            assert restored.json()["archived_at"] is None
            assert restored.json()["runtime_info"] == info["runtime_info"]
            for path in ("runtime/resume", "runtime/reprovision"):
                response = await client.post(
                    f"/api/conversations/{conversation_id}/{path}"
                )
                assert response.status_code == 410
                assert "expired" in response.json()["detail"].lower()
            history = await client.get(
                f"/api/conversations/{conversation_id}/events/search"
            )
            assert history.status_code == 200
            assert not workspace.exists()
            assert (
                await client.delete(f"/api/conversations/{conversation_id}")
            ).status_code == 200
            assert (
                await client.get(f"/api/conversations/{conversation_id}")
            ).status_code == 404


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize(
    ("feature", "tail", "body"),
    [
        ("ask_user", "user_input/a/answer", {"action": "decline"}),
        ("ask_user", "ask_user/answer", {"ask_id": "a", "option_index": 0}),
    ],
)
def test_features_follow_the_host_switch_before_reaching_the_runtime(
    tmp_path, monkeypatch, enabled, feature, tail, body
):
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / "persistence"))
    config = Config(
        conversations_path=tmp_path / "conversations",
        secret_key=SecretStr("outer-key"),
    )

    def apply(settings: PersistedSettings) -> PersistedSettings:
        settings.experimental_features = {feature: enabled}
        return settings

    stores = ServerStores.from_config(config)
    stores.settings.update(apply)
    app = FastAPI()
    add_domain_error_handler(app)
    install_test_context(
        app,
        conversation_registry=DockerConversationRegistry(config, stores),
        conversation_service=AsyncMock(),
    )
    app.include_router(docker_conversation_router, prefix="/api")
    conversation_id = uuid4()
    forwarded = []

    async def container(*_args):
        return SimpleNamespace(host="http://inner", api_key="inner-key")

    async def proxy(*_args, **kwargs):
        forwarded.append(kwargs["upstream_path"])
        return Response()

    monkeypatch.setattr(
        "openhands.agent_server.docker_runtime.routers._container", container
    )
    monkeypatch.setattr(
        "openhands.agent_server.docker_runtime.routers.proxy_http", proxy
    )

    with TestClient(app) as client:
        response = client.post(
            f"/api/conversations/{conversation_id}/{tail}", json=body
        )

    if enabled:
        assert response.status_code == 200
        assert forwarded == [f"/api/conversations/{conversation_id}/{tail}"]
    else:
        assert response.status_code == 409
        assert forwarded == []


@pytest.fixture
def docker_socket_app(tmp_path, monkeypatch, es384):
    config = Config(
        conversations_path=tmp_path / "conversations",
        secret_key=SecretStr("outer-secret"),
        session_api_keys=["outer-key"],
        auth_public_keys=[es384.public_key_config()],
    )
    app = FastAPI()
    registry = DockerConversationRegistry(config, ServerStores.from_config(config))
    install_test_context(
        app, conversation_registry=registry, conversation_service=AsyncMock()
    )
    app.include_router(docker_sockets_router)
    app.include_router(docker_session_sockets_router)
    bridged = []

    async def container(*_args):
        return SimpleNamespace(host="http://inner", api_key="inner-key")

    async def bridge(websocket, workspace, *, upstream_path):
        bridged.append(upstream_path)
        await websocket.close()

    monkeypatch.setattr(routers, "_container", container)
    monkeypatch.setattr(routers, "bridge_websocket", bridge)
    return TestClient(app), bridged


def test_docker_events_socket_bridges_after_jwt_first_message(docker_socket_app, es384):
    client, bridged = docker_socket_app
    conversation_id = uuid4()

    with client.websocket_connect(f"/sockets/events/{conversation_id}") as ws:
        ws.send_json({"type": "auth", "token": es384.token()})
        ws.receive()

    assert bridged == [f"/sockets/events/{conversation_id}"]


def test_docker_events_socket_rejects_bad_jwt_without_reaching_the_container(
    docker_socket_app, es384
):
    client, bridged = docker_socket_app

    with client.websocket_connect(f"/sockets/events/{uuid4()}") as ws:
        ws.send_json({"type": "auth", "token": es384.token(scope="init")})
        assert ws.receive()["code"] == 4001

    assert bridged == []


def test_docker_session_socket_accepts_session_key_first_message(docker_socket_app):
    client, bridged = docker_socket_app
    conversation_id = uuid4()

    with client.websocket_connect(f"/sockets/session/{conversation_id}") as ws:
        ws.send_json({"type": "auth", "session_api_key": "outer-key"})
        ws.receive()

    assert bridged == [f"/sockets/session/{conversation_id}"]
