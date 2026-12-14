"""Refreshable credentials for remote workspaces, against a real local server."""

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest

from openhands.sdk.workspace import (
    AsyncRemoteWorkspace,
    CredentialProviderError,
    RemoteWorkspace,
    Workspace,
)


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


def _host(server: _RecordingServer) -> str:
    return f"http://127.0.0.1:{server.server_port}"


def _counting_provider(prefix: str = "token"):
    calls = {"n": 0}

    def provider() -> str:
        calls["n"] += 1
        return f"{prefix}-{calls['n']}"

    return provider


def test_provider_token_is_refreshed_between_requests(server):
    workspace = RemoteWorkspace(
        host=_host(server),
        working_dir="/workspace",
        api_key_provider=_counting_provider(),
    )

    workspace.get_server_info()
    workspace.get_server_info()

    sent = [h.get("X-Session-API-Key") for h in server.seen_headers]
    assert len(sent) == 2
    assert sent[0] != sent[1]
    assert all(value and value.startswith("token-") for value in sent)


def test_provider_token_is_sent_as_bearer_when_configured(server):
    workspace = RemoteWorkspace(
        host=_host(server),
        working_dir="/workspace",
        api_key_provider=lambda: "jwt-abc",
        auth_scheme="bearer",
    )

    workspace.get_server_info()

    assert server.seen_headers[0]["Authorization"] == "Bearer jwt-abc"
    assert "X-Session-API-Key" not in server.seen_headers[0]


def test_provider_takes_precedence_over_static_key(server):
    workspace = Workspace(
        host=_host(server),
        working_dir="/workspace",
        api_key="static",
        api_key_provider=lambda: "dynamic",
    )

    workspace.get_server_info()

    assert server.seen_headers[0]["X-Session-API-Key"] == "dynamic"


def test_static_api_key_is_unchanged(server):
    workspace = RemoteWorkspace(
        host=_host(server), working_dir="/workspace", api_key="static"
    )

    workspace.get_server_info()
    workspace.get_server_info()

    assert [h["X-Session-API-Key"] for h in server.seen_headers] == ["static"] * 2
    assert workspace.client.headers["X-Session-API-Key"] == "static"


def test_bearer_scheme_works_with_a_static_token(server):
    workspace = RemoteWorkspace(
        host=_host(server),
        working_dir="/workspace",
        api_key="jwt-static",
        auth_scheme="bearer",
    )

    workspace.get_server_info()

    assert server.seen_headers[0]["Authorization"] == "Bearer jwt-static"


@pytest.mark.parametrize(
    "provider",
    [
        pytest.param(
            lambda: (_ for _ in ()).throw(OSError("issuer down")), id="raises"
        ),
        pytest.param(lambda: "", id="empty"),
    ],
)
def test_provider_failure_surfaces_a_clear_error_and_sends_nothing(server, provider):
    workspace = RemoteWorkspace(
        host=_host(server), working_dir="/workspace", api_key_provider=provider
    )

    with pytest.raises(CredentialProviderError):
        workspace.get_server_info()

    assert server.seen_headers == []


def test_workspace_recovers_once_the_provider_works_again(server):
    outcomes = iter([OSError("issuer down"), "jwt-ok"])

    def provider() -> str:
        outcome = next(outcomes)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    workspace = RemoteWorkspace(
        host=_host(server), working_dir="/workspace", api_key_provider=provider
    )

    with pytest.raises(CredentialProviderError):
        workspace.get_server_info()
    workspace.get_server_info()

    assert server.seen_headers[0]["X-Session-API-Key"] == "jwt-ok"


def test_provider_is_not_serialized():
    workspace = RemoteWorkspace(
        host="http://localhost:8000",
        working_dir="/workspace",
        api_key_provider=lambda: "secret-token",
        auth_scheme="bearer",
    )

    dumped = workspace.model_dump()

    assert "api_key_provider" not in dumped
    assert dumped["auth_scheme"] == "bearer"
    assert "secret-token" not in json.dumps(dumped)


async def test_async_workspace_refreshes_between_requests(server):
    workspace = AsyncRemoteWorkspace(
        host=_host(server),
        working_dir="/workspace",
        api_key_provider=_counting_provider("async"),
        auth_scheme="bearer",
    )

    await workspace.get_server_info()
    await workspace.get_server_info()
    await workspace.reset_client()

    sent = [h["Authorization"] for h in server.seen_headers]
    assert len(set(sent)) == 2
    assert all(value.startswith("Bearer async-") for value in sent)


def test_get_secrets_copies_the_current_credential(server):
    class _SecretsHandler(_Handler):
        def do_GET(self) -> None:
            assert isinstance(self.server, _RecordingServer)
            self.server.seen_headers.append(dict(self.headers.items()))
            body = json.dumps({"secrets": [{"name": "TOKEN"}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server.RequestHandlerClass = _SecretsHandler
    workspace = RemoteWorkspace(
        host=_host(server),
        working_dir="/workspace",
        api_key_provider=_counting_provider("jwt"),
        auth_scheme="bearer",
    )

    secrets = workspace.get_secrets()

    header = secrets["TOKEN"].headers["Authorization"]
    assert header.startswith("Bearer jwt-")
    assert httpx.URL(secrets["TOKEN"].url).host == "127.0.0.1"
