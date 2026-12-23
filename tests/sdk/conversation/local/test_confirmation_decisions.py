import asyncio
from unittest.mock import patch

import pytest
from litellm.types.utils import Choices, Message as LiteLLMMessage, ModelResponse

from openhands.sdk.conversation import LocalConversation
from openhands.sdk.conversation.state import (
    ConversationExecutionStatus,
    ConversationState,
)
from openhands.sdk.event import (
    ConfirmationDecision,
    ConfirmationDecisionEvent,
    Event,
    ObservationBaseEvent,
    ObservationEvent,
    UserRejectObservation,
)
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.tool.builtins import ThinkObservation
from tests.sdk.conversation.confirmation_batch import (
    decisions,
    make_agent,
    park_batch,
    think_call,
)


def _reply() -> ModelResponse:
    return ModelResponse(
        id="resp_reply",
        choices=[Choices(message=LiteLLMMessage(role="assistant", content="Done."))],
        created=0,
        model="test-model",
        object="chat.completion",
    )


def _conversation(tmp_path, **kwargs) -> LocalConversation:
    return LocalConversation(
        agent=kwargs.pop("agent", None) or make_agent(),
        workspace=str(tmp_path / "workspace"),
        visualizer=None,
        **kwargs,
    )


def _rejections(conversation: LocalConversation) -> list[UserRejectObservation]:
    return [
        e for e in conversation.state.events if isinstance(e, UserRejectObservation)
    ]


def _errors(events: list[Event]) -> list[ConversationErrorEvent]:
    return [event for event in events if isinstance(event, ConversationErrorEvent)]


def _run_with_reply(conversation: LocalConversation, use_arun: bool):
    method = "litellm_acompletion" if use_arun else "litellm_completion"
    with patch(f"openhands.sdk.llm.llm.{method}", return_value=_reply()) as completion:
        if use_arun:
            asyncio.run(conversation.arun())
        else:
            conversation.run()
    return completion


@pytest.mark.parametrize("use_arun", [False, True], ids=["run", "arun"])
def test_approval_names_the_waiting_calls_and_stays_out_of_llm_input(
    tmp_path, use_arun
):
    received: list[Event] = []
    conversation = _conversation(tmp_path, callbacks=[received.append])
    calls = park_batch(conversation, think_call("call_a"), think_call("call_b"))

    event = conversation.decide_pending_actions(
        approve=True, action_ids=[call.id for call in calls]
    )

    assert event is not None
    assert (event.decision, event.action_ids) == ("approved", [c.id for c in calls])
    assert decisions(conversation) == [event]
    completion = _run_with_reply(conversation, use_arun)
    results = [e for e in conversation.state.events if isinstance(e, ObservationEvent)]
    assert [r.action_id for r in results] == event.action_ids
    assert _errors(received) == []
    sent = completion.call_args.kwargs["messages"]
    assert [m["role"] for m in sent] == ["system", "user", "assistant", "tool", "tool"]


def test_rejection_names_the_waiting_calls_and_keeps_the_reason(tmp_path):
    conversation = _conversation(tmp_path)
    calls = park_batch(conversation, think_call("call_a"), think_call("call_b"))

    event = conversation.decide_pending_actions(approve=False, reason="Not safe")

    assert event is not None
    assert (event.decision, event.action_ids) == ("rejected", [c.id for c in calls])
    assert [
        (r.action_id, r.rejection_reason, r.rejection_source)
        for r in _rejections(conversation)
    ] == [(c.id, "Not safe", "user") for c in calls]
    assert conversation.state.execution_status == ConversationExecutionStatus.IDLE


def test_repeated_and_late_decisions_record_nothing(tmp_path):
    conversation = _conversation(tmp_path)
    park_batch(conversation, think_call("call_a"))
    [call] = ConversationState.get_unmatched_actions(conversation.state.active_branch())
    approval = conversation.decide_pending_actions(approve=True, action_ids=[call.id])

    assert (
        conversation.decide_pending_actions(approve=True, action_ids=[call.id]) is None
    )
    with patch("openhands.sdk.llm.llm.litellm_completion", return_value=_reply()):
        conversation.run()
    assert (
        conversation.decide_pending_actions(approve=True, action_ids=[call.id]) is None
    )
    assert conversation.decide_pending_actions(approve=False) is None

    assert decisions(conversation) == [approval]
    assert _rejections(conversation) == []


