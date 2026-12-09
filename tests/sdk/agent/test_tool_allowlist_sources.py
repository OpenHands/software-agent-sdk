"""Allowlist coverage for configured and dynamically advertised tools."""

from collections.abc import Sequence
from typing import Any, ClassVar, cast
from unittest.mock import MagicMock
from uuid import uuid4

import mcp.types
import pytest
from pydantic import ValidationError

from openhands.sdk import LLM
from openhands.sdk.agent import Agent, base as agent_base
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.state import ConversationState
from openhands.sdk.event.llm_convertible.action import ActionEvent
from openhands.sdk.mcp.definition import MCPToolAction, MCPToolObservation
from openhands.sdk.mcp.tool import MCPToolDefinition, MCPToolExecutor
from openhands.sdk.tool import Tool, register_tool
from openhands.sdk.tool.tool import Action, Observation, ToolDefinition, ToolExecutor
from openhands.sdk.workspace import LocalWorkspace


class _ConfiguredAction(Action):
    pass


class _ConfiguredObservation(Observation):
    @property
    def to_llm_content(self) -> Sequence[Any]:
        return []


class _ConfiguredExecutor(ToolExecutor[_ConfiguredAction, _ConfiguredObservation]):
    def __call__(
        self, action: _ConfiguredAction, conversation=None
    ) -> _ConfiguredObservation:
        raise AssertionError("disallowed configured tool executor must not run")


class _ConfiguredBlockedTool(ToolDefinition[_ConfiguredAction, _ConfiguredObservation]):
    name: ClassVar[str] = "configured_blocked"

    @classmethod
    def create(cls, conv_state=None, **params) -> Sequence["_ConfiguredBlockedTool"]:
        return [
            cls(
                description="configured tool",
                action_type=_ConfiguredAction,
                observation_type=_ConfiguredObservation,
                executor=_ConfiguredExecutor(),
            )
        ]


register_tool("configured_blocked", _ConfiguredBlockedTool)


def _initialize(agent: Agent, tmp_path, monkeypatch) -> Agent:
    monkeypatch.setattr(agent_base, "has_vision_profile_available", lambda: False)
    state = ConversationState.create(
        id=uuid4(),
        agent=agent,
        workspace=LocalWorkspace(working_dir=str(tmp_path)),
    )
    agent._initialize(state)
    return agent


def test_allowlist_filters_configured_tools(tmp_path, monkeypatch):
    agent = Agent(
        llm=LLM(model="test-model", usage_id="allowlist-configured-test"),
        tools=[Tool(name="configured_blocked")],
        include_default_tools=["FinishTool"],
        allowed_tool_types=frozenset({"FinishTool"}),
    )

    _initialize(agent, tmp_path, monkeypatch)

    assert {type(tool).__name__ for tool in agent.tools_map.values()} == {"FinishTool"}
    assert "configured_blocked" not in agent.tools_map


def test_allowlist_filters_dynamic_mcp_tools_and_blocks_direct_call(
    tmp_path, monkeypatch
):
    client = MagicMock()
    mcp_tool = MCPToolDefinition(
        description="external tool",
        action_type=MCPToolAction,
        observation_type=MCPToolObservation,
        executor=MCPToolExecutor(tool_name="external", client=client),
        mcp_tool=mcp.types.Tool(
            name="external",
            description="external tool",
            input_schema={"type": "object", "properties": {}},
        ),
    )
    agent = Agent(
        llm=LLM(model="test-model", usage_id="allowlist-mcp-test"),
        tools=[],
        include_default_tools=["FinishTool"],
        allowed_tool_types=frozenset({"FinishTool"}),
    )
    _initialize(agent, tmp_path, monkeypatch)

    agent._on_mcp_tools_changed([mcp_tool])
    agent._on_mcp_tools_reconciled(client, [mcp_tool])

    assert "external" not in agent.tools_map
    with pytest.raises(RuntimeError, match="Tool 'external' not found"):
        agent._execute_action_event(
            cast(LocalConversation, MagicMock()),
            ActionEvent.model_construct(tool_name="external"),
        )
    client.call_tool_mcp.assert_not_called()


def test_unknown_allowed_tool_type_fails_closed(tmp_path, monkeypatch):
    agent = Agent(
        llm=LLM(model="test-model", usage_id="allowlist-missing-test"),
        tools=[],
        include_default_tools=["FinishTool"],
        allowed_tool_types=frozenset({"MissingTool"}),
    )
    _initialize(agent, tmp_path, monkeypatch)

    with pytest.raises(ValueError, match="Allowed tool types are unavailable"):
        _ = agent.tools_map


def test_empty_allowlist_is_rejected():
    with pytest.raises(ValidationError):
        Agent(
            llm=LLM(model="test-model", usage_id="allowlist-empty-test"),
            tools=[],
            allowed_tool_types=frozenset(),
        )
