"""Explicit confirmation mode (``ExplicitConfirm``) on LocalConversation."""

import json
import threading
import uuid
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from openhands.sdk.agent import ACPAgent, Agent
from openhands.sdk.conversation import LocalConversation
from openhands.sdk.conversation.confirmation import (
    ConfirmationConflict,
    ConfirmationRecord,
)
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.errors import Invalid
from openhands.sdk.event import (
    AgentErrorEvent,
    ConfirmationDecisionEvent,
    MessageEvent,
    PauseEvent,
    UserRejectObservation,
)
from openhands.sdk.event.confirmation import confirmation_decision_event_id
from openhands.sdk.io import LocalFileStore
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.security.confirmation_policy import (
    AlwaysConfirm,
    ConfirmationPolicyBase,
    ExplicitConfirm,
    NeverConfirm,
)
from tests.sdk.conversation.explicit_confirmation_fixture import (
    MARKER_ENV,
    SubclassedAgent,
    make_agent,
    open_conversation,
    text,
    tool_calls,
)


WAITING = ConversationExecutionStatus.WAITING_FOR_CONFIRMATION


@pytest.fixture
def marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "marker"
    monkeypatch.setenv(MARKER_ENV, str(path))
    return path


def _marks(marker: Path) -> list[str]:
    return marker.read_text().splitlines() if marker.exists() else []


def _waiting(tmp_path: Path, *labels: str, **kwargs) -> LocalConversation:
    """A conversation whose agent asked for ``labels`` and is waiting."""
    conversation = open_conversation(
        str(tmp_path / "conversations"),
        str(uuid.uuid4()),
        make_agent(tool_calls(*labels), text()),
        **kwargs,
    )
    conversation.set_confirmation_policy(ExplicitConfirm())
    conversation.send_message("go")
    conversation.run()
    return conversation


def _current(conversation) -> ConfirmationRecord:
    record = conversation.state.current_confirmation
    assert record is not None
    return record


def _request_id(conversation: LocalConversation) -> str:
    current = conversation.state.current_confirmation
    assert current is not None and current.pending
    return current.request_id


def _events(conversation: LocalConversation, kind: type) -> list:
    return [e for e in conversation.state.events if isinstance(e, kind)]


def test_waiting_batch_never_runs_without_a_decision(tmp_path, marker):
    conversation = _waiting(tmp_path, "a", "b")
    request = conversation.state.current_confirmation
    assert conversation.state.execution_status == WAITING
    assert request is not None and request.pending
    assert request.conversation_id == conversation.id
    assert request.tool_call_ids == ["call_a", "call_b"]
    assert len(request.action_ids) == 2

    conversation.run()

    assert conversation.state.execution_status == WAITING
    assert _request_id(conversation) == request.request_id
    assert _marks(marker) == []


async def test_waiting_batch_never_runs_without_a_decision_async(tmp_path, marker):
    conversation = _waiting(tmp_path, "a")
    request_id = _request_id(conversation)

    await conversation.arun()

    assert conversation.state.execution_status == WAITING
    assert _request_id(conversation) == request_id
    assert _marks(marker) == []


def test_approval_runs_exactly_the_bound_actions_once(tmp_path, marker):
    conversation = _waiting(tmp_path, "a", "b")
    request_id = _request_id(conversation)

    record = conversation.decide_confirmation(request_id, approve=True)
    assert record.decision == "approved" and record.decision_id
    assert _marks(marker) == []
    conversation.run()

    assert _marks(marker) == ["a", "b"]
    assert conversation.state.execution_status == ConversationExecutionStatus.FINISHED
    current = conversation.state.current_confirmation
    assert current is not None and current.dispatch_started
    audit = _events(conversation, ConfirmationDecisionEvent)
    assert len(audit) == 1
    assert audit[0].id == confirmation_decision_event_id(record.decision_id)
    assert audit[0].request_id == request_id
    assert audit[0].action_ids == record.action_ids
    assert audit[0].decision == "approved"
    # Payload-free: ids only, never the tool arguments.
    assert "label" not in audit[0].model_dump_json()


async def test_approval_runs_the_bound_actions_async(tmp_path, marker):
    conversation = _waiting(tmp_path, "a", "b")
    conversation.decide_confirmation(_request_id(conversation), approve=True)

    await conversation.arun()

    assert _marks(marker) == ["a", "b"]


