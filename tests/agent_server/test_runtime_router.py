import asyncio
import os
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute

from openhands.agent_server.api import create_app
from openhands.agent_server.bash_service import BashEventService
from openhands.agent_server.config import Config
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.dependencies import get_vscode_service
from openhands.agent_server.runtime_router import create_runtime_router
from openhands.agent_server.server_context import server_context_of
from openhands.agent_server.vscode_service import VSCodeService
from tests.agent_server.conftest import update_test_context


def _conversation_service(app: FastAPI) -> ConversationService:
    service = server_context_of(app).conversation_service
    assert service is not None
    return service


@pytest.fixture
async def runtime_client(tmp_path):
    config = Config(
        conversations_path=tmp_path / "conversations",
        workspace_root=tmp_path,
        session_api_keys=["runtime-route-test-key"],
    )
    app = create_app(config)
    async with ConversationService(
        conversations_dir=config.conversations_path
    ) as service:
        update_test_context(
            app,
            conversation_service=service,
            bash_event_service=BashEventService(tmp_path / "global-bash"),
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://test",
            headers={"X-Session-API-Key": "runtime-route-test-key"},
        ) as client:
            yield client, app


async def _create(client, directory):
    response = await client.post(
        "/api/conversations",
        json={
            "workspace": {"working_dir": str(directory)},
            "agent": {
                "kind": "Agent",
                "llm": {"model": "openai/test", "usage_id": "test"},
            },
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


@pytest.mark.asyncio
async def test_local_runtime_workspace_and_terminal_context(runtime_client, tmp_path):
    client, _ = runtime_client
    first_dir, second_dir = tmp_path / "first", tmp_path / "second"
    first = await _create(client, first_dir)
    second = await _create(client, second_dir)
    prefix = f"/api/conversations/{first}"
    other = f"/api/conversations/{second}"
    result = await client.post(
        prefix + "/bash/execute_bash_command",
        json={"command": "pwd; printf first > marker"},
    )
    assert result.status_code == 200, result.text
    assert str(first_dir) in result.json()["stdout"]
    assert (first_dir / "marker").read_text() == "first"
    assert not (second_dir / "marker").exists()
    history = await client.get(other + "/bash/bash_events/search")
    assert history.json()["items"] == []
    wrong_cwd = await client.post(
        other + "/bash/execute_bash_command",
        json={"command": "pwd", "cwd": str(first_dir)},
    )
    assert wrong_cwd.status_code == 422
    own_file = await client.get(
        prefix + "/file/download", params={"path": str(first_dir / "marker")}
    )
    assert own_file.text == "first"
    wrong_file = await client.get(
        other + "/file/download", params={"path": str(first_dir / "marker")}
    )
    assert wrong_file.status_code == 422
    relative_file = await client.get(
        prefix + "/file/download", params={"path": "marker"}
    )
    assert relative_file.status_code == 422
    legacy = await client.get(
        "/api/file/download", params={"path": str(first_dir / "marker")}
    )
    assert legacy.text == "first"
    missing = await client.get(
        f"/api/conversations/{uuid4()}/git/changes", params={"path": str(first_dir)}
    )
    assert missing.status_code == 404
    unauthorized = await client.get(
        prefix + "/bash/bash_events/search", headers={"X-Session-API-Key": "wrong"}
    )
    assert unauthorized.status_code == 401
    info = (await client.get("/server_info")).json()
    assert info["conversation_runtime"] == "local"
    assert "conversation_runtime_routes_v1" in info["capabilities"]


def test_canonical_runtime_openapi_preserves_methods_and_schemas():
    schema = create_app(Config()).openapi()
    paths = schema["paths"]
    for resource, method, endpoint in [
        ("bash", "post", "execute_bash_command"),
        ("file", "get", "download"),
        ("git", "get", "changes"),
        ("vscode", "get", "url"),
    ]:
        operation = paths[
            f"/api/conversations/{{runtime_conversation_id}}/{resource}/{endpoint}"
        ][method]
        assert any(
            p["in"] == "path" and p["name"] == "runtime_conversation_id"
            for p in operation["parameters"]
        )
        assert operation["responses"]["200"]
    assert not any("runtime_conversation_id}/mcp" in path for path in paths)
    for endpoint in ("download", "archive", "download-trajectory/{conversation_id}"):
        content = paths[
            f"/api/conversations/{{runtime_conversation_id}}/file/{endpoint}"
        ]["get"]["responses"]["200"]["content"]
        assert "application/json" not in content
        assert (
            "application/json"
            in paths[f"/api/file/{endpoint}"]["get"]["responses"]["200"]["content"]
        )
        assert content["application/octet-stream"]["schema"] == {
            "type": "string",
            "format": "binary",
        }


@pytest.mark.asyncio
async def test_conversation_close_stops_runtime_terminal(runtime_client, tmp_path):
    client, app = runtime_client
    root = tmp_path / "workspace"
    cid = await _create(client, root)
    response = await client.post(
        f"/api/conversations/{cid}/bash/start_bash_command",
        json={"command": "echo $$ > pid; sleep 60"},
    )
    assert response.status_code == 200
    async with asyncio.timeout(5):
        while not (root / "pid").exists():
            await asyncio.sleep(0.01)
    pid = int((root / "pid").read_text())
    service = await _conversation_service(app).get_event_service(UUID(cid))
    assert service is not None
    await service.close()
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


@pytest.mark.asyncio
async def test_scoped_vscode_defaults_to_conversation_workspace(
    runtime_client, tmp_path, monkeypatch
):
    client, app = runtime_client
    root = tmp_path / "workspace"
    cid = await _create(client, root)
    service = VSCodeService(port=18765)
    app.dependency_overrides[get_vscode_service] = lambda: service
    response = await client.get(f"/api/conversations/{cid}/vscode/url")
    assert response.status_code == 200, response.text
    assert response.json()["url"] == service.get_vscode_url(workspace_dir=str(root))


@pytest.mark.asyncio
async def test_scoped_vscode_reports_a_disabled_editor(runtime_client, tmp_path):
    client, app = runtime_client
    cid = await _create(client, tmp_path / "workspace")
    app.dependency_overrides[get_vscode_service] = lambda: None
    response = await client.get(f"/api/conversations/{cid}/vscode/url")
    assert response.status_code == 503, response.text


def test_runtime_routes_are_registered_with_dispatch_adapter():
    class CustomRuntimeRoute(APIRoute):
        pass

    router = create_runtime_router(CustomRuntimeRoute)
    assert router.routes
    assert all(isinstance(route, CustomRuntimeRoute) for route in router.routes)


@pytest.mark.asyncio
async def test_concurrent_runtime_requests_share_event_loop_bash_service(
    runtime_client, tmp_path, monkeypatch
):
    import openhands.agent_server.dependencies as dependencies

    client, app = runtime_client
    cid = await _create(client, tmp_path / "workspace")
    instances = []
    loop = asyncio.get_running_loop()

    def create_service(*args, **kwargs):
        assert asyncio.get_running_loop() is loop
        service = BashEventService(*args, **kwargs)
        instances.append(service)
        return service

    monkeypatch.setattr(dependencies, "BashEventService", create_service)
    responses = await asyncio.gather(
        *(
            client.get(f"/api/conversations/{cid}/bash/bash_events/search")
            for _ in range(8)
        )
    )
    assert all(response.status_code == 200 for response in responses)
    event_service = await _conversation_service(app).get_event_service(UUID(cid))
    assert event_service is not None
    assert instances == [event_service.bash_event_service]


@pytest.mark.asyncio
async def test_scoped_bash_routes_reject_malformed_conversation_id(runtime_client):
    client, app = runtime_client
    prefix = "/api/conversations/{runtime_conversation_id}/bash/"
    routes = [
        route
        for route in app.routes
        if isinstance(route, APIRoute) and route.path.startswith(prefix)
    ]
    assert len(routes) == 7
    for route in routes:
        path = route.path.replace("{runtime_conversation_id}", "not-a-uuid")
        path = path.replace("{event_id}", "x").replace("{command_id}", "x")
        for method in route.methods:
            response = await client.request(method, path)
            assert response.status_code == 422, (method, path, response.text)
            locs = [error["loc"] for error in response.json()["detail"]]
            assert ["path", "runtime_conversation_id"] in locs, response.text


@pytest.mark.asyncio
async def test_runtime_upload_onto_directory_or_under_file_is_400(
    runtime_client, tmp_path
):
    client, _ = runtime_client
    workspace = tmp_path / "upload-ws"
    prefix = f"/api/conversations/{await _create(client, workspace)}"
    (workspace / "is-a-dir").mkdir(parents=True)
    (workspace / "a-file.txt").write_bytes(b"keep me")

    for target, detail in (
        ("is-a-dir", "Path is a directory"),
        ("a-file.txt/child.txt", "A parent of the path is not a directory"),
    ):
        response = await client.post(
            prefix + "/file/upload",
            params={"path": str(workspace / target)},
            files={"file": ("test.txt", b"content", "text/plain")},
        )
        assert response.status_code == 400, response.text
        assert response.json()["detail"] == detail
    assert (workspace / "is-a-dir").is_dir()
    assert (workspace / "a-file.txt").read_bytes() == b"keep me"