@pytest.mark.parametrize("use_arun", [False, True], ids=["run", "arun"])
@pytest.mark.parametrize(
    "reason, expected_code",
    [
        ("missing", "ConfirmationApprovalMissing"),
        ("partial", "ConfirmationApprovalPartial"),
        ("stale", "ConfirmationApprovalStale"),
    ],
)
def test_run_reports_unmatched_approval_and_leaves_actions_waiting(
    tmp_path, use_arun, reason, expected_code
):
    received: list[Event] = []
    conversation = _conversation(tmp_path, callbacks=[received.append])
    first, second = park_batch(conversation, think_call("call_a"), think_call("call_b"))
    pending_ids = [first.id, second.id]
    if reason == "stale":
        conversation._on_event_with_state_lock(
            ConfirmationDecisionEvent(
                decision=ConfirmationDecision.APPROVED, action_ids=["old-action"]
            )
        )
    elif reason == "partial":
        approval = conversation.decide_pending_actions(True, action_ids=pending_ids)
        assert approval is not None
        conversation._on_event_with_state_lock(
            ObservationEvent(
                tool_name=first.tool_name,
                tool_call_id=first.tool_call_id,
                action_id=first.id,
                observation=ThinkObservation.from_text(text="Done."),
            )
        )
        pending_ids = [second.id]

    previous_decisions = decisions(conversation)
    received.clear()
    completion = _run_with_reply(conversation, use_arun)

    assert conversation.state.execution_status == (
        ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
    )
    assert [
        action.id
        for action in ConversationState.get_unmatched_actions(
            conversation.state.active_branch()
        )
    ] == pending_ids
    completion.assert_not_called()
    assert decisions(conversation) == previous_decisions
    assert not any(isinstance(event, ObservationBaseEvent) for event in received)
    [refusal] = _errors(received)
    assert refusal.code == expected_code
    assert first.id in refusal.detail and second.id in refusal.detail
    if reason == "stale":
        assert "old-action" in refusal.detail


def test_stale_approval_ids_cannot_decide_the_current_batch(tmp_path):
    received: list[Event] = []
    conversation = _conversation(tmp_path, callbacks=[received.append])
    [shown] = park_batch(conversation, think_call("shown"))
    conversation.reject_pending_actions("Superseded")
    [current] = park_batch(conversation, think_call("current"))
    received.clear()

    with pytest.raises(ValueError, match="Pending actions changed"):
        conversation.respond_to_confirmation(True, action_ids=[shown.id])

    assert [
        action.id
        for action in ConversationState.get_unmatched_actions(
            conversation.state.active_branch()
        )
    ] == [current.id]
    assert conversation.state.execution_status == (
        ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
    )
    assert decisions(conversation) == []
    [refusal] = _errors(received)
    assert refusal.code == "ConfirmationApprovalStale"
    assert shown.id in refusal.detail and current.id in refusal.detail


def test_delayed_approval_of_superseded_batch_cannot_run_new_batch(tmp_path):
    conversation = _conversation(tmp_path)
    [shown] = park_batch(conversation, think_call("shown"))

    conversation.send_message("Use the new request instead.")
    [current] = park_batch(conversation, think_call("current"))

    with pytest.raises(ValueError, match="Pending actions changed"):
        conversation.respond_to_confirmation(True, action_ids=[shown.id])

    assert [
        action.id
        for action in ConversationState.get_unmatched_actions(
            conversation.state.active_branch()
        )
    ] == [current.id]
    assert not any(
        isinstance(event, ObservationEvent) and event.action_id == current.id
        for event in conversation.state.events
    )
    assert [event.action_id for event in _rejections(conversation)] == [shown.id]


def test_confirmation_approval_requires_action_ids(tmp_path):
    received: list[Event] = []
    conversation = _conversation(tmp_path, callbacks=[received.append])
    [call] = park_batch(conversation, think_call("call_a"))

    with pytest.raises(ValueError, match="action ids shown"):
        conversation.respond_to_confirmation(True)

    [refusal] = _errors(received)
    assert refusal.code == "ConfirmationApprovalMissing"
    assert call.id in refusal.detail
    assert decisions(conversation) == []
    assert conversation.decide_pending_actions(approve=True) is None


def test_partial_approval_reports_both_calls_and_runs_neither(tmp_path):
    received: list[Event] = []
    conversation = _conversation(tmp_path, callbacks=[received.append])
    first, second = park_batch(conversation, think_call("call_a"), think_call("call_b"))

    with pytest.raises(ValueError, match="Pending actions changed"):
        conversation.respond_to_confirmation(True, action_ids=[first.id])

    pending = ConversationState.get_unmatched_actions(
        conversation.state.active_branch()
    )
    assert [action.id for action in pending] == [first.id, second.id]
    assert decisions(conversation) == []
    [refusal] = _errors(received)
    assert refusal.code == "ConfirmationApprovalPartial"
    assert first.id in refusal.detail and second.id in refusal.detail


