import json
from contextlib import ExitStack
from unittest.mock import Mock

import pytest

from openhands.sdk import LLM, Agent, Message, TextContent
from openhands.sdk.conversation import RemoteConversation
from openhands.sdk.conversation.goal import (
    Complete,
    Continue,
    GoalAsked,
    goal_admission,
    run_goal,
)
from openhands.sdk.conversation.types import GOAL_LOOP_SENDER
from openhands.sdk.event import (
    ActionEvent,
    MessageEvent,
    ObservationEvent,
    SystemPromptEvent,
    UserRejectObservation,
)
from openhands.sdk.hooks import HookConfig, HookDefinition, HookMatcher
from openhands.sdk.llm import MessageToolCall
from openhands.sdk.security.confirmation_policy import AlwaysConfirm
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import Tool
from openhands.sdk.workspace import RemoteWorkspace
from openhands.tools.ask_user import AskUserTool
from tests.command_utils import python_command
from tests.cross.conftest import live_server_env
from tests.sdk.conversation.confirmation_batch import think_call
from tests.tools.ask_user.test_ask_user import QUESTION


@pytest.fixture
def remote(tmp_path, monkeypatch, mock_llm):
    with live_server_env(tmp_path, monkeypatch) as env, ExitStack() as stack:
        workspace = RemoteWorkspace(
            host=env["host"], working_dir=str(env["workspace_path"])
        )
        stack.callback(workspace.client.close)

        def start(
            *turns: str | Message,
            budget: float | None = None,
            hooks: HookConfig | None = None,
        ):
            scripted = TestLLM.from_messages(
                [
                    Message(role="assistant", content=[TextContent(text=t)])
                    if isinstance(t, str)
                    else t
                    for t in turns
                ]
            )

            def complete(self, messages, tools=None, **kwargs):
                metrics = self.session_for(kwargs.get("call_context")).metrics
                metrics.add_cost(1.0)
                reply = scripted.completion(messages, tools, **kwargs)
                reply.metrics = metrics.get_snapshot()
                return reply

            async def acomplete(self, messages, tools=None, **kwargs):
                return complete(self, messages, tools, **kwargs)

            monkeypatch.setattr(LLM, "completion", complete)
            monkeypatch.setattr(LLM, "acompletion", acomplete)
            conversation = RemoteConversation(
                agent=Agent(
                    llm=mock_llm,
                    tools=[Tool(name=AskUserTool.name)],
                    include_default_tools=["ThinkTool"],
                ),
                workspace=workspace,
                max_budget_per_run=budget,
                hook_config=hooks,
                visualizer=None,
            )
            stack.callback(conversation.close)
            conversation.set_title("Remote Goal")
            return conversation, scripted

        yield start


def _messages(events, source="user"):
    return [
        (e.llm_message.content, e.sender)
        for e in events
        if isinstance(e, MessageEvent) and e.source == source
    ]


def _root(conversation):
    return next(
        e.id for e in conversation.state.events if isinstance(e, SystemPromptEvent)
    )


@pytest.mark.parametrize("decision", [Complete("stale"), Continue("retry")])
def test_navigation_during_remote_check_discards_decision(remote, decision):
    conversation, model = remote("draft", "extra")

    def check(ctx):
        conversation.navigate_to(None)
        return decision

    result = run_goal(
        conversation,
        "write",
        evaluate=check,
        max_followups=1,
        run=lambda: conversation.run(timeout=10, poll_interval=0.1),
    )
    assert (result.status, result.reason) == ("interrupted", "superseded")
    assert result.value is None and result.followups == 0
    assert result.iterations == model.call_count == 1
    conversation.state.events.reconcile()
    assert _messages(conversation.state.events) == [
        ([TextContent(text="write")], GOAL_LOOP_SENDER)
    ]


def test_remote_goal_checks_active_branch_and_claims_id_once(remote):
    conversation, model = remote("discarded", "draft", "fixed", "extra")
    conversation.send_message("old", sender=GOAL_LOOP_SENDER)
    conversation.run(timeout=10)
    assert _messages(conversation.state.events) == [([TextContent(text="old")], None)]
    conversation.navigate_to(_root(conversation))

    check = Mock(side_effect=[Continue("fix"), Complete()])
    result = run_goal(conversation, "write", evaluate=check, goal_id="submission")
    assert result.status == "complete" and result.followups == 1
    retry = run_goal(conversation, "write", evaluate=check, goal_id="submission")
    assert retry.reason == "reconciliation_required"
    assert model.call_count == 3 and check.call_count == 2

    final = check.call_args.args[0]
    assert _messages(final.events, "agent") == [
        ([TextContent(text=text)], None) for text in ("draft", "fixed")
    ]
    assert _messages(final.events) == [
        ([TextContent(text=text)], GOAL_LOOP_SENDER) for text in ("write", "fix")
    ]


