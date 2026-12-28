"""Tests for the /goal driver loop and command parsing."""

import json
from contextlib import closing
from typing import Any, cast

import pytest

from openhands.sdk.agent import Agent
from openhands.sdk.conversation import Conversation
from openhands.sdk.conversation.goal import (
    Complete,
    Continue,
    GoalOutcome,
    GoalResult,
    Stop,
    run_goal,
)
from openhands.sdk.conversation.goal.controller import GoalPromptBlocked
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.event import ActionEvent, HookExecutionEvent, MessageEvent
from openhands.sdk.hooks import HookConfig, HookDefinition, HookMatcher
from openhands.sdk.llm import (
    ImageContent,
    Message,
    MessageToolCall,
    TextContent,
    content_to_str,
)
from openhands.sdk.llm.exceptions import FunctionCallValidationError
from openhands.sdk.security.confirmation_policy import AlwaysConfirm
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool.builtins.finish import FinishAction
from tests.command_utils import python_command
from tests.sdk.conversation.confirmation_batch import think_call


def _text_llm(*texts: str) -> TestLLM:
    """An LLM scripted to return content-only replies (each finishes a turn)."""
    return TestLLM.from_messages(
        [Message(role="assistant", content=[TextContent(text=t)]) for t in texts]
    )


def _conversation(*agent_turns: str) -> LocalConversation:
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


@pytest.mark.parametrize("with_text", [True, False], ids=["mixed", "image-only"])
def test_message_objective_and_attempt_events(with_text):
    image = ImageContent(image_urls=["https://example.org/diagram.png"])
    objective = Message(
        role="user",
        content=[TextContent(text="Label this"), image] if with_text else [image],
    )
    attempts = []

    def evaluate(check):
        attempts.append(check.attempt_events)
        return Continue("Check the units") if check.round == 1 else Complete()

    with closing(_conversation("prior answer", "draft", "corrected")) as conversation:
        conversation.agent.llm.capability_overrides = {"supports_vision": True}
        conversation.agent.llm.inline_image_urls = False
        conversation.send_message("prior task")
        conversation.run()
        result = run_goal(conversation, objective, evaluate=evaluate)
        assert result.status == "complete"
        prompts = [
            e.llm_message.content
            for e in conversation.state.active_branch()
            if isinstance(e, MessageEvent) and e.sender == "goal"
        ]
        assert prompts == [objective.content, [TextContent(text="Check the units")]]
        for events, expected in zip(attempts, ["draft", "corrected"], strict=True):
            messages = [e.llm_message for e in events if isinstance(e, MessageEvent)]
            assert [content_to_str(m.content) for m in messages] == [[expected]]


@pytest.mark.parametrize(
    "objective",
    [
        Message(role="assistant", content=[TextContent(text="done")]),
        Message(role="user", content=[TextContent(text="  ")]),
        Message(role="user", content=[ImageContent(image_urls=[])]),
    ],
)
def test_invalid_message_objective_rejected_before_delivery(objective):
    with closing(_conversation("unreachable")) as conversation:
        with pytest.raises(ValueError, match="objective"):
            run_goal(conversation, objective, evaluate=lambda _: Complete())
        assert conversation.state.last_user_message_id is None


def test_internal_tool_retry_stays_in_the_same_attempt():
    llm = TestLLM.from_messages(
        [
            FunctionCallValidationError("Malformed tool arguments"),
            Message(role="assistant", content=[TextContent(text="fixed")]),
        ]
    )
    with closing(Conversation(agent=Agent(llm=llm, tools=[]))) as conversation:
        result = run_goal(conversation, "work", evaluate=lambda _: Complete())
        assert result == GoalResult("complete", 1)
        assert llm.call_count == 2


def test_user_input_during_attempt_cannot_satisfy_goal():
    def steer(event):
        if isinstance(event, MessageEvent) and event.source == "agent":
            if event.llm_message.content == [TextContent(text="first")]:
                conversation.send_message("a different task")

    agent = Agent(llm=_text_llm("first", "different answer"), tools=[])
    with closing(Conversation(agent=agent, callbacks=[steer])) as conversation:
        result = run_goal(
            conversation, "first task", evaluate=lambda _: pytest.fail("stale check")
        )
        assert result == GoalResult("interrupted", 0, "new_input")


