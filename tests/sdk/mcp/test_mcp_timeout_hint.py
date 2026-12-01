"""Unit tests for annotation-aware MCP timeout messages."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock

import mcp.types
import pytest
from fastmcp import FastMCP

from openhands.sdk.mcp.client import MCPClient
from openhands.sdk.mcp.definition import MCPToolAction
from openhands.sdk.mcp.tool import MCPToolDefinition, MCPToolExecutor


def _make_timeout_tool(
    name: str, annotations: mcp.types.ToolAnnotations | None
) -> MCPToolDefinition:
    client = MagicMock()
    client.call_async_from_sync.side_effect = TimeoutError("timed out")
    mcp_tool = mcp.types.Tool.model_validate(
        {
            "name": name,
            "description": "test tool",
            "inputSchema": {"type": "object", "properties": {"id": {"type": "string"}}},
            "annotations": annotations,
        }
    )
    return MCPToolDefinition.create(mcp_tool=mcp_tool, mcp_client=client)[0]


@pytest.mark.parametrize(
    "annotations",
    [
        mcp.types.ToolAnnotations.model_validate({"readOnlyHint": True}),
        mcp.types.ToolAnnotations.model_validate({"idempotentHint": True}),
        mcp.types.ToolAnnotations.model_validate(
            {"readOnlyHint": True, "idempotentHint": False}
        ),
    ],
)
def test_readonly_or_idempotent_timeout_keeps_retry_suggestion(annotations):
    tool = _make_timeout_tool("safe_tool", annotations)
    obs = tool(MCPToolAction(data={"id": "1"}))
    assert obs.is_error is True
    assert "timed out" in obs.text
    assert "Consider retrying or using an alternative approach." in obs.text


@pytest.mark.parametrize(
    "annotations",
    [
        None,
        mcp.types.ToolAnnotations(),
        mcp.types.ToolAnnotations.model_validate(
            {"readOnlyHint": False, "idempotentHint": False}
        ),
        mcp.types.ToolAnnotations.model_validate({"destructiveHint": True}),
        mcp.types.ToolAnnotations.model_validate(
            {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False}
        ),
    ],
)
def test_non_idempotent_or_unannotated_timeout_warns_against_blind_retry(annotations):
    tool = _make_timeout_tool("charge_payment", annotations)
    obs = tool(MCPToolAction(data={"id": "1"}))
    assert obs.is_error is True
    assert "timed out" in obs.text
    assert "Consider retrying" not in obs.text
    assert "may already have been executed" in obs.text
    assert "Verify the remote state before retrying" in obs.text


@pytest.mark.parametrize(
    "annotations,expects_retry",
    [
        (mcp.types.ToolAnnotations.model_validate({"readOnlyHint": True}), True),
        (mcp.types.ToolAnnotations.model_validate({"idempotentHint": True}), True),
        (None, False),
    ],
)
def test_with_server_prefix_preserves_annotations_for_timeout(
    annotations: mcp.types.ToolAnnotations | None, expects_retry: bool
) -> None:
    tool = _make_timeout_tool("remote_operation", annotations)
    prefixed = tool.with_server_prefix("server")
    obs = prefixed(MCPToolAction(data={"id": "1"}))
    assert "server_remote_operation" in obs.text
    assert ("Consider retrying" in obs.text) is expects_retry
    assert ("Verify the remote state before retrying" in obs.text) is not expects_retry


@pytest.mark.parametrize(
    "annotations",
    [None, {"readOnlyHint": False, "idempotentHint": False}],
    ids=["unannotated", "non-idempotent"],
)
def test_real_outer_timeout_after_committed_write_warns_before_retry(
    tmp_path: Path, annotations: dict[str, bool] | None
) -> None:
    ledger = tmp_path / "ledger.db"
    with sqlite3.connect(ledger) as db:
        db.execute("CREATE TABLE writes (value TEXT)")
    server = FastMCP("timeout-test")

    @server.tool(annotations=annotations)
    async def remote_write() -> str:
        """Commit a write before returning a delayed response."""
        with sqlite3.connect(ledger) as db:
            db.execute("INSERT INTO writes VALUES ('committed')")
        await asyncio.sleep(10)
        return "committed"

    client = MCPClient(server)
    try:
        client.call_async_from_sync(client.connect, timeout=5)
        listed = client.call_async_from_sync(client.list_tools, timeout=5)
        tool = MCPToolDefinition.create(listed[0], client)[0]
        executor = tool.executor
        assert isinstance(executor, MCPToolExecutor)
        executor.timeout = 1.0
        observation = tool(tool.action_from_arguments({}))

        with sqlite3.connect(ledger) as db:
            assert db.execute("SELECT COUNT(*) FROM writes").fetchone()[0] == 1
        assert observation.is_error is True
        assert "timed out" in observation.text
        assert "Consider retrying" not in observation.text
        assert "may already have been executed" in observation.text
        assert "Verify the remote state before retrying" in observation.text
    finally:
        client.sync_close()
