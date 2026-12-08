from unittest.mock import patch

from litellm.types.utils import Choices, Message as LiteLLMMessage, ModelResponse

from openhands.sdk.conversation import LocalConversation
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import ObservationEvent, UserRejectObservation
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


def test_approval_names_the_waiting_calls_and_stays_out_of_llm_input(tmp_path):
    conversation = _conversation(tmp_path)
    calls = park_batch(conversation, think_call("call_a"), think_call("call_b"))

    event = conversation.decide_pending_actions(approve=True)

    assert event is not None
    assert (event.decision, event.action_ids) == ("approved", [c.id for c in calls])
    assert decisions(conversation) == [event]
    with patch(
        "openhands.sdk.llm.llm.litellm_completion", return_value=_reply()
    ) as completion:
        conversation.run()
    results = [e for e in conversation.state.events if isinstance(e, ObservationEvent)]
    assert [r.action_id for r in results] == event.action_ids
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
    approval = conversation.decide_pending_actions(approve=True)

    assert conversation.decide_pending_actions(approve=True) is None
    with patch("openhands.sdk.llm.llm.litellm_completion", return_value=_reply()):
        conversation.run()
    assert conversation.decide_pending_actions(approve=True) is None
    assert conversation.decide_pending_actions(approve=False) is None

    assert decisions(conversation) == [approval]
    assert _rejections(conversation) == []


def test_ordinary_run_and_automatic_rejection_are_not_decisions(tmp_path):
    conversation = _conversation(tmp_path)
    [first] = park_batch(conversation, think_call("call_a", "resp_a"))
    with patch("openhands.sdk.llm.llm.litellm_completion", return_value=_reply()):
        conversation.run()
    [second] = park_batch(conversation, think_call("call_b", "resp_b"))
    conversation.reject_pending_actions("Superseded by a new user message")

    results = [e for e in conversation.state.events if isinstance(e, ObservationEvent)]
    assert [r.action_id for r in results] == [first.id]
    assert [r.action_id for r in _rejections(conversation)] == [second.id]
    assert decisions(conversation) == []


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