def test_new_message_rejects_the_unapproved_action_batch(tmp_path):
    conversation = _conversation(tmp_path)
    [call] = park_batch(conversation, think_call("call_a"))

    conversation.send_message("Use the updated instruction instead.")

    assert [event.action_id for event in _rejections(conversation)] == [call.id]
    assert (
        ConversationState.get_unmatched_actions(conversation.state.active_branch())
        == []
    )
    assert conversation.state.execution_status == ConversationExecutionStatus.IDLE


def test_plain_run_does_not_approve_and_automatic_rejection_is_not_a_decision(tmp_path):
    conversation = _conversation(tmp_path)
    [first] = park_batch(conversation, think_call("call_a", "resp_a"))
    with patch("openhands.sdk.llm.llm.litellm_completion", return_value=_reply()):
        conversation.run()
        assert not any(
            isinstance(event, ObservationEvent) and event.action_id == first.id
            for event in conversation.state.events
        )
        conversation.respond_to_confirmation(True, action_ids=[first.id])
    [second] = park_batch(conversation, think_call("call_b", "resp_b"))
    conversation.reject_pending_actions("Superseded by a new user message")

    results = [e for e in conversation.state.events if isinstance(e, ObservationEvent)]
    assert [r.action_id for r in results] == [first.id]
    assert [r.action_id for r in _rejections(conversation)] == [second.id]
    assert [
        (decision.decision, decision.action_ids) for decision in decisions(conversation)
    ] == [("approved", [first.id])]


def test_decisions_stay_in_history_after_reopen(tmp_path):
    agent = make_agent()
    persistence_dir = tmp_path / "conversations"
    conversation = _conversation(tmp_path, agent=agent, persistence_dir=persistence_dir)
    [call] = park_batch(conversation, think_call("call_a"))
    event = conversation.decide_pending_actions(approve=False, reason="No")
    assert event is not None
    conversation.close()

    reopened = _conversation(
        tmp_path,
        agent=agent,
        persistence_dir=persistence_dir,
        conversation_id=conversation.id,
    )

    [stored] = decisions(reopened)
    assert (stored.id, stored.timestamp, stored.decision, stored.action_ids) == (
        event.id,
        event.timestamp,
        "rejected",
        [call.id],
    )


def _assert_rejected_once(conversation: LocalConversation, call_ids, reason):
    assert conversation.state.execution_status == ConversationExecutionStatus.IDLE
    assert [(d.decision, d.action_ids) for d in decisions(conversation)] == [
        ("rejected", call_ids)
    ]
    assert [(r.action_id, r.rejection_reason) for r in _rejections(conversation)] == [
        (call_id, reason) for call_id in call_ids
    ]
    assert ConversationState.get_unmatched_actions(conversation.state.events) == []


class _ObserverFailed(Exception):
    pass


@pytest.mark.parametrize("observer_raises", [False, True])
def test_callbacks_see_a_rejection_only_once_it_is_settled(tmp_path, observer_raises):
    agent = make_agent()
    persistence_dir = tmp_path / "conversations"
    seen: list[tuple[str, ConversationExecutionStatus, list[str]]] = []
    holder: list[LocalConversation] = []

    def observe(event: Event) -> None:
        if isinstance(event, (ConfirmationDecisionEvent, UserRejectObservation)):
            [view] = holder
            seen.append(
                (
                    type(event).__name__,
                    view.state.execution_status,
                    [r.action_id for r in _rejections(view)],
                )
            )
        if observer_raises and isinstance(event, ConfirmationDecisionEvent):
            raise _ObserverFailed("observer failed")

    conversation = _conversation(
        tmp_path, agent=agent, persistence_dir=persistence_dir, callbacks=[observe]
    )
    holder.append(conversation)
    calls = park_batch(conversation, think_call("call_a"), think_call("call_b"))
    call_ids = [c.id for c in calls]

    if observer_raises:
        # A raising callback stops delivery and reaches the caller, as usual.
        with pytest.raises(_ObserverFailed):
            conversation.decide_pending_actions(approve=False, reason="Not safe")
    else:
        conversation.decide_pending_actions(approve=False, reason="Not safe")

    settled = (ConversationExecutionStatus.IDLE, call_ids)
    expected = [("ConfirmationDecisionEvent", *settled)]
    if not observer_raises:
        expected += [("UserRejectObservation", *settled)] * 2
    assert seen == expected
    _assert_rejected_once(conversation, call_ids, "Not safe")
    conversation.close()
    reopened = _conversation(
        tmp_path,
        agent=agent,
        persistence_dir=persistence_dir,
        conversation_id=conversation.id,
    )
    _assert_rejected_once(reopened, call_ids, "Not safe")