def test_remote_goal_cannot_approve_reactivated_batch(remote):
    batch = [think_call(key).tool_call for key in ("a", "b")]
    conversation, model = remote(Message(role="assistant", tool_calls=batch), "extra")
    conversation.set_confirmation_policy(AlwaysConfirm())
    conversation.send_message("propose")
    conversation.run(timeout=10)
    events = conversation.state.events
    actions = [e for e in events if isinstance(e, ActionEvent)]
    assert len(actions) == 2
    conversation.reject_pending_actions()
    events.reconcile()
    assert sum(isinstance(e, UserRejectObservation) for e in events) == 2
    conversation.navigate_to(actions[-1].id)

    assert goal_admission(conversation) == "pending_approval"
    check = Mock(return_value=Complete())
    result = run_goal(conversation, "write", evaluate=check)
    assert result.reason == "pending_approval"
    check.assert_not_called()
    events.reconcile()
    assert not any(isinstance(e, ObservationEvent) for e in events)
    assert model.call_count == len(_messages(events)) == 1


def test_remote_goal_cannot_answer_question_on_reactivated_branch(remote):
    ask = MessageToolCall(
        id="ask", name="ask_user", origin="completion", arguments=json.dumps(QUESTION)
    )
    conversation, model = remote(
        Message(role="assistant", tool_calls=[ask]), "other", "extra"
    )
    conversation.send_message("ask")
    conversation.run(timeout=10)
    leaf = conversation.state.refresh_from_server()["leaf_event_id"]
    conversation.navigate_to(_root(conversation))
    conversation.send_message("different branch")
    conversation.run(timeout=10)
    conversation.navigate_to(leaf)

    pending = goal_admission(conversation)
    assert isinstance(pending, GoalAsked)
    check = Mock(return_value=Complete())
    result = run_goal(conversation, "write", evaluate=check)
    assert result.reason == "pending_ask" and result.ask == pending
    check.assert_not_called()
    conversation.state.events.reconcile()
    assert model.call_count == len(_messages(conversation.state.events)) == 2


def test_remote_goal_respects_server_cost_limit(remote):
    conversation, model = remote("draft", "extra", budget=1.0)
    check = Mock(side_effect=[Continue("retry"), Complete()])
    result = run_goal(conversation, "write", evaluate=check, max_followups=1)
    assert conversation.state.stats.get_combined_metrics().accumulated_cost == 1.0
    assert (result.status, result.reason) == ("capped", "budget_exhausted")
    assert result.followups == 0
    assert check.call_count == model.call_count == 1
    conversation.state.events.reconcile()
    assert len(_messages(conversation.state.events)) == 1


def test_remote_navigation_before_run_cannot_start_another_branch(remote):
    conversation, model = remote("extra")
    check = Mock(return_value=Complete())

    def run():
        conversation.navigate_to(None)
        conversation.run(timeout=10, poll_interval=0.1)

    result = run_goal(conversation, "write", evaluate=check, run=run)
    assert (result.status, result.reason) == ("interrupted", "superseded")
    assert result.iterations == model.call_count == 0
    check.assert_not_called()


def test_remote_goal_honors_blocked_correction(remote):
    command = python_command(
        "import sys; sys.exit(2 if 'retry' in sys.stdin.read() else 0)"
    )
    hooks = HookConfig(
        user_prompt_submit=[HookMatcher(hooks=[HookDefinition(command=command)])]
    )
    conversation, model = remote("draft", "extra", hooks=hooks)
    check = Mock(return_value=Continue("retry"))
    result = run_goal(conversation, "write", evaluate=check)
    assert (result.status, result.reason) == ("interrupted", "blocked")
    assert result.records[0].delivery == "blocked" and result.followups == 0
    assert check.call_count == model.call_count == 1


def test_remote_delivery_rechecks_revision_after_client_validation(remote):
    conversation, model = remote("draft", "extra")

    def navigate_before_post(request):
        if request.url.path.endswith("/goal/boundary"):
            if json.loads(request.content).get("feedback") == "retry":
                conversation.navigate_to(None)

    conversation.workspace.client.event_hooks["request"].append(navigate_before_post)
    check = Mock(return_value=Continue("retry"))
    result = run_goal(conversation, "write", evaluate=check, max_followups=1)
    assert result.records[0].delivery == "superseded"
    assert (result.status, result.reason) == ("interrupted", "superseded")
    assert check.call_count == model.call_count == 1
    conversation.state.events.reconcile()
    assert len(_messages(conversation.state.events)) == 1
