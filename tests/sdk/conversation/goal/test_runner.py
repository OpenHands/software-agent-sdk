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
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.conversation.goal import (
    Complete,
    Continue,
    GoalOutcome,
    Stop,
    goal_admission,
    run_goal,
)
from openhands.sdk.event import (
    ActionEvent,
    ConversationStateUpdateEvent,
    MessageEvent,
    ObservationEvent,
    SystemPromptEvent,
)
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.llm.exceptions import LLMContentPolicyViolationError, LLMTimeoutError
from openhands.sdk.security.confirmation_policy import AlwaysConfirm
from openhands.sdk.testing import TestLLM
from openhands.sdk.workspace import RemoteWorkspace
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
        outcome = run_goal(conversation, "write", judge, goal_id="submission")
        assert isinstance(outcome, GoalOutcome)
        count = len(conversation.state.events)
        assert run_goal(conversation, "write", judge, goal_id="submission") == outcome
        outcome.verdict.complete = False
        repeated = run_goal(conversation, "write", judge, goal_id="submission")
        assert isinstance(repeated, GoalOutcome) and repeated.verdict.complete
        assert len(conversation.state.events) == count
        assert judge.call_count == 1


@pytest.mark.parametrize("max_iterations", [1, 2])
def test_legacy_judge_inspects_iteration_limit_and_can_continue(
    tmp_path, max_iterations
):
    step = Message(role="assistant", content=[], tool_calls=[think_call("a").tool_call])
    done = Message(role="assistant", content=[TextContent(text="done")])
    llm = TestLLM.from_messages([step, done])
    agent = Agent(llm=llm, tools=[], include_default_tools=["ThinkTool"])
    judge = _text_llm(_NOT_DONE, _DONE)
    with closing(
        LocalConversation(agent=agent, workspace=tmp_path, max_iteration_per_run=1)
    ) as conversation:
        outcome = run_goal(conversation, "write", judge, max_iterations=max_iterations)
        assert isinstance(outcome, GoalOutcome)
        assert outcome.status == ("complete" if max_iterations == 2 else "capped")
        assert outcome.iterations == judge.call_count == max_iterations
        assert llm.call_count == max_iterations


@pytest.mark.parametrize(
    "change", ["objective", "evaluator", "user", "pause", "navigate"]
)
def test_terminal_goal_id_requires_the_same_request_and_revision(change):
    check = Mock(return_value=Complete())
    with closing(_conversation("done", "unused")) as conversation:
        result = run_goal(conversation, "write", goal_id="submission", evaluate=check)
        assert result.status == "complete"
        objective = "write"
        retry_check = check
        if change == "objective":
            objective = "another task"
        elif change == "evaluator":
            retry_check = Mock(return_value=Stop("changed"))
        elif change == "user":
            conversation.send_message("another task")
        elif change == "pause":
            conversation.pause()
        else:
            assert isinstance(conversation, LocalConversation)
            conversation.navigate_to(None)
        retry = run_goal(
            conversation, objective, goal_id="submission", evaluate=retry_check
        )
        assert (
            retry.status == "interrupted" and retry.reason == "reconciliation_required"
        )
        assert check.call_count == 1


def test_explicit_goal_id_resumes_agent_work_after_model_failure(tmp_path):
    draft = Message(role="assistant", content=[TextContent(text="draft")])
    step = Message(role="assistant", content=[], tool_calls=[think_call("a").tool_call])
    done = Message(role="assistant", content=[TextContent(text="done")])
    llm = TestLLM.from_messages([draft, step, LLMTimeoutError(), done])
    agent = Agent(llm=llm, tools=[], include_default_tools=["ThinkTool"])
    check = Mock(side_effect=[Continue("fix"), Complete("checked")])

    with closing(LocalConversation(agent=agent, workspace=tmp_path)) as conversation:
        with pytest.raises(ConversationRunError):
            run_goal(conversation, "write", goal_id="submission", evaluate=check)
        result = run_goal(conversation, "write", goal_id="submission", evaluate=check)
        assert result.status == "complete" and result.value == "checked"
        assert result.iterations == 2 and result.followups == 1
        assert [call.args[0].round for call in check.call_args_list] == [1, 2]
        events = conversation.state.events
        assert sum(isinstance(e, ActionEvent) for e in events) == 1
        assert sum(isinstance(e, ObservationEvent) for e in events) == 1
        assert [
            e.llm_message.content
            for e in events
            if isinstance(e, MessageEvent) and e.source == "user"
        ] == [[TextContent(text="write")], [TextContent(text="fix")]]
        assert llm.call_count == 4


