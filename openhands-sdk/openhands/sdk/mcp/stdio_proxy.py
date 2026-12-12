"""Lightweight stdio-to-HTTP/SSE MCP proxy for ACP servers.

Some ACP harnesses (for example Antigravity ACP) omit ``mcpCapabilities.http``
or ``mcpCapabilities.sse`` from their ``initialize`` response while still
supporting ``stdio`` MCP servers in ``session/new`` / ``session/load``.

This module bridges a remote HTTP or SSE MCP server over ``stdio`` using
FastMCP's built-in proxy so ``ACPAgent`` can forward configured remote MCP
servers without external binaries (such as ``npx mcp-remote``) and without
exposing auth headers on the command line.

Configuration is passed exclusively via environment variables:

- ``OH_MCP_PROXY_URL``: Target remote MCP endpoint URL (required).
- ``OH_MCP_PROXY_TRANSPORT``: ``"http"`` (default, Streamable HTTP) or ``"sse"``.
- ``OH_MCP_PROXY_HEADERS_JSON``: Optional JSON object of ``{name: value}`` HTTP
  headers (e.g. ``Authorization``).
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from typing import Final, Literal

from fastmcp import Client
from fastmcp.client.transports import SSETransport, StreamableHttpTransport
from fastmcp.server import create_proxy


OH_MCP_PROXY_URL: Final = "OH_MCP_PROXY_URL"
OH_MCP_PROXY_TRANSPORT: Final = "OH_MCP_PROXY_TRANSPORT"
OH_MCP_PROXY_HEADERS_JSON: Final = "OH_MCP_PROXY_HEADERS_JSON"

# ACP harnesses can launch stdio servers with a restricted environment.
_PROXY_NETWORK_ENV = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
)

ProxyTransport = Literal["http", "sse"]


def build_stdio_proxy_command() -> tuple[str, list[str]]:
    """Return ``(command, args)`` to launch this stdio proxy subprocess.

    In a standard Python environment, launches ``sys.executable -P -m
    openhands.sdk.mcp.stdio_proxy``. In a frozen PyInstaller agent-server
    binary, ``sys.executable`` is the packaged server executable itself, so it
    dispatches via ``--mcp-stdio-proxy`` handled in
    ``openhands.agent_server.__main__``.
    """
    if bool(vars(sys).get("frozen", False)):
        return sys.executable, ["--mcp-stdio-proxy"]
    return sys.executable, ["-P", "-m", "openhands.sdk.mcp.stdio_proxy"]


def build_stdio_proxy_env(
    url: str,
    *,
    transport: ProxyTransport = "http",
    headers: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build environment variables configuring the stdio proxy subprocess.

    Auth headers are placed in the subprocess environment rather than CLI
    arguments so tokens do not appear in process listings or command logs.
    """
    env: dict[str, str] = {
        OH_MCP_PROXY_URL: url,
        OH_MCP_PROXY_TRANSPORT: transport,
        "OPENHANDS_SUPPRESS_BANNER": "1",
        **{key: os.environ[key] for key in _PROXY_NETWORK_ENV if key in os.environ},
    }
    if headers:
        env[OH_MCP_PROXY_HEADERS_JSON] = json.dumps(headers)
    return env


def _parse_proxy_env(
    environ: dict[str, str] | os._Environ[str],
) -> tuple[str, ProxyTransport, dict[str, str] | None]:
    """Validate and extract proxy settings from environment variables."""
    url = (environ.get(OH_MCP_PROXY_URL) or "").strip()
    if not url:
        raise ValueError(f"{OH_MCP_PROXY_URL} environment variable is required")

    raw_transport = (environ.get(OH_MCP_PROXY_TRANSPORT) or "http").strip().lower()
    if raw_transport not in ("http", "sse"):
        raise ValueError(
            f"Unsupported {OH_MCP_PROXY_TRANSPORT}: {raw_transport!r} "
            "(expected 'http' or 'sse')"
        )
    transport: ProxyTransport = "sse" if raw_transport == "sse" else "http"

    raw_headers = environ.get(OH_MCP_PROXY_HEADERS_JSON)
    headers: dict[str, str] | None = None
    if raw_headers:
        try:
            parsed = json.loads(raw_headers)
        except json.JSONDecodeError as exc:
            # Do not echo raw_headers: it may contain Bearer/API-key secrets.
            raise ValueError(f"{OH_MCP_PROXY_HEADERS_JSON} must be valid JSON") from exc
        if not isinstance(parsed, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in parsed.items()
        ):
            raise ValueError(
                f"{OH_MCP_PROXY_HEADERS_JSON} must be a JSON object of string pairs"
            )
        headers = parsed

    return url, transport, headers


def run_stdio_proxy_from_env() -> None:
    """Run the stdio-to-HTTP/SSE MCP proxy configured via environment vars."""
    url, transport, headers = _parse_proxy_env(os.environ)
    client_transport = (
        SSETransport(url=url, headers=headers)
        if transport == "sse"
        else StreamableHttpTransport(url=url, headers=headers)
    )

    async def run_proxy() -> None:
        # One stdio subprocess serves one ACP client. Keep its upstream
        # session alive for the same lifetime so state survives between calls.
        async with Client(client_transport, mode="legacy") as client:
            await create_proxy(client).run_async(transport="stdio", show_banner=False)

    asyncio.run(run_proxy())


if __name__ == "__main__":
    run_stdio_proxy_from_env()