def test_callable_followup_limit():
    conversation = _conversation("one", "two", "three")
    rounds = []

    def evaluate(check):
        rounds.append((check.round, check.remaining_followups, check.stop_reason))
        return Continue(f"fix {check.round}")

    result = run_goal(conversation, "build x", evaluate=evaluate, max_followups=2)
    assert result.status == "capped"
    assert result.iterations == 3
    assert rounds == [(1, 2, "finished"), (2, 1, "finished"), (3, 0, "finished")]
    messages = [
        e
        for e in conversation.state.events
        if isinstance(e, MessageEvent) and e.sender == "goal"
    ]
    assert len(messages) == 3
    assert [content_to_str(e.llm_message.content)[0] for e in messages] == [
        "build x",
        "fix 1",
        "fix 2",
    ]


@pytest.mark.parametrize(
    "activity", ["message", "pause", "branch", "reaction", "confirmation"]
)
@pytest.mark.parametrize(
    ("decision", "expected"),
    [
        (Complete("ok"), GoalResult("complete", 1, value="ok")),
        (Stop("review", "evidence"), GoalResult("stopped", 1, "review", "evidence")),
        (Continue("fix"), GoalResult("capped", 1, "followup_limit")),
        (Continue("fix"), None),
    ],
)
def test_new_activity_during_check(activity, decision, expected):
    conversation = _conversation("done", "corrected")
    calls = []

    def evaluate(check):
        calls.append(check.round)
        if check.round > 1:
            return Complete()
        if activity == "message":
            conversation.send_message("new instruction")
        elif activity == "pause":
            conversation.pause()
        elif activity == "branch":
            conversation.navigate_to(conversation.state.active_branch()[0].id)
        elif activity == "confirmation":
            conversation.set_confirmation_policy(AlwaysConfirm())
        else:
            conversation.react("+1")
        return decision

    if expected is not None:
        assert (
            run_goal(conversation, "build x", evaluate=evaluate, max_followups=0)
            == expected
        )
    elif activity == "confirmation":
        with pytest.raises(ValueError, match="Turn off confirmation"):
            run_goal(conversation, "build x", evaluate=evaluate)
    else:
        result = run_goal(conversation, "build x", evaluate=evaluate)
        if activity == "reaction":
            assert result == GoalResult("complete", 2)
            assert calls == [1, 2]
            return
        assert result == GoalResult(
            "interrupted", 1, "paused" if activity == "pause" else "new_input"
        )
    assert calls == [1]


def test_callback_error_and_bad_decision():
    def fail(_):
        raise LookupError("unavailable")

    with pytest.raises(LookupError, match="unavailable"):
        run_goal(_conversation("done"), "build x", evaluate=fail)
    with pytest.raises(TypeError):
        run_goal(_conversation("done"), "build x", evaluate=cast(Any, lambda _: True))
    with pytest.raises(ValueError):
        Continue(" ")


def test_budget_prevents_continuation():
    conversation = _conversation("done")

    def evaluate(_):
        conversation.max_budget_per_run = 0
        return Continue("try again")

    result = run_goal(conversation, "build x", evaluate=evaluate)
    assert (result.status, result.reason, result.iterations) == ("capped", "budget", 1)


def test_final_step_finish_is_a_finished_boundary():
    llm = TestLLM.from_messages([_call("finish", message="Done")])
    conversation = Conversation(agent=Agent(llm=llm, tools=[]), max_iteration_per_run=1)
    result = run_goal(
        conversation, "build x", evaluate=lambda check: Complete(check.stop_reason)
    )
    assert result.value == "finished"


def test_goal_finishes_without_replaying_trailing_tools(tmp_path):
    reply = _call("finish", message="done")
    extra = _call("think", call_id="extra", thought="discard")
    assert reply.tool_calls and extra.tool_calls
    reply.tool_calls.extend(extra.tool_calls)
    agent_llm = TestLLM.from_messages(
        [reply, _call("finish", call_id="next", message="fixed")]
    )
    with closing(
        Conversation(
            agent=Agent(
                llm=agent_llm,
                tools=[],
                include_default_tools=["FinishTool", "ThinkTool"],
            ),
            workspace=str(tmp_path),
            visualizer=None,
        )
    ) as conversation:
        outcome = run_goal(conversation, "build x", _text_llm(_NOT_DONE, _DONE))
        assert isinstance(outcome, GoalOutcome)
        assert outcome.status == "complete"
        assert outcome.iterations == agent_llm.call_count == 2
        assert conversation.state.waiting_actions() == []


