"""Route binding of the Canvas App backend bridge: which upstream path is proxied."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from fastapi import FastAPI, Request, Response, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from openhands.agent_server import canvas_extensions_bridge_router as bridge_router
from openhands.agent_server.api import add_domain_error_handler
from openhands.agent_server.canvas_extensions.bridge import AppBackendSessionResponse
from openhands.agent_server.config import Config
from tests.agent_server.conftest import Issuer, bearer, install_test_context


APP_NAME = "demo-app"


@pytest.fixture
def proxied(monkeypatch: pytest.MonkeyPatch) -> tuple[TestClient, list[str]]:
    paths: list[str] = []

    async def fake_http(
        request: Request, extension_name: str, path: str, config: Config
    ) -> Response:
        paths.append(path)
        return Response(status_code=204)

    async def fake_websocket(
        websocket: WebSocket, extension_name: str, path: str, config: Config
    ) -> None:
        paths.append(path)
        await websocket.close(code=1011)

    monkeypatch.setattr(bridge_router, "proxy_app_backend_http", fake_http)
    monkeypatch.setattr(bridge_router, "proxy_app_backend_websocket", fake_websocket)
    app = FastAPI()
    add_domain_error_handler(app)
    install_test_context(app)
    app.include_router(bridge_router.app_backend_bridge_router)
    return TestClient(app), paths


@pytest.mark.parametrize(
    ("url", "expected_path"),
    [
        (f"/app-backends/{APP_NAME}?path=echo", ""),
        (f"/app-backends/{APP_NAME}?path=..", ""),
        (f"/app-backends/{APP_NAME}/?path=echo", ""),
        (f"/app-backends/{APP_NAME}/echo?path=other", "echo"),
    ],
)
@pytest.mark.parametrize("method", ["GET", "POST"])
def test_http_path_comes_from_url_path_not_query(
    proxied: tuple[TestClient, list[str]], method: str, url: str, expected_path: str
) -> None:
    client, paths = proxied

    assert client.request(method, url).status_code == 204
    assert paths == [expected_path]


@pytest.mark.parametrize(
    ("url", "expected_path"),
    [
        (f"/app-backends/{APP_NAME}?path=ws", ""),
        (f"/app-backends/{APP_NAME}/ws?path=other", "ws"),
    ],
)
def test_websocket_path_comes_from_url_path_not_query(
    proxied: tuple[TestClient, list[str]], url: str, expected_path: str
) -> None:
    client, paths = proxied

    with pytest.raises(WebSocketDisconnect) as closed:
        with client.websocket_connect(url):
            pass
    assert closed.value.code == 1011
    assert paths == [expected_path]


@pytest.fixture
def credentialed_bridge(monkeypatch: pytest.MonkeyPatch, es384: Issuer) -> TestClient:
    async def fake_create(*_args: object) -> AppBackendSessionResponse:
        return AppBackendSessionResponse(
            ingress_url="https://apps.example/", expires_at=datetime.now(UTC)
        )

    async def fake_delete(*_args: object) -> None:
        return None

    monkeypatch.setattr(bridge_router, "create_app_backend_session", fake_create)
    monkeypatch.setattr(bridge_router, "delete_app_backend_session", fake_delete)
    app = FastAPI()
    add_domain_error_handler(app)
    install_test_context(
        app,
        Config(
            session_api_keys=["session-key"],
            auth_public_keys=[es384.public_key_config(scopes=["api", "init"])],
        ),
    )
    app.include_router(bridge_router.app_backend_bridge_router)
    return TestClient(app)


@pytest.mark.parametrize("method", ["POST", "DELETE"])
def test_session_endpoints_accept_jwt_and_session_key(
    credentialed_bridge: TestClient, es384: Issuer, method: str
) -> None:
    url = f"/app-backends/{APP_NAME}/session"
    ok = {200, 204}

    assert (
        credentialed_bridge.request(
            method, url, headers=bearer(es384.token())
        ).status_code
        in ok
    )
    assert (
        credentialed_bridge.request(
            method, url, headers={"X-Session-API-Key": "session-key"}
        ).status_code
        in ok
    )


@pytest.mark.parametrize("method", ["POST", "DELETE"])
@pytest.mark.parametrize("claims", [{"exp": 1}, {"scope": "init"}])
def test_session_endpoints_reject_invalid_jwt(
    credentialed_bridge: TestClient, es384: Issuer, method: str, claims: dict
) -> None:
    response = credentialed_bridge.request(
        method,
        f"/app-backends/{APP_NAME}/session",
        headers=bearer(es384.token(**claims)),
    )

    assert response.status_code == 401
