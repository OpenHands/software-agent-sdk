"""Refreshable credentials reach the agent server through the platform workspaces."""

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import pytest

from openhands.workspace import APIRemoteWorkspace, OpenHandsCloudWorkspace


class _RecordingServer(HTTPServer):
    seen_headers: list[dict[str, str]]


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        assert isinstance(self.server, _RecordingServer)
        self.server.seen_headers.append(dict(self.headers.items()))
        body = json.dumps({"ok": True}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def server() -> Iterator[_RecordingServer]:
    httpd = _RecordingServer(("127.0.0.1", 0), _Handler)
    httpd.seen_headers = []
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def _provider():
    calls = {"n": 0}

    def provider() -> str:
        calls["n"] += 1
        return f"jwt-{calls['n']}"

    return provider


def test_cloud_workspace_refreshes_the_agent_server_credential(server, monkeypatch):
    monkeypatch.setenv("AGENT_SERVER_PORT", str(server.server_port))
    workspace = OpenHandsCloudWorkspace(
        local_agent_server_mode=True,
        cloud_api_url="https://app.all-hands.dev",
        cloud_api_key="cloud-key",
        working_dir="/workspace",
        api_key_provider=_provider(),
        auth_scheme="bearer",
    )
    workspace.host = f"http://127.0.0.1:{server.server_port}"
    workspace.reset_client()

    workspace.get_server_info()
    workspace.get_server_info()

    assert [h["Authorization"] for h in server.seen_headers] == [
        "Bearer jwt-1",
        "Bearer jwt-2",
    ]


def test_api_remote_workspace_refreshes_the_agent_server_credential(server):
    with patch.object(APIRemoteWorkspace, "_start_or_attach_to_runtime"):
        workspace = APIRemoteWorkspace(
            runtime_api_url="https://example.com",
            runtime_api_key="runtime-key",
            server_image="test-image",
            working_dir="/workspace",
            api_key_provider=_provider(),
        )
    workspace.host = f"http://127.0.0.1:{server.server_port}"

    workspace.get_server_info()
    workspace.get_server_info()

    assert [h["X-Session-API-Key"] for h in server.seen_headers] == [
        "jwt-1",
        "jwt-2",
    ]
