"""Explicit confirmation across a real child-process death and reopen.

Each test starts its own child process, lets it stop at a known point, kills
that child with SIGKILL, and reopens the conversation from the same directory
in this process.
"""

import os
import signal
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path

import pytest

from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import (
    AgentErrorEvent,
    ConfirmationDecisionEvent,
    ObservationEvent,
    UserRejectObservation,
)
from openhands.sdk.event.confirmation import confirmation_decision_event_id
from openhands.sdk.security.confirmation_policy import ExplicitConfirm
from tests.sdk.conversation.explicit_confirmation_fixture import (
    HANG_ENV,
    MARKER_ENV,
    READY_ENV,
    SUPERSEDE_REASON,
    make_agent,
    open_conversation,
    text,
)


pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="uses SIGKILL on a child process"
)

REPO_ROOT = Path(__file__).resolve().parents[4]


def _run_child_until_ready_then_kill(
    tmp_path: Path, mode: str, hang_on: str
) -> tuple[str, str, Path]:
    persistence_dir = str(tmp_path / "conversations")
    conversation_id = str(uuid.uuid4())
    marker = tmp_path / "marker"
    ready = tmp_path / "ready"
    env = {
        **os.environ,
        MARKER_ENV: str(marker),
        READY_ENV: str(ready),
        HANG_ENV: hang_on,
        "OPENHANDS_SUPPRESS_BANNER": "1",
        "PYTHONPATH": str(REPO_ROOT),
    }
    child = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "tests.sdk.conversation.explicit_confirmation_fixture",
            mode,
            persistence_dir,
            conversation_id,
        ],
        cwd=REPO_ROOT,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )
    try:
        deadline = time.monotonic() + 120
        while not ready.exists():
            if child.poll() is not None:
                stderr = child.stderr.read().decode() if child.stderr else ""
                pytest.fail(f"child exited early ({child.returncode}): {stderr}")
            assert time.monotonic() < deadline, "child never reached the stop point"
            time.sleep(0.05)
        child.send_signal(signal.SIGKILL)
        assert child.wait(timeout=30) == -signal.SIGKILL
    finally:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=30)
        if child.stderr:
            child.stderr.close()
    return persistence_dir, conversation_id, marker


def test_kill_after_decision_commit_before_audit_publication(tmp_path, monkeypatch):
    persistence_dir, conversation_id, marker = _run_child_until_ready_then_kill(
        tmp_path, "decision", "after_decision_commit"
    )
    monkeypatch.setenv(MARKER_ENV, str(marker))
    assert not marker.exists()
    conversation_dir = Path(persistence_dir) / uuid.UUID(conversation_id).hex
    assert '"decision":"approved"' in (conversation_dir / "base_state.json").read_text()
    on_disk = [p.read_text() for p in (conversation_dir / "events").glob("*.json")]
    assert on_disk and not any("ConfirmationDecisionEvent" in e for e in on_disk)

    reopened = open_conversation(persistence_dir, conversation_id, make_agent(text()))

    record = reopened.state.current_confirmation
    assert isinstance(reopened.state.confirmation_policy, ExplicitConfirm)
    assert record is not None and record.decision == "approved"
    assert record.decision_id is not None and not record.dispatch_started
    audit = [
        e for e in reopened.state.events if isinstance(e, ConfirmationDecisionEvent)
    ]
    assert [a.id for a in audit] == [confirmation_decision_event_id(record.decision_id)]
    assert audit[0].request_id == record.request_id
    assert audit[0].action_ids == record.action_ids
    # The audit carries the committed decision time, apart from its own
    # (republication) timestamp, which stays server-local like every event.
    assert record.decided_at is not None
    assert audit[0].decided_at == record.decided_at
    assert datetime.fromisoformat(audit[0].timestamp).tzinfo is None

    # Retrying the committed decision is idempotent and publishes nothing new.
    assert reopened.decide_confirmation(record.request_id, approve=True) == record
    reopened.close()
    again = open_conversation(persistence_dir, conversation_id, make_agent(text()))
    assert (
        len([e for e in again.state.events if isinstance(e, ConfirmationDecisionEvent)])
        == 1
    )

    again.run()
    assert marker.read_text().splitlines() == ["a"]
    assert again.state.execution_status == ConversationExecutionStatus.FINISHED