def _call(name, *, call_id="call", **arguments):
    return Message(
        role="assistant",
        content=[],
        tool_calls=[
            MessageToolCall(
                id=call_id,
                name=name,
                arguments=json.dumps(arguments),
                origin="completion",
            )
        ],
    )


@pytest.mark.parametrize("limit", [1, 10])
def test_checks_iteration_limit_and_stuck(tmp_path, limit):
    messages: list[Message | Exception] = [
        _call("think", thought="checking", call_id=f"call-{i}") for i in range(5)
    ]
    llm = TestLLM.from_messages(messages)
    conversation = Conversation(
        agent=Agent(llm=llm, tools=[], include_default_tools=["ThinkTool"]),
        workspace=str(tmp_path),
        max_iteration_per_run=limit,
    )
    result = run_goal(
        conversation, "build x", evaluate=lambda check: Complete(check.stop_reason)
    )
    assert result.value == ("iteration_limit" if limit == 1 else "stuck")


def test_goal_callable_not_evaluated_when_prompt_is_blocked(tmp_path):
    conversation = Conversation(
        agent=Agent(llm=_text_llm("unreachable"), tools=[]),
        workspace=str(tmp_path),
        hook_config=HookConfig(
            user_prompt_submit=[HookMatcher(hooks=[HookDefinition(command="exit 2")])]
        ),
    )
    result = run_goal(
        conversation,
        "build x",
        evaluate=lambda _: pytest.fail("vetoed work was checked"),
    )
    assert (result.status, result.reason, result.iterations) == (
        "interrupted",
        "blocked",
        0,
    )


def test_remote_branch_preserves_parent_order_and_rejects_missing_parent():
    from unittest.mock import MagicMock

    from openhands.sdk.conversation.goal.runner import _remote_branch
    from openhands.sdk.conversation.impl.remote_conversation import RemoteConversation
    from openhands.sdk.event.types import ROOT_PARENT_ID

    conversation = MagicMock(spec=RemoteConversation)
    root = MessageEvent(
        source="user",
        llm_message=Message(role="user", content=[TextContent(text="root")]),
        parent_id=ROOT_PARENT_ID,
    )
    parent = MessageEvent(
        source="agent",
        llm_message=Message(role="assistant", content=[TextContent(text="parent")]),
        parent_id=root.id,
    )
    leaf = MessageEvent(
        source="user",
        llm_message=Message(role="user", content=[TextContent(text="leaf")]),
        parent_id=parent.id,
    )
    abandoned = MessageEvent(
        source="agent",
        llm_message=Message(role="assistant", content=[TextContent(text="abandoned")]),
        parent_id=root.id,
    )
    conversation.state.events._fetch_events.return_value = [
        root,
        leaf,
        parent,
        abandoned,
    ]
    assert _remote_branch(conversation, {"leaf_event_id": leaf.id}) == [
        root,
        parent,
        leaf,
    ]
    assert _remote_branch(conversation, {"leaf_event_id": None}) == []
    conversation.state.events._fetch_events.return_value = [root, leaf, abandoned]
    with pytest.raises(RuntimeError, match="incomplete remote branch"):
        _remote_branch(conversation, {"leaf_event_id": leaf.id})


