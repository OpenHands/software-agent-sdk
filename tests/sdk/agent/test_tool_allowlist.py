"""Tests for launch-time tool type allowlists."""

from collections.abc import Sequence
from typing import Any, ClassVar, cast
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError

from openhands.sdk import LLM, AgentContext
from openhands.sdk.agent import Agent, base as agent_base
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.state import ConversationState
from openhands.sdk.event.llm_convertible.action import ActionEvent
from openhands.sdk.skills import Skill
from openhands.sdk.tool import ToolDefinition
from openhands.sdk.tool.tool import Action, Observation, ToolExecutor
from openhands.sdk.workspace import LocalWorkspace


class _Action(Action):
    pass


class _Observation(Observation):
    @property
    def to_llm_content(self) -> Sequence[Any]:
        return []


_BLOCKED_EXECUTIONS: list[str] = []


class _BlockedExecutor(ToolExecutor[_Action, _Observation]):
    def __call__(self, action: _Action, conversation=None) -> _Observation:
        _BLOCKED_EXECUTIONS.append(action.__class__.__name__)
        return _Observation()


class _BlockedTool(ToolDefinition[_Action, _Observation]):
    name: ClassVar[str] = "blocked"

    @classmethod
    def create(cls, conv_state=None, **params) -> Sequence["_BlockedTool"]:
        return [
            cls(
                description="blocked tool",
                action_type=_Action,
                observation_type=_Observation,
                executor=_BlockedExecutor(),
            )
        ]


def _initialized_agent(agent: Agent, tmp_path, monkeypatch) -> Agent:
    monkeypatch.setattr(agent_base, "has_vision_profile_available", lambda: False)
    state = ConversationState.create(
        id=uuid4(),
        agent=agent,
        workspace=LocalWorkspace(working_dir=str(tmp_path)),
    )
    agent._initialize(state)
    return agent


def test_allowlist_filters_builtins_and_skill_enabled_tools(tmp_path, monkeypatch):
    allowed = frozenset({"FinishTool", "InvokeSkillTool"})
    agent = Agent(
        llm=LLM(model="test-model", usage_id="allowlist-test"),
        tools=[],
        include_default_tools=["FinishTool", "ThinkTool"],
        agent_context=AgentContext(
            skills=[
                Skill(
                    name="task-understanding",
                    content="# Task Understanding",
                    is_agentskills_format=True,
                    allowed_tools=["blocked"],
                )
            ]
        ),
        allowed_tool_types=allowed,
    )

    _initialized_agent(agent, tmp_path, monkeypatch)
    agent.add_runtime_tools([_BlockedTool.create()[0]])
    tools = agent.tools_map

    assert {type(tool).__name__ for tool in tools.values()} == allowed
    assert not any(tool.name == "blocked" for tool in tools.values())


def test_disallowed_runtime_tool_cannot_be_executed(tmp_path, monkeypatch):
    _BLOCKED_EXECUTIONS.clear()
    agent = Agent(
        llm=LLM(model="test-model", usage_id="allowlist-test"),
        tools=[],
        include_default_tools=["FinishTool"],
        allowed_tool_types=frozenset({"FinishTool"}),
    )
    _initialized_agent(agent, tmp_path, monkeypatch)
    agent.add_runtime_tools([_BlockedTool.create()[0]])

    action_event = ActionEvent.model_construct(tool_name="blocked")
    with pytest.raises(RuntimeError, match="Tool 'blocked' not found"):
        agent._execute_action_event(cast(LocalConversation, MagicMock()), action_event)

    assert "blocked" not in agent.tools_map
    assert _BLOCKED_EXECUTIONS == []


def test_disallowed_skill_does_not_auto_attach_invoke_tool(tmp_path, monkeypatch):
    agent = Agent(
        llm=LLM(model="test-model", usage_id="allowlist-test"),
        tools=[],
        include_default_tools=["FinishTool"],
        agent_context=AgentContext(
            skills=[
                Skill(
                    name="blocked",
                    content="# Blocked",
                    is_agentskills_format=True,
                )
            ],
            allowed_skill_names=frozenset({"task-understanding"}),
        ),
    )
    _initialized_agent(agent, tmp_path, monkeypatch)

    assert "invoke_skill" not in agent.tools_map


def test_unknown_allowlist_type_fails_closed(tmp_path, monkeypatch):
    agent = Agent(
        llm=LLM(model="test-model", usage_id="allowlist-test"),
        tools=[],
        include_default_tools=["FinishTool"],
        allowed_tool_types=frozenset({"MissingTool"}),
    )
    _initialized_agent(agent, tmp_path, monkeypatch)

    with pytest.raises(ValueError, match="Allowed tool types are unavailable"):
        _ = agent.tools_map


def test_empty_allowlist_is_invalid():
    with pytest.raises(ValidationError):
        Agent(
            llm=LLM(model="test-model", usage_id="allowlist-test"),
            tools=[],
            allowed_tool_types=frozenset(),
        )


def test_requested_skill_tool_must_be_available(tmp_path, monkeypatch):
    agent = Agent(
        llm=LLM(model="test-model", usage_id="allowlist-test"),
        tools=[],
        include_default_tools=["FinishTool"],
        allowed_tool_types=frozenset({"FinishTool", "InvokeSkillTool"}),
    )
    _initialized_agent(agent, tmp_path, monkeypatch)

    with pytest.raises(ValueError, match="InvokeSkillTool"):
        _ = agent.tools_map


def test_agent_without_allowlist_keeps_its_existing_tools(tmp_path, monkeypatch):
    agent = Agent(
        llm=LLM(model="test-model", usage_id="allowlist-test"),
        tools=[],
        include_default_tools=["FinishTool", "ThinkTool"],
    )
    _initialized_agent(agent, tmp_path, monkeypatch)
    agent.add_runtime_tools([_BlockedTool.create()[0]])

    assert {type(tool).__name__ for tool in agent.tools_map.values()} == {
        "FinishTool",
        "ThinkTool",
        "_BlockedTool",
    }


def test_allowlist_round_trips_with_agent_configuration():
    allowed = frozenset({"FinishTool", "InvokeSkillTool"})
    agent = Agent(
        llm=LLM(model="test-model", usage_id="allowlist-test"),
        tools=[],
        allowed_tool_types=allowed,
    )

    restored = Agent.model_validate(agent.model_dump(mode="json"))

    assert restored.allowed_tool_types == allowed