def test_kill_during_two_tool_batch_does_not_rerun_side_effects(tmp_path, monkeypatch):
    persistence_dir, conversation_id, marker = _run_child_until_ready_then_kill(
        tmp_path, "batch", "tool:a"
    )
    monkeypatch.setenv(MARKER_ENV, str(marker))
    assert marker.read_text().splitlines() == ["a"]

    reopened = open_conversation(persistence_dir, conversation_id, make_agent(text()))

    record = reopened.state.current_confirmation
    assert record is not None
    assert record.decision == "approved" and record.dispatch_started
    unknown = [
        e
        for e in reopened.state.events
        if isinstance(e, AgentErrorEvent) and "outcome unknown" in e.error
    ]
    assert sorted(e.tool_call_id for e in unknown) == ["call_a", "call_b"]
    assert not [e for e in reopened.state.events if type(e) is ObservationEvent]

    reopened.run()

    assert marker.read_text().splitlines() == ["a"]
    assert reopened.state.execution_status == ConversationExecutionStatus.FINISHED
    unknown_after = [
        e
        for e in reopened.state.events
        if isinstance(e, AgentErrorEvent) and "outcome unknown" in e.error
    ]
    assert len(unknown_after) == 2


def test_kill_after_first_result_keeps_it_and_reports_the_rest_unknown(
    tmp_path, monkeypatch
):
    persistence_dir, conversation_id, marker = _run_child_until_ready_then_kill(
        tmp_path, "batch", "after_first_result"
    )
    monkeypatch.setenv(MARKER_ENV, str(marker))
    assert marker.read_text().splitlines() == ["a", "b"]

    reopened = open_conversation(persistence_dir, conversation_id, make_agent(text()))

    results = [e for e in reopened.state.events if type(e) is ObservationEvent]
    assert [e.tool_call_id for e in results] == ["call_a"]
    unknown = [
        e
        for e in reopened.state.events
        if isinstance(e, AgentErrorEvent) and "outcome unknown" in e.error
    ]
    assert [e.tool_call_id for e in unknown] == ["call_b"]

    reopened.run()

    assert marker.read_text().splitlines() == ["a", "b"]
    assert reopened.state.execution_status == ConversationExecutionStatus.FINISHED
    assert len([e for e in reopened.state.events if type(e) is ObservationEvent]) == 1


def test_kill_after_supersede_commit_answers_the_batch_on_reopen(tmp_path, monkeypatch):
    persistence_dir, conversation_id, marker = _run_child_until_ready_then_kill(
        tmp_path, "supersede", "after_supersede_commit"
    )
    monkeypatch.setenv(MARKER_ENV, str(marker))
    conversation_dir = Path(persistence_dir) / uuid.UUID(conversation_id).hex
    on_disk = [p.read_text() for p in (conversation_dir / "events").glob("*.json")]
    assert not any("UserRejectObservation" in e for e in on_disk)

    def check(conversation) -> None:
        state = conversation.state
        record = state.current_confirmation
        assert record is not None and record.decision == "superseded"
        assert record.superseded_reason == SUPERSEDE_REASON
        assert len(state.confirmation_records) == 1, "no new request was minted"
        assert state.waiting_actions() == []
        rejections = [e for e in state.events if isinstance(e, UserRejectObservation)]
        assert [(r.action_id, r.tool_call_id) for r in rejections] == list(
            zip(record.action_ids, record.tool_call_ids)
        )
        assert {(r.rejection_source, r.source) for r in rejections} == {
            ("superseded", "environment")
        }
        assert {r.rejection_reason for r in rejections} == {SUPERSEDE_REASON}
        audit = [e for e in state.events if isinstance(e, ConfirmationDecisionEvent)]
        assert [(a.decision, a.source) for a in audit] == [
            ("superseded", "environment")
        ]

    reopened = open_conversation(persistence_dir, conversation_id, make_agent(text()))
    check(reopened)
    assert reopened.state.execution_status == ConversationExecutionStatus.IDLE
    reopened.close()

    again = open_conversation(persistence_dir, conversation_id, make_agent(text()))
    check(again)
    again.run()

    check(again)
    assert again.state.execution_status == ConversationExecutionStatus.FINISHED
    assert not marker.exists()
