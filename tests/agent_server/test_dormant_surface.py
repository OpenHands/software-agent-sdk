"""A dormant (``deferred_init``) server answers only init, probes and server info.

The test walks every route and mount of the real app, so a route added without
the dormant gate makes it fail. Add a path to ``OPEN_WHILE_DORMANT`` only when it
carries no per-user data and needs no credential.
"""

import re

import pytest
from fastapi import status
from fastapi.routing import APIRoute, APIWebSocketRoute
from fastapi.testclient import TestClient
from starlette.routing import BaseRoute, Mount
from starlette.websockets import WebSocketDisconnect

from openhands.agent_server.api import create_app
from openhands.agent_server.config import Config


OPEN_WHILE_DORMANT = {
    "/alive",
    "/health",
    "/ready",
    "/api/init",
    "/server_info",
    "/",
    "/openapi.json",
    "/docs",
    "/docs/oauth2-redirect",
    "/redoc",
    "/static",
}

UNGATED_METHODS = {"HEAD", "OPTIONS"}


@pytest.fixture
def dormant_config(tmp_path, monkeypatch) -> Config:
    for key in ("OH_SESSION_API_KEYS_0", "SESSION_API_KEY", "OH_SECRET_KEY"):
        monkeypatch.delenv(key, raising=False)
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "index.html").write_text("<html></html>")
    return Config(
        deferred_init=True,
        conversations_path=tmp_path / "convs",
        bash_events_dir=tmp_path / "bash",
        static_files_path=static_dir,
    )


def _concrete(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "x", path)


def _gated_http_requests(routes: list[BaseRoute]) -> list[tuple[str, str]]:
    requests: list[tuple[str, str]] = []
    for route in routes:
        if isinstance(route, APIRoute) and route.path not in OPEN_WHILE_DORMANT:
            for method in sorted(route.methods - UNGATED_METHODS):
                requests.append((method, _concrete(route.path)))
        elif isinstance(route, Mount) and route.path not in OPEN_WHILE_DORMANT:
            requests.append(("GET", f"{route.path}/index.html"))
    return requests


def _gated_websocket_paths(routes: list[BaseRoute]) -> list[str]:
    return [
        _concrete(route.path)
        for route in routes
        if isinstance(route, APIWebSocketRoute)
    ]


def test_dormant_server_answers_only_init_probes_and_server_info(dormant_config):
    app = create_app(dormant_config)
    http_requests = _gated_http_requests(app.routes)
    websocket_paths = _gated_websocket_paths(app.routes)
    assert http_requests and websocket_paths

    with TestClient(app) as client:
        ungated_http = [
            f"{method} {path}"
            for method, path in http_requests
            if client.request(method, path, follow_redirects=False).status_code
            != status.HTTP_503_SERVICE_UNAVAILABLE
        ]

        ungated_websockets = []
        for path in websocket_paths:
            try:
                with client.websocket_connect(path):
                    ungated_websockets.append(path)
            except WebSocketDisconnect as exc:
                if exc.code != status.WS_1013_TRY_AGAIN_LATER:
                    ungated_websockets.append(path)

    assert ungated_http == []
    assert ungated_websockets == []


def test_open_while_dormant_paths_exist_and_answer(dormant_config):
    app = create_app(dormant_config)
    registered = {
        route.path for route in app.routes if isinstance(route, APIRoute | Mount)
    }
    served = ("/alive", "/health", "/ready", "/api/init", "/server_info")
    assert {*served, "/static"} <= registered

    with TestClient(app) as client:
        for path in (*served, "/static/index.html"):
            assert client.get(path).status_code == status.HTTP_200_OK
