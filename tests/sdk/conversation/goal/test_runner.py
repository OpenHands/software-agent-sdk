"""Tests for the /goal driver loop and command parsing."""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import Mock, patch
from uuid import uuid4

import httpx
import pytest

from openhands.sdk.agent import Agent
from openhands.sdk.conversation import (
    Conversation,
    LocalConversation,
    RemoteConversation,
)
from openhands.sdk.conversation.base import BaseConversation
from openhands.sdk.conversation.goal import (
    Complete,
    Continue,
    GoalAsked,
    GoalOutcome,
    deliver_goal_message,
    goal_admission,
    run_goal,
    run_goal_loop,
)
from openhands.sdk.event import (
    ActionEvent,
    MessageEvent,
    SystemPromptEvent,
)
from openhands.sdk.llm import Message, MessageToolCall, TextContent
from openhands.sdk.security.confirmation_policy import AlwaysConfirm
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import Tool
from openhands.sdk.workspace import RemoteWorkspace
from openhands.tools.ask_user import AskUserTool
from tests.sdk.conversation.confirmation_batch import think_call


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


def test_question_after_correction_preserves_accounting(tmp_path):
    ask = MessageToolCall(
        id="ask1",
        name="ask_user",
        origin="completion",
        arguments='{"question":"Which?", "options":[{"label":"A"},{"label":"B"}]}',
    )
    llm = TestLLM.from_messages(
        [
            Message(role="assistant", content=[TextContent(text="draft")]),
            Message(role="assistant", content=[], tool_calls=[ask]),
        ]
    )
    agent = Agent(llm=llm, tools=[Tool(name=AskUserTool.name)])
    check = Mock(return_value=Continue("clarify"))
    with closing(LocalConversation(agent=agent, workspace=tmp_path)) as conversation:
        result = run_goal(conversation, "write", evaluate=check)
        assert result.status == "interrupted" and result.reason == "pending_ask"
        assert result.ask and result.ask.question == "Which?"
        assert result.iterations == result.followups == 1
        check.assert_called_once()
        waiting = run_goal(conversation, "write", _text_llm(_DONE))
        assert isinstance(waiting, GoalAsked) and waiting.ask_id == result.ask.ask_id


@pytest.mark.parametrize("inspect", [True, False])
def test_last_iteration_can_be_inspected_without_extending_budget(tmp_path, inspect):
    step = Message(role="assistant", content=[], tool_calls=[think_call("a").tool_call])
    agent = Agent(
        llm=TestLLM.from_messages([step]), tools=[], include_default_tools=["ThinkTool"]
    )
    with closing(
        LocalConversation(agent=agent, workspace=tmp_path, max_iteration_per_run=1)
    ) as conversation:
        conversation.send_message("prepare")
        result = run_goal(
            conversation,
            "prepare",
            send_objective=False,
            inspect_iteration_limit=inspect,
            evaluate=lambda ctx: Continue("more"),
            max_followups=0,
        )
        user = [
            e
            for e in conversation.state.events
            if isinstance(e, MessageEvent) and e.source == "user"
        ]
        assert len(user) == 1
        if inspect:
            assert result.status == "capped" and result.followups == 0
            assert result.records[0].boundary == "iteration_limit"
        else:
            assert result.status == "interrupted" and not result.records


def test_repeated_settled_boundary_does_not_authorize_another_check():
    with closing(_conversation("done")) as conversation:
        conversation.send_message("previous")
        conversation.run()
        check = Mock(return_value=Complete())
        result = run_goal(
            conversation, "next", send_objective=False, run=lambda: None, evaluate=check
        )
        assert result.reason == "no_new_work"
        check.assert_not_called()


def test_repeated_judge_goal_id_cannot_run_or_charge_again():
    judge = _text_llm(_DONE, _DONE)
    with closing(_conversation("done", "again")) as conversation:
        run_goal(conversation, "write", judge, goal_id="submission")
        count = len(conversation.state.events)
        with pytest.raises(RuntimeError, match="reconciliation_required"):
            run_goal(conversation, "write", judge, goal_id="submission")
        assert len(conversation.state.events) == count
        assert judge.call_count == 1


def test_running_action_only_requests_approval_after_the_agent_parks(tmp_path):
    admissions = []

    def observe(event):
        if isinstance(event, ActionEvent):
            admissions.append(goal_admission(conversation))

    calls = [think_call(key).tool_call for key in ("a", "b")]
    step = Message(role="assistant", content=[], tool_calls=calls)
    agent = Agent(
        llm=TestLLM.from_messages([step]), tools=[], include_default_tools=["ThinkTool"]
    )
    with closing(
        LocalConversation(agent=agent, workspace=tmp_path, callbacks=[observe])
    ) as conversation:
        conversation.set_confirmation_policy(AlwaysConfirm())
        conversation.send_message("prepare")
        conversation.run()
        assert admissions == ["running", "running"]
        assert goal_admission(conversation) == "pending_approval"


def test_explicit_goal_id_cannot_be_replayed_after_ambiguous_evaluation(tmp_path):
    cid = uuid4()

    def open_session():
        return closing(
            LocalConversation(
                agent=Agent(llm=_text_llm("draft"), tools=[]),
                workspace=tmp_path,
                persistence_dir=str(tmp_path / "saved"),
                conversation_id=cid,
                delete_on_close=False,
            )
        )

    with open_session() as conversation:
        first = run_goal(
            conversation,
            "write",
            goal_id="submission",
            evaluate=Mock(side_effect=TimeoutError()),
        )
        assert first.status == "error"
        assert isinstance(first.error, TimeoutError)
    with open_session() as conversation:
        check = Mock(return_value=Complete())
        retry = run_goal(conversation, "write", goal_id="submission", evaluate=check)
        assert (
            retry.status == "interrupted" and retry.reason == "reconciliation_required"
        )
        check.assert_not_called()


