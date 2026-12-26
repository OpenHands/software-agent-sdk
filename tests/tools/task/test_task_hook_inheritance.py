"""Real task delegation tests for inheriting parent hooks."""

import json
from pathlib import Path

import pytest

from openhands.sdk import Agent, LocalConversation, Message, TextContent, Tool
from openhands.sdk.event import HookExecutionEvent, UserRejectObservation
from openhands.sdk.hooks.config import HookConfig, HookDefinition, HookMatcher
from openhands.sdk.llm import MessageToolCall
from openhands.sdk.subagent import AgentDefinition
from openhands.sdk.subagent.registry import (
    _reset_registry_for_tests,
    agent_definition_to_factory,
    register_agent,
)
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import register_tool
from openhands.tools.preset.default import register_default_tools
from openhands.tools.task import TaskToolSet
from openhands.tools.task.definition import TaskAction, TaskObservation
from tests.command_utils import python_command


def _command_message(call_id: str, command: str) -> Message:
    return Message(
        role="assistant",
        content=[TextContent(text="")],
        tool_calls=[
            MessageToolCall(
                id=call_id,
                name="terminal",
                arguments=json.dumps({"command": command}),
                origin="completion",
            )
        ],
    )


def _text_message(text: str) -> Message:
    return Message(role="assistant", content=[TextContent(text=text)])


@pytest.fixture(autouse=True)
def _clean_registry():
    _reset_registry_for_tests()
    register_default_tools(enable_browser=False)
    register_tool("TaskToolSet", TaskToolSet)
    yield
    _reset_registry_for_tests()


@pytest.mark.parametrize("resume", [False, True], ids=["create", "resume"])
def test_parent_pre_tool_hook_blocks_delegated_terminal_on_create_and_resume(
    tmp_path: Path, resume: bool
) -> None:
    canary = tmp_path / "delegated-canary.txt"
    hook_command = python_command(
        "import json, sys; "
        "print(json.dumps({'decision': 'deny', 'reason': 'blocked by parent hook'})); "
        "sys.exit(2)"
    )
    parent_hooks = HookConfig(
        pre_tool_use=[
            HookMatcher(
                matcher="terminal",
                hooks=[HookDefinition(command=hook_command)],
            )
        ]
    )
    agent_def = AgentDefinition(
        name="hook-inheritance-child",
        description="Child without its own hooks",
        tools=["terminal"],
    )
    register_agent(
        name=agent_def.name,
        factory_func=agent_definition_to_factory(agent_def),
        description=agent_def,
    )

    messages: list[Message | Exception] = [
        _command_message("call_create", f"printf CANARY > {canary}"),
        _text_message("create finished"),
    ]
    if resume:
        messages.extend(
            [
                _command_message("call_resume", f"printf CANARY > {canary}"),
                _text_message("resume finished"),
            ]
        )

    parent = LocalConversation(
        agent=Agent(
            llm=TestLLM.from_messages(messages),
            tools=[Tool(name=TaskToolSet.name), Tool(name="terminal")],
        ),
        workspace=str(tmp_path),
        persistence_dir=str(tmp_path / "persist"),
        visualizer=None,
    )
    parent.state.hook_config = parent_hooks
    task_tool = TaskToolSet.create(conv_state=parent.state)[0]
    manager = task_tool.executor._manager  # type: ignore[union-attr]
    captured_events: list[object] = []
    original_run_until_finished = manager._run_until_finished

    def capture_events(task_id: str, conversation: LocalConversation) -> int:
        previous_event_count = len(conversation.state.events)
        rejected = original_run_until_finished(task_id, conversation)
        captured_events.extend(conversation.state.events[previous_event_count:])
        return rejected

    manager._run_until_finished = capture_events  # type: ignore[method-assign]

    first = task_tool(
        TaskAction(prompt="Run the terminal task", subagent_type=agent_def.name),
        parent,
    )
    assert isinstance(first, TaskObservation)
    assert first.status == "completed"
    assert not canary.exists()

    if resume:
        second = task_tool(
            TaskAction(
                prompt="Resume the terminal task",
                subagent_type=agent_def.name,
                resume=first.task_id,
            ),
            parent,
        )
        assert isinstance(second, TaskObservation)
        assert second.status == "completed"
        assert not canary.exists()

    hook_events = [
        event for event in captured_events if isinstance(event, HookExecutionEvent)
    ]
    rejections = [
        event for event in captured_events if isinstance(event, UserRejectObservation)
    ]
    expected_calls = 2 if resume else 1
    assert len(hook_events) == expected_calls
    assert all(event.blocked for event in hook_events)
    assert len(rejections) == expected_calls
    assert all(event.rejection_source == "hook" for event in rejections)
    assert parent.state.hook_config == parent_hooks
    parent.close()
