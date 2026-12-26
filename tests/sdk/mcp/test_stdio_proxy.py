"""Tests for the built-in stdio-to-HTTP/SSE MCP proxy."""

from __future__ import annotations

import asyncio
import json
import socket
import sys
import threading
import time

import pytest
import uvicorn
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StdioTransport

from openhands.sdk.mcp.stdio_proxy import (
    OH_MCP_PROXY_HEADERS_JSON,
    OH_MCP_PROXY_TRANSPORT,
    OH_MCP_PROXY_URL,
    _parse_proxy_env,
    build_stdio_proxy_command,
    build_stdio_proxy_env,
)


def test_build_stdio_proxy_command_normal_python(monkeypatch):
    monkeypatch.delattr(sys, "frozen", raising=False)
    cmd, args = build_stdio_proxy_command()
    assert cmd == sys.executable
    assert args == ["-P", "-m", "openhands.sdk.mcp.stdio_proxy"]


def test_build_stdio_proxy_command_frozen_binary(monkeypatch):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    cmd, args = build_stdio_proxy_command()
    assert cmd == sys.executable
    assert args == ["--mcp-stdio-proxy"]


def test_build_and_parse_proxy_env_roundtrip():
    env = build_stdio_proxy_env(
        "https://mcp.example.com/mcp",
        transport="sse",
        headers={"Authorization": "Bearer secret-token", "X-Custom": "1"},
    )
    url, transport, headers = _parse_proxy_env(env)
    assert url == "https://mcp.example.com/mcp"
    assert transport == "sse"
    assert headers == {"Authorization": "Bearer secret-token", "X-Custom": "1"}


def test_proxy_env_forwards_only_network_settings(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example:8080")
    monkeypatch.setenv("no_proxy", "localhost")
    monkeypatch.setenv("SSL_CERT_FILE", "/certs/roots.pem")
    monkeypatch.setenv("UNRELATED_TEST_SECRET", "must-not-be-forwarded")
    env = build_stdio_proxy_env("https://mcp.example.com/mcp")
    assert env["HTTPS_PROXY"] == "http://proxy.example:8080"
    assert env["no_proxy"] == "localhost"
    assert env["SSL_CERT_FILE"] == "/certs/roots.pem"
    assert env["OPENHANDS_SUPPRESS_BANNER"] == "1"
    assert "UNRELATED_TEST_SECRET" not in env


def test_parse_proxy_env_validation_errors_do_not_leak_secrets():
    with pytest.raises(ValueError, match=OH_MCP_PROXY_URL):
        _parse_proxy_env({})

    with pytest.raises(ValueError, match=OH_MCP_PROXY_TRANSPORT):
        _parse_proxy_env(
            {OH_MCP_PROXY_URL: "https://h/mcp", OH_MCP_PROXY_TRANSPORT: "grpc"}
        )

    secret = "super-secret-bearer-token-12345"
    with pytest.raises(ValueError, match=OH_MCP_PROXY_HEADERS_JSON) as exc_info:
        _parse_proxy_env(
            {
                OH_MCP_PROXY_URL: "https://h/mcp",
                OH_MCP_PROXY_HEADERS_JSON: f"{{not-json {secret}",
            }
        )
    assert secret not in str(exc_info.value)

    with pytest.raises(ValueError, match=OH_MCP_PROXY_HEADERS_JSON):
        _parse_proxy_env(
            {
                OH_MCP_PROXY_URL: "https://h/mcp",
                OH_MCP_PROXY_HEADERS_JSON: json.dumps(["not", "a", "dict"]),
            }
        )


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_stdio_proxy_end_to_end_streamable_http(monkeypatch):
    """Spawn the real stdio proxy subprocess against a live local HTTP MCP server."""
    received_auth: list[str | None] = []
    session_ids: set[str] = set()
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")

    mcp = FastMCP("test-remote-http")

    @mcp.tool()
    def add(a: int, b: int) -> int:
        return a + b

    base_app = mcp.http_app(path="/mcp")

    async def auth_capturing_app(scope, receive, send):
        if scope["type"] == "http":
            headers_dict = {
                k.decode("latin-1").lower(): v.decode("latin-1")
                for k, v in scope.get("headers", [])
            }
            received_auth.append(headers_dict.get("authorization"))
            session_id = headers_dict.get("mcp-session-id")
            if session_id:
                session_ids.add(session_id)
        await base_app(scope, receive, send)

    port = _find_free_port()
    config = uvicorn.Config(
        auth_capturing_app,
        host="127.0.0.1",
        port=port,
        log_level="error",
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()

    # Wait for server to start accepting connections.
    deadline = time.monotonic() + 10.0
    while not server.started and time.monotonic() < deadline:
        time.sleep(0.05)
    try:
        assert server.started, "Local test HTTP MCP server failed to start"
        cmd, args = build_stdio_proxy_command()
        proxy_env = build_stdio_proxy_env(
            f"http://127.0.0.1:{port}/mcp",
            transport="http",
            headers={"Authorization": "Bearer test-e2e-token"},
        )

        async def _run_client():
            transport = StdioTransport(command=cmd, args=args, env=proxy_env)
            async with Client(transport, mode="legacy") as client:
                tools = await client.list_tools()
                tool_names = [t.name for t in tools]
                assert "add" in tool_names
                result = await client.call_tool("add", {"a": 17, "b": 25})
                assert "42" in str(result)
                result = await client.call_tool("add", {"a": 2, "b": 3})
                assert result.data == 5

        asyncio.run(asyncio.wait_for(_run_client(), timeout=60))
        assert "Bearer test-e2e-token" in received_auth
        assert len(session_ids) == 1
    finally:
        server.should_exit = True
        thread.join(timeout=5.0)
