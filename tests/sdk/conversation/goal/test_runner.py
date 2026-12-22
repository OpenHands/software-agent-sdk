"""Tests for the /goal driver loop and command parsing."""

from contextlib import closing

import pytest

from openhands.sdk.agent import Agent
from openhands.sdk.conversation import Conversation
from openhands.sdk.conversation.base import BaseConversation
from openhands.sdk.conversation.goal import GoalOutcome, run_goal
from openhands.sdk.conversation.goal.controller import GoalPromptBlocked
from openhands.sdk.event import ActionEvent, HookExecutionEvent, MessageEvent
from openhands.sdk.hooks import HookConfig, HookDefinition, HookMatcher
from openhands.sdk.llm import Message, MessageToolCall, TextContent
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool.builtins.finish import FinishAction
from tests.command_utils import python_command


def _text_llm(*texts: str) -> TestLLM:
    """An LLM scripted to return content-only replies (each finishes a turn)."""
    return TestLLM.from_messages(
        [Message(role="assistant", content=[TextContent(text=t)]) for t in texts]
    )


def _conversation(*agent_turns: str) -> BaseConversation:
    """A conversation whose agent finishes (content-only) on each run()."""
    agent = Agent(llm=_text_llm(*agent_turns), tools=[])
    return Conversation(agent=agent)


_DONE = '{"score": 1.0, "complete": true, "missing": ""}'
_NOT_DONE = '{"score": 0.2, "complete": false, "missing": "tests"}'


@pytest.mark.parametrize("block_first", [True, False], ids=["objective", "correction"])
def test_blocked_goal_prompt_cannot_complete_without_work(tmp_path, block_first):
    command = python_command(
        "import json, sys; text = json.load(sys.stdin)['message']; "
        f"sys.exit(2 if {block_first} or text != 'build x' else 0)"
    )
    hooks = HookConfig(
        user_prompt_submit=[HookMatcher(hooks=[HookDefinition(command=command)])]
    )
    judge = _text_llm(_DONE) if block_first else _text_llm(_NOT_DONE, _DONE)
    agent_llm = _text_llm("first attempt")
    agent = Agent(llm=agent_llm, tools=[])
    with closing(
        Conversation(
            agent=agent, workspace=str(tmp_path), hook_config=hooks, visualizer=None
        )
    ) as conversation:
        with pytest.raises(RuntimeError, match="UserPromptSubmit"):
            run_goal(conversation, "build x", judge)
        assert judge.call_count == (0 if block_first else 1)
        assert judge.remaining_responses == 1
        assert agent_llm.call_count == judge.call_count


@pytest.mark.parametrize("block_first", [True, False], ids=["objective", "correction"])
def test_blocked_goal_with_hook_context(tmp_path, block_first):
    context = python_command('print(\'{"additionalContext": "hook note"}\')')
    veto = python_command(
        "import json, sys; text = json.load(sys.stdin)['message']; "
        f"sys.exit(2 if {block_first} or text != 'build x' else 0)"
    )
    hooks = HookConfig(
        user_prompt_submit=[
            HookMatcher(
                hooks=[HookDefinition(command=context), HookDefinition(command=veto)]
            )
        ]
    )
    judge = _text_llm(_DONE) if block_first else _text_llm(_NOT_DONE, _DONE)
    agent_llm = _text_llm("first attempt", "unexpected second attempt")
    with closing(
        Conversation(
            agent=Agent(llm=agent_llm, tools=[]),
            workspace=str(tmp_path),
            hook_config=hooks,
            visualizer=None,
        )
    ) as conversation:
        with pytest.raises(GoalPromptBlocked):
            run_goal(conversation, "build x", judge)
        assert agent_llm.call_count == judge.call_count == (0 if block_first else 1)
        prompt = [
            e
            for e in conversation.state.events
            if isinstance(e, MessageEvent) and e.source == "user"
        ][-1]
        assert prompt.extended_content[-1].text == "hook note"
        assert all(
            c.text != "hook note"
            for c in prompt.llm_message.content
            if isinstance(c, TextContent)
        )
        veto_events = [
            e
            for e in conversation.state.events
            if isinstance(e, HookExecutionEvent) and e.blocked
        ]
        assert veto_events[-1].message_id == prompt.id


