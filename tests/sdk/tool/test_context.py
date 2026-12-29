from uuid import uuid4

import pytest

from openhands.sdk.tool.context import (
    ToolCallContext,
    _tool_call_context_scope,
    current_tool_call,
)


def test_nested_dispatch_restores_context_on_error():
    outer = ToolCallContext(uuid4(), "outer", "2026-12-29T00:00:00Z")
    inner = ToolCallContext(uuid4(), "inner", "2026-12-29T00:00:01Z")
    assert current_tool_call() is None
    with _tool_call_context_scope(outer):
        with pytest.raises(RuntimeError, match="interrupted"):
            with _tool_call_context_scope(inner):
                assert current_tool_call() is inner
                raise RuntimeError("interrupted")
        assert current_tool_call() is outer
    assert current_tool_call() is None