def test_repeated_decision_is_idempotent_and_opposite_conflicts(tmp_path, marker):
    conversation = _waiting(tmp_path, "a")
    request_id = _request_id(conversation)

    first = conversation.decide_confirmation(request_id, approve=True)
    again = conversation.decide_confirmation(request_id, approve=True)
    assert again == first

    with pytest.raises(ConfirmationConflict) as exc:
        conversation.decide_confirmation(request_id, approve=False)
    assert exc.value.reason == "conflict"
    assert len(_events(conversation, ConfirmationDecisionEvent)) == 1
    assert _events(conversation, UserRejectObservation) == []


def test_unknown_request_id_is_stale(tmp_path, marker):
    conversation = _waiting(tmp_path, "a")

    with pytest.raises(ConfirmationConflict) as exc:
        conversation.decide_confirmation(uuid.uuid4().hex, approve=True)

    assert exc.value.reason == "stale"
    assert _current(conversation).decision is None


def test_tool_call_id_is_not_a_request_id(tmp_path, marker):
    conversation = _waiting(tmp_path, "a")

    with pytest.raises(ConfirmationConflict):
        conversation.decide_confirmation("call_a", approve=True)


def test_concurrent_opposing_decisions_commit_exactly_one(tmp_path, marker):
    conversation = _waiting(tmp_path, "a")
    request_id = _request_id(conversation)
    barrier = threading.Barrier(8)
    outcomes: list[str] = []

    def decide(approve: bool) -> None:
        barrier.wait()
        try:
            record = conversation.decide_confirmation(request_id, approve=approve)
            outcomes.append(f"ok:{record.decision}")
        except ConfirmationConflict as e:
            outcomes.append(f"conflict:{e.reason}")

    threads = [threading.Thread(target=decide, args=(i % 2 == 0,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    committed = _current(conversation).decision
    assert outcomes.count(f"ok:{committed}") == 4
    assert outcomes.count("conflict:conflict") == 4
    assert len(_events(conversation, ConfirmationDecisionEvent)) == 1


def test_rejection_answers_with_user_rejections(tmp_path, marker):
    conversation = _waiting(tmp_path, "a", "b")

    record = conversation.decide_confirmation(
        _request_id(conversation), approve=False, reason="not now"
    )

    assert record.decision == "rejected"
    rejections = _events(conversation, UserRejectObservation)
    assert [r.rejection_source for r in rejections] == ["user", "user"]
    assert {r.rejection_reason for r in rejections} == {"not now"}
    assert conversation.state.execution_status == ConversationExecutionStatus.IDLE
    conversation.run()
    assert _marks(marker) == []


def test_new_batch_gets_a_fresh_request(tmp_path, marker):
    conversation = open_conversation(
        str(tmp_path / "c"),
        str(uuid.uuid4()),
        make_agent(tool_calls("a"), tool_calls("b"), text()),
    )
    conversation.set_confirmation_policy(ExplicitConfirm())
    conversation.send_message("go")
    conversation.run()
    first = _request_id(conversation)
    conversation.decide_confirmation(first, approve=True)
    conversation.run()

    second = _request_id(conversation)
    assert second != first
    with pytest.raises(ConfirmationConflict) as exc:
        conversation.decide_confirmation(first, approve=False)
    assert exc.value.reason == "conflict"
    assert _marks(marker) == ["a"]


def test_wrapped_policy_lets_unpaused_batches_run(tmp_path, marker):
    conversation = open_conversation(
        str(tmp_path / "c"), str(uuid.uuid4()), make_agent(tool_calls("a"), text())
    )
    conversation.set_confirmation_policy(ExplicitConfirm(policy=NeverConfirm()))
    conversation.send_message("go")
    conversation.run()

    assert _marks(marker) == ["a"]
    record = conversation.state.current_confirmation
    assert record is not None
    assert not record.requires_confirmation and record.dispatch_started
    with pytest.raises(ConfirmationConflict) as exc:
        conversation.decide_confirmation(record.request_id, approve=True)
    assert exc.value.reason == "not_pending"


def test_legacy_entry_points_cannot_bypass_explicit_mode(tmp_path, marker):
    conversation = _waiting(tmp_path, "a")
    request_id = _request_id(conversation)

    with pytest.raises(ConfirmationConflict):
        conversation.reject_pending_actions()
    with pytest.raises(ConfirmationConflict):
        conversation.set_confirmation_policy(NeverConfirm())
    with pytest.raises(ConfirmationConflict):
        conversation.set_confirmation_policy(ExplicitConfirm(policy=NeverConfirm()))
    with pytest.raises(ConfirmationConflict):
        conversation.rerun_actions()
    conversation.set_confirmation_policy(ExplicitConfirm())

    assert _current(conversation).request_id == request_id
    assert _current(conversation).decision is None
    assert _marks(marker) == []


def test_message_while_waiting_does_not_decide(tmp_path, marker):
    conversation = _waiting(tmp_path, "a")
    request_id = _request_id(conversation)

    conversation.send_message("go ahead")
    conversation.run()

    assert conversation.state.execution_status == WAITING
    assert _request_id(conversation) == request_id
    assert _marks(marker) == []
    conversation.decide_confirmation(request_id, approve=False)
    conversation.run()
    assert conversation.state.execution_status == ConversationExecutionStatus.FINISHED
    assert _marks(marker) == []


def test_rewind_invalidates_the_request(tmp_path, marker):
    conversation = _waiting(tmp_path, "a")
    request_id = _request_id(conversation)
    first_message = next(
        e.id for e in conversation.state.events if type(e).__name__ == "MessageEvent"
    )

    conversation.navigate_to(first_message)

    with pytest.raises(ConfirmationConflict) as exc:
        conversation.decide_confirmation(request_id, approve=True)
    assert exc.value.reason == "stale"
    assert _marks(marker) == []


def test_fork_keeps_protection_but_not_approval(tmp_path, marker):
    conversation = _waiting(tmp_path, "a")
    request_id = _request_id(conversation)
    conversation.decide_confirmation(request_id, approve=True)

    fork = conversation.fork(agent=make_agent(text()))

    assert isinstance(fork.state.confirmation_policy, ExplicitConfirm)
    assert fork.state.confirmation_records == []
    with pytest.raises(ConfirmationConflict):
        fork.decide_confirmation(request_id, approve=True)
    fork.run()
    assert fork.state.execution_status == WAITING
    fork_request = _request_id(fork)
    assert fork_request != request_id
    assert _current(fork).conversation_id == fork.id
    assert _marks(marker) == []

    fork.decide_confirmation(fork_request, approve=True)
    # The fork's agent is rebuilt from its config, so stop before another
    # LLM call: one step only dispatches the approved actions.
    fork.max_iteration_per_run = 1
    fork.run()
    assert _marks(marker) == ["a"]


def test_decision_survives_reopen(tmp_path, marker):
    conversation = _waiting(tmp_path, "a")
    request_id = _request_id(conversation)
    persistence_dir = str(tmp_path / "conversations")
    conversation_id = str(conversation.id)
    conversation.close()

    reopened = open_conversation(persistence_dir, conversation_id, make_agent(text()))
    assert isinstance(reopened.state.confirmation_policy, ExplicitConfirm)
    reopened.run()
    assert reopened.state.execution_status == WAITING
    assert _marks(marker) == []
    reopened.decide_confirmation(request_id, approve=True)
    reopened.run()
    assert _marks(marker) == ["a"]


class _FailingStateStore(LocalFileStore):
    fail = False

    def write(self, path: str, contents: str | bytes) -> None:
        if self.fail and path == "base_state.json":
            raise OSError("disk full")
        super().write(path, contents)


def test_failed_commit_publishes_nothing(tmp_path, marker):
    conversation_id = uuid.uuid4()
    store = _FailingStateStore(str(tmp_path / "conversations" / conversation_id.hex))
    conversation = open_conversation(
        str(tmp_path / "conversations"),
        str(conversation_id),
        make_agent(tool_calls("a"), text()),
        file_store=store,
    )
    conversation.set_confirmation_policy(ExplicitConfirm())
    conversation.send_message("go")
    conversation.run()
    request_id = _request_id(conversation)

    store.fail = True
    with pytest.raises(OSError):
        conversation.decide_confirmation(request_id, approve=True)
    store.fail = False

    assert _current(conversation).decision is None
    assert _events(conversation, ConfirmationDecisionEvent) == []
    conversation.run()
    assert _marks(marker) == []


def test_record_without_dispatch_marker_is_not_dispatched_by_step(tmp_path, marker):
    conversation = _waiting(tmp_path, "a")

    with pytest.raises(ConfirmationConflict):
        conversation.agent.step(conversation, on_event=conversation._on_event)

    assert _marks(marker) == []


@pytest.mark.parametrize("policy", [AlwaysConfirm(), NeverConfirm()])
def test_default_modes_are_unchanged(tmp_path, marker, policy: ConfirmationPolicyBase):
    conversation = open_conversation(
        str(tmp_path / "c"), str(uuid.uuid4()), make_agent(tool_calls("a"), text())
    )
    conversation.set_confirmation_policy(policy)
    conversation.send_message("go")
    conversation.run()
    if isinstance(policy, AlwaysConfirm):
        assert conversation.state.execution_status == WAITING
        assert _marks(marker) == []
        conversation.run()

    assert _marks(marker) == ["a"]
    assert conversation.state.confirmation_records == []
    assert _events(conversation, ConfirmationDecisionEvent) == []
    with pytest.raises(ConfirmationConflict):
        conversation.decide_confirmation(uuid.uuid4().hex, approve=True)


def test_legacy_reject_still_works_when_explicit_mode_is_off(tmp_path, marker):
    conversation = open_conversation(
        str(tmp_path / "c"), str(uuid.uuid4()), make_agent(tool_calls("a"), text())
    )
    conversation.set_confirmation_policy(AlwaysConfirm())
    conversation.send_message("go")
    conversation.run()

    conversation.reject_pending_actions("no")

    rejections = _events(conversation, UserRejectObservation)
    assert [r.rejection_source for r in rejections] == ["user"]
    conversation.set_confirmation_policy(NeverConfirm())
    assert _marks(marker) == []


def test_agent_that_cannot_gate_tool_calls_is_refused(tmp_path):
    conversation = LocalConversation(
        agent=ACPAgent(acp_command=["echo", "test"]),
        workspace=str(tmp_path),
        visualizer=None,
    )

    with pytest.raises(Invalid):
        conversation.set_confirmation_policy(ExplicitConfirm())

    assert not conversation.state.explicit_confirmation


def test_moving_head_away_and_back_retires_an_approval(tmp_path, marker):
    conversation = _waiting(tmp_path, "a")
    request_id = _request_id(conversation)
    approved = conversation.decide_confirmation(request_id, approve=True)
    approved_head = conversation.state.leaf_event_id
    first_message = next(
        e.id for e in conversation.state.events if type(e).__name__ == "MessageEvent"
    )

    conversation.navigate_to(first_message)
    conversation.navigate_to(approved_head)

    retired = _current(conversation)
    assert retired.request_id == request_id and retired.retired
    assert retired.decision == "approved"  # the audit stays as recorded
    assert retired.decision_id == approved.decision_id
    # Retrying the old decision answers with the record but authorizes nothing.
    assert conversation.decide_confirmation(request_id, approve=True) == retired
    conversation.run()
    assert _marks(marker) == []
    assert conversation.state.execution_status == WAITING
    fresh = _request_id(conversation)
    assert fresh != request_id

    persistence_dir = str(tmp_path / "conversations")
    conversation_id = str(conversation.id)
    conversation.close()
    reopened = open_conversation(persistence_dir, conversation_id, make_agent(text()))
    old = next(
        r for r in reopened.state.confirmation_records if r.request_id == request_id
    )
    assert old.retired and old.decision == "approved"
    reopened.run()
    assert _marks(marker) == []
    assert _request_id(reopened) == fresh

    reopened.decide_confirmation(fresh, approve=True)
    reopened.run()
    assert _marks(marker) == ["a"]


def test_agent_subclass_must_opt_in_itself(tmp_path):
    conversation = LocalConversation(
        agent=SubclassedAgent(llm=make_agent().llm, tools=[]),
        workspace=str(tmp_path),
        visualizer=None,
    )
    with pytest.raises(Invalid):
        conversation.set_confirmation_policy(ExplicitConfirm())
    assert not conversation.state.explicit_confirmation


def test_rewinding_to_a_rejected_batch_asks_again(tmp_path, marker):
    conversation = _waiting(tmp_path, "a")
    request_id = _request_id(conversation)
    rejected = conversation.decide_confirmation(request_id, approve=False)
    [action_id] = rejected.action_ids

    conversation.navigate_to(action_id)
    # A same-decision retry of the retired rejection answers nothing here.
    assert conversation.decide_confirmation(request_id, approve=False).retired
    conversation.run()

    assert conversation.state.execution_status == WAITING
    assert _request_id(conversation) != request_id
    assert len(_events(conversation, UserRejectObservation)) == 1
    assert _marks(marker) == []


def test_late_run_for_a_spent_approval_starts_nothing(tmp_path, marker):
    conversation = _waiting(tmp_path, "a")
    request_id = _request_id(conversation)
    conversation.decide_confirmation(request_id, approve=True)
    conversation.run()
    assert _marks(marker) == ["a"]
    conversation.send_message("next")
    status = conversation.state.execution_status
    events_before = len(conversation.state.events)

    conversation._run_approved(request_id)

    assert _marks(marker) == ["a"]
    assert conversation.state.execution_status == status
    assert len(conversation.state.events) == events_before


def test_approval_retired_after_the_run_started_takes_no_step(
    tmp_path, marker, monkeypatch
):
    conversation = _waiting(tmp_path, "a")
    request_id = _request_id(conversation)
    conversation.decide_confirmation(request_id, approve=True)
    first_message = next(
        e.id for e in conversation.state.events if type(e).__name__ == "MessageEvent"
    )
    events_before = len(conversation.state.events)
    start_running = conversation._start_running

    def start_then_move_head(pause_requests_at_call: int) -> bool:
        started = start_running(pause_requests_at_call)
        conversation.navigate_to(first_message)
        return started

    monkeypatch.setattr(conversation, "_start_running", start_then_move_head)

    conversation._run_approved(request_id)

    assert _marks(marker) == []
    assert _current(conversation).retired
    assert conversation.state.execution_status == ConversationExecutionStatus.IDLE
    # Only the HEAD move happened: no model call, no tool result.
    assert len(conversation.state.events) == events_before


def test_reopen_does_not_guess_head_past_a_sibling_branch(tmp_path, marker):
    conversation = _waiting(tmp_path, "a", "b")
    conversation.decide_confirmation(_request_id(conversation), approve=True)
    state_file = tmp_path / "conversations" / conversation.id.hex / "base_state.json"
    with conversation._state:
        conversation._state.transition(
            ConversationExecutionStatus.RUNNING, "run started"
        )
        batch = conversation.state.waiting_actions()
        conversation.begin_tool_dispatch(batch, pending=True)
        durable = state_file.read_bytes()
        head = _current(conversation).dispatch_head_event_id
        agent = conversation.agent
        assert isinstance(agent, Agent)
        for event in agent._execute_action_event(conversation, batch[0]):
            conversation._on_event(event)
        conversation._state.append_event(
            MessageEvent(
                source="user",
                llm_message=Message(role="user", content=[TextContent(text="x")]),
                parent_id=head,
            )
        )
    conversation_id = str(conversation.id)
    conversation.close()
    state_file.write_bytes(durable)  # the process died before HEAD was saved

    reopened = open_conversation(
        str(tmp_path / "conversations"), conversation_id, make_agent(text())
    )

    # The sibling leaves two candidate chains, so HEAD stays where it was
    # saved: both calls are answered there, and neither runs again.
    unknown = [
        e
        for e in reopened.state.events
        if isinstance(e, AgentErrorEvent) and "outcome unknown" in e.error
    ]
    assert [e.tool_call_id for e in unknown] == ["call_a", "call_b"]
    assert unknown[0].parent_id == head
    assert reopened.state.waiting_actions() == []
    assert _marks(marker) == ["a"]


def test_audit_event_keeps_event_time_and_the_exact_decision_time(tmp_path, marker):
    conversation = _waiting(tmp_path, "a")
    record = conversation.decide_confirmation(_request_id(conversation), True)

    [audit] = _events(conversation, ConfirmationDecisionEvent)
    assert record.decided_at is not None
    assert audit.decided_at == record.decided_at
    assert datetime.fromisoformat(audit.decided_at).utcoffset() == timedelta(0)
    # The event's own timestamp is the server-local form every event uses.
    assert datetime.fromisoformat(audit.timestamp).tzinfo is None

    payload = audit.model_dump(mode="json")
    del payload["decided_at"]
    assert ConfirmationDecisionEvent.model_validate(payload).decided_at is None


def test_rewinding_past_a_later_batch_asks_again_for_an_older_rejection(
    tmp_path, marker
):
    conversation = open_conversation(
        str(tmp_path / "conversations"),
        str(uuid.uuid4()),
        make_agent(tool_calls("a"), tool_calls("b"), text()),
    )
    conversation.set_confirmation_policy(ExplicitConfirm())
    conversation.send_message("go")
    conversation.run()
    rejected = conversation.decide_confirmation(_request_id(conversation), False)
    conversation.run()  # the agent proposes "b" after the rejection
    later = _request_id(conversation)
    assert later != rejected.request_id

    [action_a] = rejected.action_ids
    conversation.navigate_to(action_a)
    conversation.run()

    # Nobody rejected "a" on this branch: it is asked again, not answered.
    assert len(_events(conversation, UserRejectObservation)) == 1
    fresh = _current(conversation)
    assert fresh.pending and fresh.action_ids == [action_a]
    old = next(
        r
        for r in conversation.state.confirmation_records
        if r.request_id == rejected.request_id
    )
    assert old.decision == "rejected" and old.decision_id == rejected.decision_id
    assert _marks(marker) == []

    conversation.decide_confirmation(fresh.request_id, approve=True)
    conversation.run()
    assert _marks(marker) == ["a"]


def test_rewinding_to_a_dispatched_batch_does_not_run_it_again(tmp_path, marker):
    conversation = open_conversation(
        str(tmp_path / "conversations"),
        str(uuid.uuid4()),
        make_agent(tool_calls("a"), tool_calls("b"), text()),
    )
    conversation.set_confirmation_policy(ExplicitConfirm())
    conversation.send_message("go")
    conversation.run()
    approved = conversation.decide_confirmation(_request_id(conversation), True)
    conversation.run()  # runs "a", then the agent proposes "b"
    assert _marks(marker) == ["a"]

    [action_a] = approved.action_ids
    conversation.navigate_to(action_a)
    conversation.run()

    assert _marks(marker) == ["a"]
    unknown = [
        e.tool_call_id
        for e in _events(conversation, AgentErrorEvent)
        if "outcome unknown" in e.error
    ]
    assert unknown == ["call_a"]
    assert conversation.state.execution_status == ConversationExecutionStatus.FINISHED


def _unknown_outcomes(conversation: LocalConversation) -> list[str]:
    return [
        e.tool_call_id
        for e in _events(conversation, AgentErrorEvent)
        if "outcome unknown" in e.error
    ]


def _requests_for(conversation: LocalConversation, action_id: str) -> list[str]:
    return [
        r.request_id
        for r in conversation.state.confirmation_records
        if action_id in r.action_ids
    ]


def _assert_settled_without_asking_again(
    conversation: LocalConversation, action_id: str, requests: list[str]
) -> None:
    assert _unknown_outcomes(conversation) == ["call_a"]
    assert _requests_for(conversation, action_id) == requests
    current = conversation.state.current_confirmation
    assert current is None or not current.pending
    assert conversation.state.execution_status == ConversationExecutionStatus.FINISHED


def test_rewinding_onto_the_first_call_of_a_dispatched_batch_does_not_run_it_again(
    tmp_path, marker
):
    conversation = open_conversation(
        str(tmp_path / "conversations"),
        str(uuid.uuid4()),
        make_agent(tool_calls("a", "b"), tool_calls("c"), text()),
    )
    conversation.set_confirmation_policy(ExplicitConfirm())
    conversation.send_message("go")
    conversation.run()
    approved = conversation.decide_confirmation(_request_id(conversation), True)
    conversation.run()  # runs "a" and "b", then the agent proposes "c"
    assert _marks(marker) == ["a", "b"]
    assert conversation.state.execution_status == WAITING
    action_a, action_b = approved.action_ids
    assert approved.head_event_id == action_b
    requests = _requests_for(conversation, action_a)

    conversation.navigate_to(action_a)
    conversation.run()

    assert _marks(marker) == ["a", "b"]
    _assert_settled_without_asking_again(conversation, action_a, requests)


def test_rewinding_past_an_event_after_a_dispatched_call_does_not_run_it_again(
    tmp_path, marker
):
    conversation = open_conversation(
        str(tmp_path / "conversations"),
        str(uuid.uuid4()),
        make_agent(tool_calls("a"), tool_calls("c"), text()),
    )
    conversation.set_confirmation_policy(ExplicitConfirm())
    conversation.send_message("go")
    conversation.run()
    [action_a] = _current(conversation).action_ids
    # Stands in for an event recorded after the call, such as an analyzer's,
    # so the approved request is minted with that event as its HEAD.
    later = PauseEvent()
    with conversation.state:
        conversation._on_event(later)
    conversation.navigate_to(later.id)
    conversation.run()
    approved = conversation.decide_confirmation(_request_id(conversation), True)
    assert approved.head_event_id == later.id
    conversation.run()  # runs "a", then the agent proposes "c"
    assert _marks(marker) == ["a"]
    assert conversation.state.execution_status == WAITING
    requests = _requests_for(conversation, action_a)

    conversation.navigate_to(action_a)
    conversation.run()

    assert _marks(marker) == ["a"]
    _assert_settled_without_asking_again(conversation, action_a, requests)


def test_client_decision_id_is_bound_to_the_first_decision_only(tmp_path, marker):
    conversation = _waiting(tmp_path, "a")
    request_id = _request_id(conversation)
    original = uuid.uuid4()

    first = conversation.decide_confirmation(
        request_id, approve=True, client_decision_id=original
    )
    assert first.client_decision_id == str(original)
    for retry_id in (uuid.uuid4(), None):
        again = conversation.decide_confirmation(
            request_id, approve=True, client_decision_id=retry_id
        )
        assert again == first
    with pytest.raises(ConfirmationConflict):
        conversation.decide_confirmation(
            request_id, approve=False, client_decision_id=uuid.uuid4()
        )

    assert _current(conversation).client_decision_id == str(original)
    [audit] = _events(conversation, ConfirmationDecisionEvent)
    assert audit.client_decision_id == str(original)
    assert str(original) not in str(audit.visualize)


def test_unattributed_decision_stays_unattributed_on_retry(tmp_path, marker):
    conversation = _waiting(tmp_path, "a")
    request_id = _request_id(conversation)

    conversation.decide_confirmation(request_id, approve=False)
    retry = conversation.decide_confirmation(
        request_id, approve=False, client_decision_id=uuid.uuid4()
    )

    assert retry.client_decision_id is None
    [audit] = _events(conversation, ConfirmationDecisionEvent)
    assert audit.client_decision_id is None


def test_retry_after_reopen_returns_the_committed_client_decision_id(tmp_path, marker):
    conversation = _waiting(tmp_path, "a")
    request_id = _request_id(conversation)
    original = uuid.uuid4()
    conversation.decide_confirmation(
        request_id, approve=True, client_decision_id=original
    )
    conversation.close()  # the caller never saw the response

    reopened = open_conversation(
        str(tmp_path / "conversations"), str(conversation.id), make_agent(text())
    )
    retry = reopened.decide_confirmation(
        request_id, approve=True, client_decision_id=uuid.uuid4()
    )

    assert retry.client_decision_id == str(original)
    reopened.run()
    assert _marks(marker) == ["a"]


def test_failed_commit_binds_the_client_decision_id_of_the_retry(tmp_path, marker):
    conversation_id = uuid.uuid4()
    store = _FailingStateStore(str(tmp_path / "conversations" / conversation_id.hex))
    conversation = open_conversation(
        str(tmp_path / "conversations"),
        str(conversation_id),
        make_agent(tool_calls("a"), text()),
        file_store=store,
    )
    conversation.set_confirmation_policy(ExplicitConfirm())
    conversation.send_message("go")
    conversation.run()
    request_id = _request_id(conversation)

    store.fail = True
    with pytest.raises(OSError):
        conversation.decide_confirmation(
            request_id, approve=True, client_decision_id=uuid.uuid4()
        )
    store.fail = False
    retry_id = uuid.uuid4()
    record = conversation.decide_confirmation(
        request_id, approve=True, client_decision_id=retry_id
    )

    assert record.client_decision_id == str(retry_id)


def test_record_persisted_before_client_decision_ids_stays_unattributed(
    tmp_path, marker
):
    conversation = _waiting(tmp_path, "a")
    request_id = _request_id(conversation)
    conversation.decide_confirmation(request_id, approve=True)
    conversation.close()
    state_file = tmp_path / "conversations" / conversation.id.hex / "base_state.json"
    state = json.loads(state_file.read_text())
    assert state["confirmation_records"]
    for record in state["confirmation_records"]:
        record.pop("client_decision_id", None)
    state_file.write_text(json.dumps(state))

    reopened = open_conversation(
        str(tmp_path / "conversations"), str(conversation.id), make_agent(text())
    )
    retry = reopened.decide_confirmation(
        request_id, approve=True, client_decision_id=uuid.uuid4()
    )

    assert retry.decision == "approved"
    assert retry.client_decision_id is None


def _managed(tmp_path: Path, *labels: str) -> LocalConversation:
    return _waiting(tmp_path, *labels, managed_confirmation=True)


def _reopen_managed(tmp_path: Path, conversation: LocalConversation):
    """Close ``conversation`` and load it again as a new managed process."""
    conversation.close()
    return open_conversation(
        str(tmp_path / "conversations"),
        str(conversation.id),
        make_agent(text()),
        managed_confirmation=True,
    )


def _approve_attested(conversation: LocalConversation, **kwargs):
    """Approve the current request as the trusted caller attests it."""
    request = _current(conversation)
    return conversation.decide_confirmation(
        request.request_id,
        approve=True,
        actions_digest=request.actions_digest,
        **kwargs,
    )


@pytest.mark.parametrize("attested", [None, "digest-of-other-actions"])
def test_managed_decision_needs_the_pending_actions_digest(tmp_path, marker, attested):
    conversation = _managed(tmp_path, "a")
    request = _current(conversation)

    with pytest.raises(ConfirmationConflict) as exc:
        conversation.decide_confirmation(
            request.request_id, approve=True, actions_digest=attested
        )

    assert exc.value.reason == "stale"
    assert _current(conversation) == request
    conversation.run()
    assert _marks(marker) == []
    assert conversation.state.execution_status == WAITING


def test_managed_live_attested_approval_runs_once(tmp_path, marker):
    conversation = _managed(tmp_path, "a")

    record = _approve_attested(conversation)
    conversation.run()

    assert record.decision == "approved"
    assert _marks(marker) == ["a"]
    assert conversation.state.execution_status == ConversationExecutionStatus.FINISHED


@pytest.mark.parametrize("decided", [True, False])
def test_managed_restart_asks_again_for_unstarted_calls(tmp_path, marker, decided):
    conversation = _managed(tmp_path, "a")
    request_id = _request_id(conversation)
    client_decision_id = uuid.uuid4()
    if decided:
        _approve_attested(conversation, client_decision_id=client_decision_id)

    reopened = _reopen_managed(tmp_path, conversation)

    fresh = _current(reopened)
    assert fresh.pending and fresh.request_id != request_id
    state_file = tmp_path / "conversations" / reopened.id.hex / "base_state.json"
    on_disk = json.loads(state_file.read_text())["confirmation_records"][-1]
    assert on_disk["request_id"] == fresh.request_id
    with pytest.raises(ConfirmationConflict):
        reopened.decide_confirmation(
            request_id, approve=True, actions_digest=fresh.actions_digest
        )
    reopened.run()
    assert _marks(marker) == []
    assert reopened.state.execution_status == WAITING
    # The live decision stays on record as it was published, attributed.
    approvals = [
        (e.request_id, e.client_decision_id)
        for e in _events(reopened, ConfirmationDecisionEvent)
        if e.decision == "approved"
    ]
    assert approvals == ([(request_id, str(client_decision_id))] if decided else [])

    _approve_attested(reopened)
    reopened.run()
    assert _marks(marker) == ["a"]


def test_managed_restart_never_reruns_a_started_dispatch(tmp_path, marker):
    conversation = _managed(tmp_path, "a")
    _approve_attested(conversation)
    with conversation._state:
        conversation._state.transition(
            ConversationExecutionStatus.RUNNING, "run started"
        )
        conversation.begin_tool_dispatch(
            conversation.state.waiting_actions(), pending=True
        )

    reopened = _reopen_managed(tmp_path, conversation)
    reopened.run()

    assert _unknown_outcomes(reopened) == ["call_a"]
    assert reopened.state.waiting_actions() == []
    assert _marks(marker) == []


def test_legacy_request_without_a_digest_is_reissued_for_an_attested_decision(
    tmp_path, marker
):
    conversation = _waiting(tmp_path, "a")
    request_id = _request_id(conversation)
    conversation.close()
    state_file = tmp_path / "conversations" / conversation.id.hex / "base_state.json"
    state = json.loads(state_file.read_text())
    state["confirmation_records"][-1].pop("actions_digest")
    state_file.write_text(json.dumps(state))
    reopened = open_conversation(
        str(tmp_path / "conversations"), str(conversation.id), make_agent(text())
    )

    with pytest.raises(ConfirmationConflict):
        reopened.decide_confirmation(request_id, approve=True, actions_digest="x")

    fresh = _current(reopened)
    assert fresh.pending and fresh.request_id != request_id
    assert fresh.actions_digest is not None
    _approve_attested(reopened)
    reopened.run()
    assert _marks(marker) == ["a"]
