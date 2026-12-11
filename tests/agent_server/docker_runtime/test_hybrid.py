import json
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from openhands.agent_server.api import create_app
from openhands.agent_server.config import Config
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.dependencies import get_conversation_service
from openhands.agent_server.docker_runtime.hybrid import (
    HybridConversationRegistry,
    RuntimeDispatchMiddleware,
)
from openhands.agent_server.docker_runtime.registry import DockerConversationRegistry
from openhands.agent_server.persistence import ServerStores
from openhands.agent_server.server_context import server_context_of
from tests.agent_server.conftest import install_test_context, update_test_context


def _app_with(registry: HybridConversationRegistry) -> FastAPI:
    """An app whose server context holds ``registry``."""
    app = FastAPI()
    install_test_context(app, conversation_registry=registry)
    return app


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / "persistence"))
    return Config(
        conversation_runtime_selectable=True,
        conversations_path=tmp_path / "conversations",
        workspace_path=tmp_path / "workspaces",
        secret_key=SecretStr("outer-key"),
    )


def test_selectable_mode_serves_both_runtimes(config):
    app = create_app(config)
    registry = server_context_of(app).conversation_registry
    assert isinstance(registry, HybridConversationRegistry)
    paths = [getattr(route, "path", "") for route in app.routes]
    assert any(
        p.startswith("/api/conversations/{runtime_conversation_id}/") for p in paths
    )
    assert "/api/conversations/{conversation_id}/events" in paths
    assert "/api/_docker/conversations/{conversation_id}/{tail:path}" in paths
    assert "/api/_docker/conversations" in paths
    assert "/sockets/events/{conversation_id}" in paths
    assert "/_docker/sockets/events/{conversation_id}" in paths

    info = TestClient(app).get("/server_info").json()
    assert info["available_conversation_runtimes"] == ["local", "docker"]


@pytest.mark.parametrize("selectable", [False, True])
def test_manual_archive_refuses_docker_conversations(config, selectable, monkeypatch):
    config = config.model_copy(
        update={
            "conversation_runtime": "docker",
            "conversation_runtime_selectable": selectable,
        }
    )
    app = create_app(config)
    registry = server_context_of(app).conversation_registry
    assert isinstance(registry, DockerConversationRegistry)
    conversation_id = uuid4()
    registry.provisioning.create(conversation_id)
    app.dependency_overrides[get_conversation_service] = lambda: AsyncMock()
    get_or_create = AsyncMock(side_effect=AssertionError("Archive reached Docker"))
    monkeypatch.setattr(registry, "get_or_create", get_or_create)

    response = TestClient(app).post(f"/api/conversations/{conversation_id}/archive")

    get_or_create.assert_not_awaited()
    assert response.status_code == 501
    assert registry.runtime_info(conversation_id).can_resume


@pytest.mark.asyncio
async def test_manual_archive_of_local_conversation_in_selectable_mode(config):
    config = config.model_copy(update={"conversation_runtime": "docker"})
    app = create_app(config)
    async with ConversationService(
        conversations_dir=config.conversations_path, enable_browser=False
    ) as service:
        context = update_test_context(app, conversation_service=service)
        context.conversation_registry.configure_service(service)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            request = {
                "workspace": {"working_dir": str(config.workspace_path)},
                "agent": {"kind": "Agent", "llm": {"model": "openai/test"}},
            }
            response = await client.post(
                "/api/conversations", json={**request, "conversation_runtime": "local"}
            )
            assert response.status_code == 201, response.text
            conversation_id = response.json()["id"]
            prefix = f"/api/conversations/{conversation_id}"
            assert (await client.post(f"{prefix}/archive")).status_code == 200
            assert (await client.get(f"{prefix}/runtime")).json()["can_resume"] is False
            assert (await client.get(f"{prefix}/events/search")).status_code == 200
            send = await client.post(
                f"{prefix}/events",
                json={"role": "user", "content": [{"type": "text", "text": "hello"}]},
            )
            assert send.status_code == 410
            for selection in ({}, {"conversation_runtime": "docker"}):
                resumed = await client.post(
                    "/api/conversations",
                    json={**request, "conversation_id": conversation_id, **selection},
                )
                assert resumed.status_code == 410, resumed.text
            registry = context.conversation_registry
            assert isinstance(registry, HybridConversationRegistry)
            assert not registry.is_docker(UUID(conversation_id))


async def _dispatch(registry, scope, body=b""):
    seen = {}

    async def app(scope, receive, send):
        seen["path"] = scope["path"]
        message = await receive()
        seen["body"] = message.get("body", b"")

    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}

    scope = {
        "root_path": "",
        "app": _app_with(registry),
        **scope,
    }
    await RuntimeDispatchMiddleware(app)(scope, receive, None)  # type: ignore[arg-type]
    return seen