@pytest.mark.parametrize("replace_task", [False, True])
def test_explicit_goal_id_can_retry_no_work_model_error(replace_task):
    done = Message(role="assistant", content=[TextContent(text="done")])
    llm = TestLLM.from_messages([LLMTimeoutError(), done])
    check = Mock(return_value=Complete())
    with closing(Conversation(agent=Agent(llm=llm, tools=[]))) as conversation:
        with pytest.raises(ConversationRunError):
            run_goal(conversation, "write", goal_id="submission", evaluate=check)
        if replace_task:
            conversation.send_message("new task")
        retry = run_goal(conversation, "write", goal_id="submission", evaluate=check)
        assert retry.status == ("interrupted" if replace_task else "complete")
        assert check.call_count == int(not replace_task)
        assert llm.call_count == 1 + int(not replace_task)
        assert (
            sum(
                isinstance(e, MessageEvent)
                and e.llm_message.content == [TextContent(text="write")]
                for e in conversation.state.events
            )
            == 1
        )


@pytest.mark.parametrize("wrapper", [False, True])
def test_explicit_goal_id_holds_ambiguous_run_failure(wrapper):
    failure = LLMTimeoutError() if wrapper else RuntimeError("unknown failure")
    done = Message(role="assistant", content=[TextContent(text="done")])
    llm = TestLLM.from_messages([failure, done])
    check = Mock(return_value=Complete())
    with closing(Conversation(agent=Agent(llm=llm, tools=[]))) as conversation:

        def custom_run():
            conversation.run()

        run = custom_run if wrapper else None
        with pytest.raises(ConversationRunError):
            run_goal(
                conversation, "write", goal_id="submission", evaluate=check, run=run
            )
        retry = run_goal(
            conversation, "write", goal_id="submission", evaluate=check, run=run
        )
        assert (
            retry.status == "interrupted" and retry.reason == "reconciliation_required"
        )
        check.assert_not_called()
        assert llm.call_count == 1


@pytest.mark.parametrize("change", ["evaluate", "run", "can_run"])
def test_explicit_goal_id_rejects_replaced_callbacks(change):
    with closing(_conversation("done", "unused")) as conversation:
        check = Mock(return_value=Complete("old result"))
        new_callback = Mock(return_value=Stop("changed"))

        def can_run():
            return True

        def invoke(replaced):
            return run_goal(
                conversation,
                "write",
                goal_id="submission",
                max_followups=0,
                run=new_callback if replaced and change == "run" else conversation.run,
                evaluate=new_callback if replaced and change == "evaluate" else check,
                can_run=new_callback if replaced and change == "can_run" else can_run,
            )

        assert invoke(False).status == "complete"
        retry = invoke(True)
        assert (
            retry.status == "interrupted" and retry.reason == "reconciliation_required"
        )
        new_callback.assert_not_called()


@pytest.mark.parametrize("after_feedback", [False, True])
def test_explicit_goal_id_retains_the_budget_cap_after_delivery(after_feedback):
    restored = False
    check = Mock(side_effect=[Continue("fix"), Complete()])

    with closing(_conversation("draft", "unused")) as conversation:

        def can_run():
            blocked_after = "fix" if after_feedback else "write"
            return restored or not any(
                isinstance(e, MessageEvent)
                and e.source == "user"
                and e.llm_message.content == [TextContent(text=blocked_after)]
                for e in conversation.state.events
            )

        result = run_goal(
            conversation, "write", evaluate=check, goal_id="submission", can_run=can_run
        )
        assert result.status == "capped" and result.reason == "budget_exhausted"
        assert result.iterations == result.followups == int(after_feedback)
        count = len(conversation.state.events)
        restored = True
        retry = run_goal(
            conversation, "write", evaluate=check, goal_id="submission", can_run=can_run
        )
        assert retry is result
        assert len(conversation.state.events) == count
        assert check.call_count == int(after_feedback)


