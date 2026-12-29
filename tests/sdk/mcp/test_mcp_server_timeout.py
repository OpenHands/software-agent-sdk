"""MCPServer.timeout is a per-request timeout in milliseconds, as in FastMCP."""

import logging
import sys
import time
from pathlib import Path

import pytest
from fastmcp.mcp_config import MCPConfig as FastMCPConfig

from openhands.sdk.mcp import MCPToolDefinition, create_mcp_tools
from openhands.sdk.mcp.config import (
    MCPServer,
    coerce_mcp_config,
    to_fastmcp_mcp_config,
)
from openhands.sdk.mcp.utils import _prepare_mcp_config


_SLOW_SERVER = """
import time
from fastmcp import FastMCP

mcp = FastMCP("slow-test-server")

@mcp.tool()
def slow(seconds: float) -> str:
    time.sleep(seconds)
    return "done"

mcp.run(transport="stdio", show_banner=False)
"""


def _call_slow(tmp_path: Path, *, timeout: float | None, seconds: float):
    script = tmp_path / "slow_server.py"
    script.write_text(_SLOW_SERVER)
    server = MCPServer(command=sys.executable, args=[str(script)], timeout=timeout)
    with create_mcp_tools({"slow": server}, timeout=30.0) as client:
        (tool,) = client.tools
        assert isinstance(tool, MCPToolDefinition)
        assert tool.executor is not None
        started = time.monotonic()
        observation = tool.executor(tool.action_from_arguments({"seconds": seconds}))
        return observation, time.monotonic() - started


@pytest.mark.parametrize("timeout", [20_000, None])
def test_slow_tool_finishes_within_timeout(tmp_path: Path, timeout: float | None):
    observation, _ = _call_slow(tmp_path, timeout=timeout, seconds=2)

    assert not observation.is_error
    assert "done" in observation.text


def test_slow_tool_is_cut_off_after_timeout_in_milliseconds(tmp_path: Path):
    observation, elapsed = _call_slow(tmp_path, timeout=1000, seconds=5)

    assert observation.is_error
    assert "timed out" in observation.text
    assert 0.9 <= elapsed < 4


@pytest.mark.parametrize(
    "endpoint", [{"command": "true"}, {"url": "https://example.com/mcp"}]
)
def test_timeout_round_trips_through_fastmcp_unchanged(endpoint: dict[str, str]):
    source = FastMCPConfig.model_validate(
        {"mcpServers": {"s": {**endpoint, "timeout": 60_000}}}
    )

    servers = coerce_mcp_config(source)

    assert servers["s"].timeout == 60_000
    assert to_fastmcp_mcp_config(servers)["mcpServers"]["s"]["timeout"] == 60_000
    assert _prepare_mcp_config(servers).mcpServers["s"].timeout == 60_000


@pytest.mark.parametrize(
    ("timeout", "warns"),
    [(60, True), (999, True), (1000, False), (0, False), (None, False)],
)
def test_warns_when_timeout_looks_like_seconds(
    caplog: pytest.LogCaptureFixture, timeout: float | None, warns: bool
):
    with caplog.at_level(logging.WARNING, logger="openhands.sdk.mcp.utils"):
        _prepare_mcp_config({"s": MCPServer(command="true", timeout=timeout)})

    assert ("MCPServer.timeout is in milliseconds" in caplog.text) is warns
