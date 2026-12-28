"""Regression tests for MCP tool calls with stringified JSON arguments."""

import json
from typing import Any
from unittest.mock import Mock

import mcp.types
import pytest
from pydantic import SecretStr, ValidationError

from openhands.sdk.agent import Agent
from openhands.sdk.conversation import Conversation
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.event import ActionEvent, AgentErrorEvent
from openhands.sdk.llm import LLM, MessageToolCall
from openhands.sdk.mcp.client import MCPClient
from openhands.sdk.mcp.definition import MCPToolAction
from openhands.sdk.mcp.tool import MCPToolDefinition


_ANNOTATE_SCHEMA = {
    "type": "object",
    "properties": {
        "tags": {"type": "array", "items": {"type": "string"}},
        "config": {"type": "object"},
        "name": {"type": "string"},
        "filters": {
            "type": "object",
            "properties": {
                "labels": {"type": "array", "items": {"type": "string"}},
            },
        },
    },
    "required": ["tags", "config", "name"],
}


def _make_mcp_tool(schema: dict[str, Any] | None = None) -> MCPToolDefinition:
    mcp_tool = mcp.types.Tool(
        name="annotate",
        description="Annotate items",
        input_schema=schema or _ANNOTATE_SCHEMA,
    )
    return MCPToolDefinition.create(mcp_tool, Mock(spec=MCPClient))[0]


def _make_agent_with_mcp_tool(
    tmp_path, schema: dict[str, Any] | None = None
) -> tuple[Agent, LocalConversation, MCPToolDefinition]:
    llm = LLM(
        usage_id="test-llm",
        model="test-model",
        api_key=SecretStr("test-key"),
        base_url="http://test",
    )
    agent = Agent(llm=llm, tools=[], include_default_tools=[])
    conversation = Conversation(
        agent=agent,
        workspace=str(tmp_path),
        callbacks=[],
        visualizer=None,
    )
    conversation._ensure_agent_ready()
    tool = _make_mcp_tool(schema)
    agent.add_runtime_tools([tool])
    return agent, conversation, tool


def _tool_call(arguments: dict[str, Any]) -> MessageToolCall:
    return MessageToolCall(
        id="call_mcp_1",
        name="annotate",
        arguments=json.dumps(arguments),
        origin="completion",
    )


def test_mcp_action_from_arguments_rejects_stringified_json():
    tool = _make_mcp_tool()
    with pytest.raises(ValidationError):
        tool.action_from_arguments(
            {
                "tags": '["alpha", "beta"]',
                "config": '{"retries": 2}',
                "name": "demo",
            }
        )


@pytest.mark.parametrize(
    "raw_arguments, expected_data",
    [
        pytest.param(
            {
                "tags": '["alpha", "beta"]',
                "config": '{"retries": 2}',
                "name": "demo",
            },
            {
                "tags": ["alpha", "beta"],
                "config": {"retries": 2},
                "name": "demo",
            },
            id="list_and_dict",
        ),
        pytest.param(
            {
                "tags": ["native"],
                "config": {"ok": True},
                "name": "demo",
                "filters": '{"labels": ["x", "y"]}',
            },
            {
                "tags": ["native"],
                "config": {"ok": True},
                "name": "demo",
                "filters": {"labels": ["x", "y"]},
            },
            id="nested_object",
        ),
        pytest.param(
            {
                "tags": '["keep"]',
                "config": "{}",
                "name": '["not", "decoded"]',
            },
            {
                "tags": ["keep"],
                "config": {},
                "name": '["not", "decoded"]',
            },
            id="string_field_untouched",
        ),
    ],
)
def test_get_action_event_repairs_mcp_stringified_json(
    tmp_path, raw_arguments, expected_data
):
    agent, conversation, _tool = _make_agent_with_mcp_tool(tmp_path)
    events: list[Any] = []
    try:
        event = agent._get_action_event(
            tool_call=_tool_call(raw_arguments),
            conversation=conversation,
            llm_response_id="resp-1",
            on_event=events.append,
        )
    finally:
        conversation.close()

    assert isinstance(event, ActionEvent)
    assert isinstance(event.action, MCPToolAction)
    assert event.action.data == expected_data
    assert json.loads(event.tool_call.arguments) == expected_data
    assert not any(isinstance(item, AgentErrorEvent) for item in events)


def test_get_action_event_repairs_mcp_anyof_and_ref_params(tmp_path):
    schema = {
        "type": "object",
        "$defs": {"TagList": {"type": "array", "items": {"type": "string"}}},
        "properties": {
            "maybe_tags": {
                "anyOf": [
                    {"type": "array", "items": {"type": "string"}},
                    {"type": "null"},
                ]
            },
            "tags": {"$ref": "#/$defs/TagList"},
        },
        "required": ["tags"],
    }
    agent, conversation, _tool = _make_agent_with_mcp_tool(tmp_path, schema)
    events: list[Any] = []
    try:
        event = agent._get_action_event(
            tool_call=_tool_call({"maybe_tags": '["a"]', "tags": '["b", "c"]'}),
            conversation=conversation,
            llm_response_id="resp-1",
            on_event=events.append,
        )
    finally:
        conversation.close()

    assert isinstance(event, ActionEvent)
    assert isinstance(event.action, MCPToolAction)
    assert event.action.data == {"maybe_tags": ["a"], "tags": ["b", "c"]}
    assert not any(isinstance(item, AgentErrorEvent) for item in events)


def test_get_action_event_mcp_invalid_stringified_json_emits_error(tmp_path):
    agent, conversation, _tool = _make_agent_with_mcp_tool(tmp_path)
    events: list[Any] = []
    try:
        event = agent._get_action_event(
            tool_call=_tool_call(
                {
                    "tags": "not-json",
                    "config": "{}",
                    "name": "demo",
                }
            ),
            conversation=conversation,
            llm_response_id="resp-1",
            on_event=events.append,
        )
    finally:
        conversation.close()

    assert event is None
    error_events = [item for item in events if isinstance(item, AgentErrorEvent)]
    assert len(error_events) == 1
    assert "annotate" in error_events[0].error