def test_remote_goal_refuses_unmatched_action_even_with_confirmation_off():
    from unittest.mock import MagicMock

    from openhands.sdk.conversation.impl.remote_conversation import (
        RemoteConversation,
        RemoteState,
    )
    from openhands.sdk.event.types import ROOT_PARENT_ID
    from openhands.sdk.security.confirmation_policy import NeverConfirm

    action = think_call("call").model_copy(update={"parent_id": ROOT_PARENT_ID})
    leaf = MessageEvent(
        source="agent",
        llm_message=Message(role="assistant", content=[TextContent(text="done")]),
        parent_id=action.id,
    )
    conversation = MagicMock(spec=RemoteConversation)
    state = MagicMock(spec=RemoteState)
    conversation.state = state
    state.refresh_from_server.return_value = {
        "confirmation_policy": NeverConfirm().model_dump(),
        "execution_status": "finished",
        "leaf_event_id": leaf.id,
    }
    state.events._fetch_events.return_value = [action, leaf]
    judge = _text_llm(_DONE)
    with pytest.raises(ValueError, match="Resolve pending tool calls"):
        run_goal(conversation, "build x", judge)
    conversation.send_message.assert_not_called()
    conversation.run.assert_not_called()
    assert judge.call_count == 0


@pytest.mark.parametrize("status", ["idle", "running", "deleting", "paused"])
def test_remote_judge_requires_a_settled_run(status):
    from unittest.mock import MagicMock

    from openhands.sdk.conversation.impl.remote_conversation import (
        RemoteConversation,
        RemoteState,
    )
    from openhands.sdk.security.confirmation_policy import NeverConfirm

    conversation = MagicMock(spec=RemoteConversation)
    conversation._pause_requests = 0
    state = MagicMock(spec=RemoteState)
    conversation.state = state
    active = {
        "confirmation_policy": NeverConfirm().model_dump(),
        "execution_status": "idle",
    }
    state.refresh_from_server.side_effect = [
        active,
        active,
        dict(active, execution_status=status),
    ]
    state.events._fetch_events.return_value = []
    judge = _text_llm(_DONE)
    with pytest.raises(RuntimeError, match=status):
        run_goal(conversation, "build x", judge)
    assert judge.call_count == 0


def test_correction_is_interrupted_when_navigating_to_a_tool_call(tmp_path):
    llm = TestLLM.from_messages([_call("finish", message="done")])
    with closing(
        Conversation(
            agent=Agent(llm=llm, tools=[]), workspace=str(tmp_path), visualizer=None
        )
    ) as conversation:

        def evaluate(check):
            action = next(
                e for e in check.conversation.state.events if isinstance(e, ActionEvent)
            )
            check.conversation.navigate_to(action.id)
            return Continue("fix")

        result = run_goal(conversation, "build x", evaluate=evaluate)
        assert result == GoalResult("interrupted", 1, "new_input")
        assert llm.call_count == 1
        with pytest.raises(ValueError, match="Resolve pending tool calls"):
            run_goal(conversation, "another task", evaluate=evaluate)


def test_navigation_during_goal_startup_abandons_attempt(monkeypatch):
    with closing(_conversation("prior answer")) as conversation:
        conversation.send_message("prior objective")
        conversation.run()
        previous = conversation.state.leaf_event_id
        monkeypatch.setattr(
            conversation,
            "_wait_for_late_mcp_tools",
            lambda: conversation.navigate_to(previous),
        )
        result = run_goal(
            conversation, "new objective", evaluate=lambda _: pytest.fail("stale check")
        )
        assert result.status == "interrupted"
        assert result.reason == "new_input"
        assert conversation.state.leaf_event_id == previous


@pytest.mark.parametrize(
    ("done", "limit", "expected"),
    [(True, 2, "complete"), (False, 1, "capped"), (False, 2, "interrupted")],
)
def test_judge_does_not_correct_over_new_input(monkeypatch, done, limit, expected):
    from openhands.sdk.conversation.goal import controller

    judge = _text_llm(_DONE if done else _NOT_DONE)
    audit = controller.judge_goal
    with closing(_conversation("done")) as conversation:

        def interject(*args, **kwargs):
            conversation.send_message("next request")
            return audit(*args, **kwargs)

        monkeypatch.setattr(controller, "judge_goal", interject)
        if expected == "interrupted":
            with pytest.raises(RuntimeError, match="new_input"):
                run_goal(conversation, "build x", judge, max_iterations=limit)
        else:
            outcome = run_goal(conversation, "build x", judge, max_iterations=limit)
            assert isinstance(outcome, GoalOutcome) and outcome.status == expected
        assert judge.call_count == 1
        assert [
            content_to_str(e.llm_message.content)[0]
            for e in conversation.state.events
            if isinstance(e, MessageEvent) and e.source == "user"
        ] == ["build x", "next request"]