def test_goal_veto_cannot_be_overridden_by_stop_hook(tmp_path):
    marker = tmp_path / "stop-called"
    command = python_command(
        "import sys; from pathlib import Path; "
        f"marker = Path({str(marker)!r}); existed = marker.exists(); "
        "marker.touch(); sys.exit(0 if existed else 2)"
    )
    hooks = HookConfig(
        user_prompt_submit=[
            HookMatcher(
                hooks=[HookDefinition(command=python_command("raise SystemExit(2)"))]
            )
        ],
        stop=[HookMatcher(hooks=[HookDefinition(command=command)])],
    )
    judge = _text_llm(_DONE)
    agent_llm = _text_llm("unexpected attempt")
    with closing(
        Conversation(
            agent=Agent(llm=agent_llm, tools=[]),
            workspace=str(tmp_path),
            hook_config=hooks,
            visualizer=None,
        )
    ) as conversation:
        with pytest.raises(GoalPromptBlocked):
            run_goal(conversation, "build x", judge)
        assert agent_llm.call_count == judge.call_count == 0


def test_goal_checks_a_finish_on_the_last_step(tmp_path):
    marker = tmp_path / "stop-called"
    command = python_command(
        f"from pathlib import Path; Path({str(marker)!r}).touch(); raise SystemExit(2)"
    )
    hooks = HookConfig(stop=[HookMatcher(hooks=[HookDefinition(command=command)])])
    agent_llm = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                tool_calls=[
                    MessageToolCall(
                        id="finish",
                        name="finish",
                        arguments='{"message": "submission"}',
                        origin="completion",
                    )
                ],
            )
        ]
    )
    judge = _text_llm(_DONE)
    with closing(
        Conversation(
            agent=Agent(llm=agent_llm, tools=[]),
            workspace=str(tmp_path),
            hook_config=hooks,
            visualizer=None,
            max_iteration_per_run=1,
        )
    ) as conversation:
        outcome = run_goal(conversation, "build x", judge, max_iterations=1)
        assert isinstance(outcome, GoalOutcome) and outcome.status == "complete"
        assert agent_llm.call_count == judge.call_count == 1
        assert any(
            isinstance(e, ActionEvent) and isinstance(e.action, FinishAction)
            for e in conversation.state.events
        )
        assert not marker.exists()


@pytest.mark.parametrize(
    ("agent_turns", "verdicts", "max_iterations", "status", "iterations"),
    [
        # judge says "done" on the first audit
        (("done",), (_DONE,), 5, "complete", 1),
        # "not done" then "done" -> loops once more, then completes
        (("turn 1", "turn 2"), (_NOT_DONE, _DONE), 5, "complete", 2),
        # never done -> capped at max_iterations
        (("turn 1", "turn 2"), (_NOT_DONE, _NOT_DONE), 2, "capped", 2),
    ],
    ids=["complete-first-audit", "loops-until-complete", "caps-at-max"],
)
def test_run_goal_outcomes(agent_turns, verdicts, max_iterations, status, iterations):
    conversation = _conversation(*agent_turns)
    outcome = run_goal(
        conversation, "build x", _text_llm(*verdicts), max_iterations=max_iterations
    )
    assert isinstance(outcome, GoalOutcome)
    assert outcome.status == status
    assert outcome.iterations == iterations
    assert outcome.verdict.complete is (status == "complete")


@pytest.mark.parametrize(
    ("objective", "max_iterations"),
    [("   ", 5), ("build x", 0)],
    ids=["empty-objective", "bad-max-iterations"],
)
def test_run_goal_rejects_invalid_input(objective, max_iterations):
    with pytest.raises(ValueError):
        run_goal(
            _conversation("noop"),
            objective,
            _text_llm("{}"),
            max_iterations=max_iterations,
        )
