from contextlib import closing
from unittest.mock import MagicMock
from uuid import uuid4

import httpx
import pytest

from openhands.sdk.agent import Agent
from openhands.sdk.conversation import Conversation, LocalConversation
from openhands.sdk.conversation.base import BaseConversation
from openhands.sdk.conversation.goal import GoalOutcome, run_goal
from openhands.sdk.conversation.impl.remote_conversation import RemoteState
from openhands.sdk.conversation.state import (
    ConversationExecutionStatus,
    ConversationState,
)
from openhands.sdk.event import ActionEvent, MessageEvent
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.security.confirmation_policy import (
    AlwaysConfirm,
    ConfirmRisky,
    NeverConfirm,
)
from openhands.sdk.testing import TestLLM
from tests.sdk.conversation.confirmation_batch import think_batch_message, think_call


_DONE = '{"score": 1.0, "complete": true, "missing": ""}'
_CONTINUE = '{"score": 0.2, "complete": false, "missing": "tests"}'


def _reply(text: str) -> Message:
    return Message(role="assistant", content=[TextContent(text=text)])


@pytest.mark.parametrize("policy", [AlwaysConfirm(), ConfirmRisky()])
def test_goal_requires_confirmation_off(tmp_path, policy):
    agent_llm = TestLLM.from_messages([_reply("done")])
    judge = TestLLM.from_messages([_reply(_DONE)])
    with closing(
        Conversation(
            agent=Agent(llm=agent_llm, tools=[]),
            workspace=str(tmp_path),
            visualizer=None,
        )
    ) as conversation:
        conversation.set_confirmation_policy(policy)
        before = list(conversation.state.events)
        with pytest.raises(ValueError, match="Turn off confirmation"):
            run_goal(conversation, "Build it", judge)
        assert list(conversation.state.events) == before
        assert conversation.state.confirmation_policy == policy
    assert agent_llm.call_count == judge.call_count == 0


def test_goal_refuses_pending_batch_after_confirmation_is_disabled(tmp_path):
    llm = TestLLM.from_messages([think_batch_message(), _reply("done")])
    judge = TestLLM.from_messages([_reply(_DONE)])
    with closing(
        Conversation(
            agent=Agent(llm=llm, tools=[], include_default_tools=["ThinkTool"]),
            workspace=str(tmp_path),
            visualizer=None,
        )
    ) as conversation:
        conversation.set_confirmation_policy(AlwaysConfirm())
        conversation.send_message("Ordinary prompt")
        conversation.run()
        assert (
            conversation.state.execution_status
            == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        )
        assert (
            len([e for e in conversation.state.events if isinstance(e, ActionEvent)])
            == 2
        )
        conversation.set_confirmation_policy(NeverConfirm())
        before = list(conversation.state.events)
        with pytest.raises(ValueError, match="Resolve pending tool approvals"):
            run_goal(conversation, "Build it", judge)
        assert list(conversation.state.events) == before
        assert judge.call_count == 0
        assert llm.call_count == 1
        conversation.respond_to_confirmation(False)
        outcome = run_goal(conversation, "Build it", judge)
        assert isinstance(outcome, GoalOutcome)
        assert outcome.status == "complete"


def test_goal_refuses_older_unmatched_action_on_active_branch(tmp_path):
    llm = TestLLM.from_messages([_reply("done")])
    judge = TestLLM.from_messages([_reply(_DONE)])
    with closing(
        Conversation(
            agent=Agent(llm=llm, tools=[], include_default_tools=["ThinkTool"]),
            workspace=str(tmp_path),
            visualizer=None,
        )
    ) as conversation:
        assert isinstance(conversation, LocalConversation)
        conversation.send_message("Earlier prompt")
        root = conversation.state.leaf_event_id
        action = think_call("older")
        conversation._on_event(action)
        conversation._on_event(
            MessageEvent(source="agent", llm_message=_reply("Later"))
        )
        assert conversation.state.waiting_actions() == []
        assert [
            e.id
            for e in ConversationState.get_unmatched_actions(
                conversation.state.active_branch()
            )
        ] == [action.id]
        before = list(conversation.state.events)
        with pytest.raises(ValueError, match="Resolve pending tool calls"):
            run_goal(conversation, "Build it", judge)
        assert list(conversation.state.events) == before
        assert judge.call_count == llm.call_count == 0

        conversation.navigate_to(root)
        outcome = run_goal(conversation, "Build it", judge)
        assert isinstance(outcome, GoalOutcome)
        assert outcome.status == "complete"