@pytest.mark.asyncio
async def test_dispatch_routes_conversations_by_runtime(config):
    registry = HybridConversationRegistry(config, ServerStores.from_config(config))
    docker_id, local_id = uuid4(), uuid4()
    registry.provisioning.create(docker_id)

    def http(method, path):
        return {"type": "http", "method": method, "path": path}

    seen = await _dispatch(
        registry, http("POST", f"/api/conversations/{docker_id}/events")
    )
    assert seen["path"] == f"/api/_docker/conversations/{docker_id}/events"
    seen = await _dispatch(
        registry, http("POST", f"/api/conversations/{local_id}/events")
    )
    assert seen["path"] == f"/api/conversations/{local_id}/events"
    # The bare GET is the shared catalog record.
    seen = await _dispatch(registry, http("GET", f"/api/conversations/{docker_id}"))
    assert seen["path"] == f"/api/conversations/{docker_id}"
    seen = await _dispatch(registry, http("DELETE", f"/api/conversations/{docker_id}"))
    assert seen["path"] == f"/api/_docker/conversations/{docker_id}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "uuid_format",
    [
        pytest.param("{{{}}}", id="braced"),
        pytest.param("urn:uuid:{}", id="urn"),
    ],
)
async def test_dispatch_routes_fastapi_uuid_forms(config, uuid_format):
    registry = HybridConversationRegistry(config, ServerStores.from_config(config))
    docker_id = uuid4()
    registry.provisioning.create(docker_id)
    path_id = uuid_format.format(docker_id)

    for method, suffix in (("POST", "/run"), ("DELETE", "")):
        path = f"/api/conversations/{path_id}{suffix}"
        seen = await _dispatch(
            registry, {"type": "http", "method": method, "path": path}
        )
        assert seen["path"] == f"/api/_docker/conversations/{path_id}{suffix}"


@pytest.mark.asyncio
async def test_dispatch_leaves_invalid_uuid_for_route_validation(config):
    registry = HybridConversationRegistry(config, ServerStores.from_config(config))
    path = "/api/conversations/not-a-uuid/run"
    seen = await _dispatch(registry, {"type": "http", "method": "POST", "path": path})
    assert seen["path"] == path

    path = "/sockets/events/not-a-uuid"
    seen = await _dispatch(registry, {"type": "websocket", "path": path})
    assert seen["path"] == path


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("default", "requested", "expected"),
    [
        ("local", None, "/api/conversations"),
        ("local", "docker", "/api/_docker/conversations"),
        ("docker", None, "/api/_docker/conversations"),
        ("docker", "local", "/api/conversations"),
    ],
)
async def test_dispatch_start_uses_requested_runtime(
    config, default, requested, expected
):
    config = config.model_copy(update={"conversation_runtime": default})
    registry = HybridConversationRegistry(config, ServerStores.from_config(config))
    body = json.dumps(
        {"conversation_runtime": requested} if requested else {"x": 1}
    ).encode()
    seen = await _dispatch(
        registry, {"type": "http", "method": "POST", "path": "/api/conversations"}, body
    )
    assert seen == {"path": expected, "body": body}


@pytest.mark.asyncio
async def test_dispatch_start_resumes_existing_docker_conversation(config):
    config = config.model_copy(update={"conversation_runtime": "local"})
    registry = HybridConversationRegistry(config, ServerStores.from_config(config))
    docker_id = uuid4()
    registry.provisioning.create(docker_id)
    body = json.dumps({"conversation_id": str(docker_id)}).encode()
    seen = await _dispatch(
        registry, {"type": "http", "method": "POST", "path": "/api/conversations"}, body
    )
    assert seen == {"path": "/api/_docker/conversations", "body": body}


def test_start_existing_docker_conversation_as_local_is_rejected(config):
    app = create_app(config.model_copy(update={"conversation_runtime": "local"}))
    docker_id = uuid4()
    registry = server_context_of(app).conversation_registry
    assert isinstance(registry, HybridConversationRegistry)
    registry.provisioning.create(docker_id)
    app.dependency_overrides[get_conversation_service] = lambda: AsyncMock()
    response = TestClient(app).post(
        "/api/conversations",
        json={"conversation_id": str(docker_id), "conversation_runtime": "local"},
    )
    assert response.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "uuid_format",
    [
        pytest.param("{}", id="canonical"),
        pytest.param("{{{}}}", id="braced"),
        pytest.param("urn:uuid:{}", id="urn"),
    ],
)
async def test_dispatch_routes_docker_sockets(config, uuid_format):
    registry = HybridConversationRegistry(config, ServerStores.from_config(config))
    docker_id = uuid4()
    registry.provisioning.create(docker_id)
    path_id = uuid_format.format(docker_id)
    seen = await _dispatch(
        registry, {"type": "websocket", "path": f"/sockets/events/{path_id}"}
    )
    assert seen["path"] == f"/_docker/sockets/events/{path_id}"