def test_explicit_goal_id_retries_judge_without_repeating_agent_work():
    judge = TestLLM.from_messages(
        [
            Message(role="assistant", content=[TextContent(text=_NOT_DONE)]),
            LLMTimeoutError(),
            Message(role="assistant", content=[TextContent(text=_DONE)]),
        ]
    )
    with closing(_conversation("draft", "done")) as conversation:
        with pytest.raises(LLMTimeoutError):
            run_goal(conversation, "write", judge, goal_id="submission")
        outcome = run_goal(conversation, "write", judge, goal_id="submission")
        assert isinstance(outcome, GoalOutcome)
        assert outcome.status == "complete" and outcome.iterations == 2
        assert judge.call_count == 3
        assert isinstance(conversation, LocalConversation)
        assert isinstance(conversation.agent.llm, TestLLM)
        assert conversation.agent.llm.call_count == 2
        assert (
            sum(
                isinstance(e, MessageEvent) and e.source == "user"
                for e in conversation.state.events
            )
            == 2
        )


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


@pytest.mark.parametrize("completed", [False, True])
def test_explicit_goal_id_persists_a_claim_without_serializing_value(
    tmp_path, completed
):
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
        value = object()
        first = run_goal(
            conversation,
            "write",
            goal_id="submission",
            evaluate=Mock(return_value=Complete(value))
            if completed
            else Mock(side_effect=TimeoutError()),
        )
        if completed:
            assert first.status == "complete" and first.value is value
            terminal = next(
                e
                for e in conversation.state.events
                if isinstance(e, ConversationStateUpdateEvent)
                and e.key == "goal_call_terminal"
            )
            assert set(terminal.value) == {"id", "status", "iterations"}
            assert terminal.value["status"] == "complete"
        else:
            assert first.status == "error"
            assert isinstance(first.error, TimeoutError)
    with open_session() as conversation:
        check = Mock(return_value=Complete())
        retry = run_goal(conversation, "write", goal_id="submission", evaluate=check)
        assert retry.status == "interrupted"
        assert retry.reason == (
            "prior_terminal_result_unavailable"
            if completed
            else "reconciliation_required"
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
            check = Mock(return_value=Complete())
            run = Mock()
            result = run_goal(
                conversation,
                "write",
                evaluate=check,
                run=run,
                can_run=lambda: not sent,
            )
            reason = {
                None: "unsupported_remote_goal",
                "blocked": "blocked",
                "delivered": "budget_exhausted",
            }[delivery]
            assert result.reason == reason
            assert result.status == (
                "capped" if delivery == "delivered" else "interrupted"
            )
            check.assert_not_called()
            run.assert_not_called()
            assert sent == ([] if delivery is None else ["write"])


@pytest.mark.parametrize("replace_task", [None, "before_delivery", "after_delivery"])
@patch("openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient")
def test_remote_goal_uses_checked_revision_and_delivery_receipt(ws, replace_task):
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
            correction = data["feedback"] == "fix"
            if correction and replace_task == "before_delivery":
                head = "other task"
            if data["revision"] != head:
                reply["reason"] = "superseded"
            else:
                sent.append(data["feedback"])
                head = data["feedback"]
                reply["delivery"] = "delivered"
                if correction and replace_task == "after_delivery":
                    reply["reason"] = "superseded"
                    head = "other task"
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
            result = run_goal(
                conversation,
                "task",
                run=lambda: pool.submit(conversation.run, blocking=False).result(
                    timeout=3
                ),
                evaluate=check,
                max_followups=1,
            )
            assert result.status == ("interrupted" if replace_task else "complete")
            delivered = replace_task != "before_delivery"
            assert result.followups == int(delivered)
            assert result.records[0].delivery == (
                "delivered" if delivered else "superseded"
            )
            assert sent == (["task", "fix"] if delivered else ["task"])
            assert len(events) == check.call_count == (1 if replace_task else 2)
            assert check.call_args.args[0].events[-1].id == events[-1]["id"]


def test_filtered_turn_allows_one_explicit_check_at_a_fresh_limit(tmp_path):
    llm = TestLLM.from_messages([LLMContentPolicyViolationError("filtered")])
    with closing(
        LocalConversation(
            agent=Agent(llm=llm, tools=[]), workspace=tmp_path, max_iteration_per_run=1
        )
    ) as conversation:
        check = Mock(return_value=Complete("verified"))
        result = run_goal(
            conversation, "verify", evaluate=check, inspect_iteration_limit=True
        )
        check.assert_called_once()
        ctx = check.call_args.args[0]
        assert ctx.boundary == "iteration_limit" and ctx.empty_turn
        assert result.status == "complete" and result.value == "verified"
        assert result.followups == 0 and llm.call_count == 1

        repeated = run_goal(
            conversation,
            "verify",
            evaluate=check,
            run=lambda: None,
            send_objective=False,
            inspect_iteration_limit=True,
        )
        assert repeated.reason == "no_new_work"
        check.assert_called_once()