def test_evaluator_cannot_change_persisted_messages():
    def inspect(ctx):
        prompt = next(e for e in ctx.events if isinstance(e, SystemPromptEvent))
        assert prompt.tools and all(t.executor is None for t in prompt.tools)
        for event in ctx.events:
            if isinstance(event, MessageEvent):
                event.llm_message.content = []
        return Complete()

    with closing(_conversation("done")) as conversation:
        result = run_goal(conversation, "write", evaluate=inspect)
        assert result.status == "complete"
        prompt = next(
            e for e in conversation.state.events if isinstance(e, SystemPromptEvent)
        )
        assert any(t.executor is not None for t in prompt.tools)
        messages = [
            e.llm_message.content
            for e in conversation.state.events
            if isinstance(e, MessageEvent)
        ]
        assert messages == [[TextContent(text="write")], [TextContent(text="done")]]


@pytest.mark.parametrize("delivery", ["blocked", "delivered", None])
@patch("openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient")
def test_delivery_before_remote_websocket_echo(ws, delivery):
    state = {"id": str(uuid4()), "execution_status": "idle"}
    sent = []

    def serve(request):
        if request.url.path.endswith("/events/search"):
            return httpx.Response(200, json={"items": []})
        if request.url.path.endswith("/goal/boundary"):
            if delivery is None:
                return httpx.Response(404)
            data = json.loads(request.content)
            reply = {"revision": "head", "generation": "initial", "start": 0}
            if data["operation"] == "send":
                assert data["revision"] == "head"
                sent.append(data["feedback"])
                reply["delivery"] = delivery
                if delivery == "blocked":
                    reply["reason"] = "blocked"
            return httpx.Response(200, json=reply)
        assert request.url.path.endswith("/conversations")
        return httpx.Response(200, json=state)

    workspace = RemoteWorkspace(host="http://test", working_dir="/tmp")
    with httpx.Client(
        transport=httpx.MockTransport(serve), base_url="http://test"
    ) as client:
        workspace._client = client
        with closing(
            RemoteConversation(
                agent=Agent(llm=_text_llm(), tools=[]),
                workspace=workspace,
                visualizer=None,
            )
        ) as conversation:
            if delivery is None:
                check = Mock(return_value=Complete())
                result = run_goal(conversation, "write", evaluate=check)
                assert result.reason == "unsupported_remote_goal"
                check.assert_not_called()
                assert not sent
            else:
                assert deliver_goal_message(conversation, "fix tests") == delivery
                assert sent == ["fix tests"]


@pytest.mark.parametrize("replace_task", [False, True])
@patch("openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient")
def test_custom_remote_delivery_uses_checked_revision_across_threads(ws, replace_task):
    head = "initial"
    events = []
    sent = []

    def serve(request):
        nonlocal head
        if request.url.path.endswith("/events/search"):
            return httpx.Response(200, json={"items": events})
        if request.url.path.endswith("/conversations"):
            return httpx.Response(
                200, json={"id": str(uuid4()), "execution_status": "idle"}
            )
        assert request.url.path.endswith("/goal/boundary")
        data = json.loads(request.content)
        reply = {}
        if data["operation"] == "send":
            if data["revision"] != head:
                reply["reason"] = "superseded"
            else:
                sent.append(data["feedback"])
                head = data["feedback"]
                reply["delivery"] = "delivered"
        elif data["operation"] == "run":
            assert data["revision"] == head
            message = Message(role="assistant", content=[TextContent(text="draft")])
            event = MessageEvent(source="agent", llm_message=message)
            events.append(event.model_dump(mode="json"))
            head = event.id
        elif data["operation"] == "inspect":
            assert data["generation"] == sent[-1]
            assert data["start"] == len(events) - 1
            reply.update(boundary="finished", event_ids=[head])
        reply.update(revision=head, generation=head, start=len(events))
        return httpx.Response(200, json=reply)

    def deliver(text):
        nonlocal head
        if text == "fix" and replace_task:
            head = "other task"
        return pool.submit(deliver_goal_message, conversation, text).result(timeout=3)

    workspace = RemoteWorkspace(host="http://test", working_dir="/tmp")
    with (
        httpx.Client(
            transport=httpx.MockTransport(serve), base_url="http://test"
        ) as client,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        workspace._client = client
        with closing(
            RemoteConversation(
                agent=Agent(llm=_text_llm(), tools=[]),
                workspace=workspace,
                visualizer=None,
            )
        ) as conversation:
            check = Mock(side_effect=[Continue("fix"), Complete()])
            result = run_goal_loop(
                "task",
                conversation=conversation,
                send_objective=True,
                run=lambda: conversation.run(blocking=False),
                evaluate=check,
                deliver=deliver,
                max_followups=1,
            )
            assert result.status == ("interrupted" if replace_task else "complete")
            assert sent == (["task"] if replace_task else ["task", "fix"])
            assert check.call_args.args[0].events[-1].id == events[-1]["id"]
