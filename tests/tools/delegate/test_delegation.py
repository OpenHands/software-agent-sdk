"""Tests for reading stored legacy delegation events."""

import json
import warnings

from openhands.sdk.agent.utils import fix_malformed_tool_arguments
from openhands.sdk.llm import TextContent
from openhands.sdk.tool import Action, Observation
from openhands.tools.delegate import DelegateAction, DelegateObservation


def test_delegate_action_creation():
    """Test creating DelegateAction instances."""
    # Test spawn action
    spawn_action = DelegateAction(command="spawn", ids=["agent1", "agent2"])
    assert spawn_action.command == "spawn"
    assert spawn_action.ids == ["agent1", "agent2"]
    assert spawn_action.tasks is None

    # Test delegate action
    delegate_action = DelegateAction(
        command="delegate",
        tasks={"agent1": "Analyze code quality", "agent2": "Write tests"},
    )
    assert delegate_action.command == "delegate"
    assert delegate_action.tasks == {
        "agent1": "Analyze code quality",
        "agent2": "Write tests",
    }
    assert delegate_action.ids is None


def test_delegate_observation_creation():
    """Test creating DelegateObservation instances."""
    # Test spawn observation with string output
    spawn_observation = DelegateObservation.from_text(
        text="spawn: Sub-agents created successfully",
        command="spawn",
    )
    assert isinstance(spawn_observation.content, list)
    assert spawn_observation.text == "spawn: Sub-agents created successfully"
    # Verify to_llm_content returns TextContent
    llm_content = spawn_observation.to_llm_content
    assert len(llm_content) == 1
    assert isinstance(llm_content[0], TextContent)
    assert llm_content[0].text == "spawn: Sub-agents created successfully"

    # Test delegate observation with string output
    delegate_observation = DelegateObservation.from_text(
        text=(
            "delegate: Tasks completed successfully\n\nResults:\n"
            "1. Result 1\n2. Result 2"
        ),
        command="delegate",
    )
    assert isinstance(delegate_observation.content, list)
    assert "Tasks completed successfully" in delegate_observation.text
    assert "Result 1" in delegate_observation.text
    assert "Result 2" in delegate_observation.text
    # Verify to_llm_content
    llm_content = delegate_observation.to_llm_content
    assert len(llm_content) == 1
    assert isinstance(llm_content[0], TextContent)
    assert "Tasks completed successfully" in llm_content[0].text


def test_issue_2216():
    """Reproduce issue #2216: DelegateAction rejects tasks sent as a JSON string.

    When an LLM serialises the `tasks` dict as a JSON *string* (instead of a
    JSON object), the values inside that string may contain newlines.  After the
    outer `json.loads` of the tool-call arguments the `\\n` escapes become
    real newline characters, which makes the inner string invalid JSON.
    `fix_malformed_tool_arguments` silently fails to parse it and passes the
    raw string to `DelegateAction.model_validate`, which then raises a
    `ValidationError`.

    Ref: https://github.com/OpenHands/software-agent-sdk/issues/2216
    """
    # Raw JSON exactly as the LLM emits it — tasks is a *string*, not an object,
    # and the task description contains a ``\n`` (valid JSON escape for newline).
    raw_llm_args = (
        '{"command": "delegate",'
        ' "tasks": "{\\"batch1\\": \\"Build TWO apps\\nFollow instructions\\"}"}'
    )

    # Outer parse succeeds — tasks is now a Python str with a real newline.
    arguments = json.loads(raw_llm_args)
    assert isinstance(arguments["tasks"], str)
    assert "\n" in arguments["tasks"]

    # fix_malformed_tool_arguments should convert it to a dict
    # so that model_validate accepts it.
    fixed = fix_malformed_tool_arguments(arguments, DelegateAction)
    action = DelegateAction.model_validate(fixed)
    assert isinstance(action.tasks, dict)
    assert action.tasks == {"batch1": "Build TWO apps\nFollow instructions"}


def test_legacy_models_remain_readable_without_deprecation_warnings():
    with warnings.catch_warnings():
        warnings.simplefilter("error", DeprecationWarning)
        action = Action.model_validate(
            {
                "kind": "DelegateAction",
                "command": "delegate",
                "tasks": {"worker": "Do it"},
            }
        )
        observation = Observation.model_validate(
            {"kind": "DelegateObservation", "command": "delegate", "content": []}
        )
    assert isinstance(action, DelegateAction)
    assert action.tasks == {"worker": "Do it"}
    assert isinstance(observation, DelegateObservation)
    assert Action.model_validate_json(action.model_dump_json()) == action
    assert Observation.model_validate_json(observation.model_dump_json()) == observation