@pytest.mark.parametrize("with_tools", [True, False])
def test_goal_stops_before_judging_when_confirmation_enabled_during_run(
    tmp_path, with_tools
):
    reply = think_batch_message() if with_tools else _reply("done")
    llm = TestLLM.from_messages([reply, _reply("should not run")])
    judge = TestLLM.from_messages([_reply(_DONE)])

    def enable_confirmation(event):
        if isinstance(event, (ActionEvent, MessageEvent)) and event.source == "agent":
            conversation.set_confirmation_policy(AlwaysConfirm())

    with closing(
        Conversation(
            agent=Agent(llm=llm, tools=[], include_default_tools=["ThinkTool"]),
            workspace=str(tmp_path),
            visualizer=None,
            callbacks=[enable_confirmation],
        )
    ) as conversation:
        with pytest.raises(ValueError, match="Turn off confirmation"):
            run_goal(conversation, "Build it", judge)
        expected = (
            ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
            if with_tools
            else ConversationExecutionStatus.FINISHED
        )
        assert conversation.state.execution_status == expected
        actions = [e for e in conversation.state.events if isinstance(e, ActionEvent)]
        assert len(actions) == (2 if with_tools else 0)
    assert judge.call_count == 0
    assert llm.call_count == 1


@pytest.mark.parametrize(
    ("verdict", "limit", "expected"),
    [(_DONE, 2, "complete"), (_CONTINUE, 1, "capped"), (_CONTINUE, 2, "refused")],
)
def test_confirmation_during_judge_blocks_only_followups(
    tmp_path, monkeypatch, verdict, limit, expected
):
    agent_llm = TestLLM.from_messages([_reply("done")])
    judge = TestLLM.from_messages([_reply(verdict)])
    original = TestLLM.completion

    def enable_confirmation(self, *args, **kwargs):
        result = original(self, *args, **kwargs)
        if self is judge:
            conversation.set_confirmation_policy(AlwaysConfirm())
        return result

    monkeypatch.setattr(TestLLM, "completion", enable_confirmation)
    with closing(
        Conversation(
            agent=Agent(llm=agent_llm, tools=[]),
            workspace=str(tmp_path),
            visualizer=None,
        )
    ) as conversation:
        if expected == "refused":
            with pytest.raises(ValueError, match="Turn off confirmation"):
                run_goal(conversation, "Build it", judge, max_iterations=limit)
        else:
            outcome = run_goal(conversation, "Build it", judge, max_iterations=limit)
            assert isinstance(outcome, GoalOutcome) and outcome.status == expected
        assert (
            len(
                [
                    e
                    for e in conversation.state.events
                    if isinstance(e, MessageEvent) and e.source == "user"
                ]
            )
            == 1
        )
    assert judge.call_count == agent_llm.call_count == 1


@pytest.mark.parametrize(
    ("policy", "status", "error"),
    [
        (AlwaysConfirm(), "idle", "Turn off confirmation"),
        (NeverConfirm(), "waiting_for_confirmation", "Resolve pending tool approvals"),
    ],
)
def test_remote_goal_checks_authoritative_confirmation_state(policy, status, error):
    def handler(request):
        assert request.method == "GET"
        if request.url.path.endswith("/events/search"):
            return httpx.Response(200, json={"items": []})
        return httpx.Response(
            200,
            json={
                "execution_status": status,
                "confirmation_policy": policy.model_dump(),
            },
        )

    with httpx.Client(
        base_url="http://localhost", transport=httpx.MockTransport(handler)
    ) as client:
        conversation = MagicMock(spec=BaseConversation)
        conversation.state = RemoteState(
            client,
            str(uuid4()),
            initial_state={
                "execution_status": "idle",
                "confirmation_policy": NeverConfirm().model_dump(),
            },
        )
        judge = TestLLM.from_messages([_reply(_DONE)])
        with pytest.raises(ValueError, match=error):
            run_goal(conversation, "Build it", judge)
        conversation.send_message.assert_not_called()
        conversation.run.assert_not_called()
        assert judge.call_count == 0
