"""Tests for the /goal driver loop in EventService (the agent-server side).

These drive a real EventService + LocalConversation with a scripted TestLLM
agent (each run finishes on a content-only reply) and a separate scripted judge.
"""

import asyncio
import json
from typing import cast
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import PrivateAttr, SecretStr

from openhands.agent_server.event_service import EventService
from openhands.agent_server.goal_session import GoalSession, last_goal_event
from openhands.agent_server.models import StoredConversation
from openhands.sdk.agent import Agent
from openhands.sdk.conversation.event_store import EventLog
from openhands.sdk.conversation.goal.prompts import FOLLOWUP_PROMPT, RESUME_PROMPT
from openhands.sdk.conversation.persistence_const import BASE_STATE
from openhands.sdk.conversation.state import (
    ConversationExecutionStatus,
    ConversationState,
)
from openhands.sdk.event import (
    ActionEvent,
    AgentErrorEvent,
    MessageEvent,
    ObservationEvent,
)
from openhands.sdk.event.ask_user import find_pending_ask
from openhands.sdk.event.conversation_state import ConversationStateUpdateEvent
from openhands.sdk.hooks import HookConfig, HookDefinition, HookMatcher
from openhands.sdk.llm import LLM, Message, MessageToolCall, TextContent
from openhands.sdk.llm.exceptions import (
    LLMNoResponseError,
    LLMRateLimitError,
    LLMServiceUnavailableError,
    LLMTimeoutError,
)
from openhands.sdk.security.confirmation_policy import AlwaysConfirm
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import Tool
from openhands.sdk.workspace import LocalWorkspace
from openhands.tools.ask_user import AskUserTool
from openhands.tools.terminal import TerminalAction, TerminalObservation
from tests.command_utils import python_command
from tests.conftest import create_mock_litellm_response
from tests.sdk.conversation.local.test_send_message_during_step import (
    GATE,
    _StepHoldTool,
    _tool_call_message,
)
from tests.tools.ask_user.test_ask_user import QUESTION


def _scripted(*texts: str, usage_id: str) -> TestLLM:
    return TestLLM.from_messages(
        [Message(role="assistant", content=[TextContent(text=t)]) for t in texts],
        usage_id=usage_id,
    )


class _GatedJudge(TestLLM):
    _gate: asyncio.Event = PrivateAttr(default_factory=asyncio.Event)
    _entered: asyncio.Event = PrivateAttr(default_factory=asyncio.Event)
    _cancelled: bool = PrivateAttr(default=False)

    async def acompletion(self, *args, **kwargs):
        self._entered.set()
        try:
            await self._gate.wait()
        except asyncio.CancelledError:
            self._cancelled = True
            raise
        return await super().acompletion(*args, **kwargs)


def _gated_judge(*texts: str) -> _GatedJudge:
    return cast(
        _GatedJudge,
        _GatedJudge.from_messages(
            [Message(role="assistant", content=[TextContent(text=t)]) for t in texts],
            usage_id="judge",
        ),
    )


def _goal_status_updates(event_service: EventService) -> list:
    return [
        e.value
        for e in event_service.get_conversation()._state.events
        if isinstance(e, ConversationStateUpdateEvent) and e.key == "goal"
    ]


@pytest.fixture
def event_service(tmp_path):
    with patch("openhands.sdk.llm.utils.model_info.httpx.get") as mock_get:
        mock_get.return_value = MagicMock(json=lambda: {"data": []})
        service = EventService(
            stored=StoredConversation(
                id=uuid4(),
                workspace=LocalWorkspace(working_dir=str(tmp_path / "workspace")),
            ),
            agent=Agent(
                llm=LLM(usage_id="agent", model="test-model", api_key=SecretStr("x")),
                tools=[],
            ),
            conversations_dir=tmp_path / "conversations",
        )
        yield service


async def _start(service: EventService, tmp_path, *agent_turns: str) -> None:
    """Start the service and install a scripted agent LLM (one reply per run)."""
    (tmp_path / "workspace").mkdir(exist_ok=True)
    await service.start()
    service.get_conversation().switch_llm(_scripted(*agent_turns, usage_id="agent"))


_DONE = '{"score": 1.0, "complete": true, "missing": ""}'
_NOT_DONE = '{"score": 0.2, "complete": false, "missing": "tests"}'


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("agent_turns", "verdicts", "max_iterations", "status", "iterations"),
    [
        (("turn 1", "turn 2"), (_NOT_DONE, _DONE), 5, "complete", 2),
        (("turn 1", "turn 2"), (_NOT_DONE, _NOT_DONE), 2, "capped", 2),
    ],
    ids=["completes-after-two-rounds", "caps-at-max"],
)
async def test_goal_loop_outcomes(
    event_service, tmp_path, agent_turns, verdicts, max_iterations, status, iterations
):
    await _start(event_service, tmp_path, *agent_turns)
    judge = _scripted(*verdicts, usage_id="judge")
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=judge, max_iterations=max_iterations
        )
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)

        outcome = event_service._goal_loop_outcome
        assert outcome is not None
        assert outcome.status == status
        assert outcome.iterations == iterations
    finally:
        await event_service.close()


@pytest.mark.asyncio
async def test_goal_loop_emits_status_events(event_service, tmp_path):
    # The loop publishes ConversationStateUpdateEvent(key="goal") at each
    # lifecycle point; they are persisted to the shared event log (and streamed
    # to subscribers) so a UI can render a progress chip.
    await _start(event_service, tmp_path, "did the work")
    judge = _scripted(
        '{"score": 1.0, "complete": true, "missing": ""}', usage_id="judge"
    )
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=judge, max_iterations=3
        )
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)

        updates = [
            e.value
            for e in event_service.get_conversation()._state.events
            if isinstance(e, ConversationStateUpdateEvent) and e.key == "goal"
        ]
        assert updates, "expected goal-status events"
        # First update: running + active. Last: complete + inactive.
        assert updates[0]["active"] is True
        assert updates[0]["status"] == "running"
        assert updates[-1]["active"] is False
        assert updates[-1]["status"] == "complete"
        assert updates[-1]["iteration"] == 1
        assert updates[-1]["objective"] == "build x"
    finally:
        await event_service.close()


@pytest.mark.asyncio
async def test_goal_loop_emits_per_round_verdicts(event_service, tmp_path):
    # Each continuing round publishes its judge verdict (score + missing) on the
    # running status event, so a UI can show per-round feedback, not just the
    # terminal verdict.
    await _start(event_service, tmp_path, "turn 1", "turn 2")
    judge = _scripted(_NOT_DONE, _DONE, usage_id="judge")
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=judge, max_iterations=5
        )
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)

        updates = _goal_status_updates(event_service)
        # The kickoff update (iteration 0) has no verdict yet.
        kickoff = next(u for u in updates if u["phase"] == "ready")
        assert kickoff["verdict"] is None
        # The mid-loop "running" update for round 1 carries the round's verdict.
        round_one = next(
            u for u in updates if u["phase"] == "ready" and u["iteration"] == 1
        )
        assert round_one["verdict"] is not None
        assert round_one["verdict"]["score"] == 0.2
        assert round_one["verdict"]["missing"] == "tests"
        assert kickoff["delivery"] == round_one["delivery"] == "delivered"
        assert round_one["evaluation_id"] != updates[-1]["evaluation_id"]
        assert round_one["goal_id"] == kickoff["goal_id"] == updates[-1]["goal_id"]
    finally:
        await event_service.close()


@pytest.mark.asyncio
async def test_goal_loop_defaults_judge_to_agent_llm(event_service, tmp_path):
    # No judge_llm passed -> the agent's own LLM is used as the judge, so its
    # scripted queue serves both the agent turn and the verdict. This is the
    # path the POST /goal endpoint always takes.
    await _start(
        event_service,
        tmp_path,
        "did the work",
        '{"score": 1.0, "complete": true, "missing": ""}',
    )
    try:
        await event_service.start_goal_loop("build x", max_iterations=3)
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)

        outcome = event_service._goal_loop_outcome
        assert outcome is not None
        assert outcome.status == "complete"
        assert outcome.iterations == 1
    finally:
        await event_service.close()


@pytest.mark.asyncio
async def test_start_goal_loop_rejects_empty_objective(event_service, tmp_path):
    await _start(event_service, tmp_path, "noop")
    judge = _scripted("{}", usage_id="judge")
    try:
        with pytest.raises(ValueError):
            await event_service.start_goal_loop("   ", judge_llm=judge)
    finally:
        await event_service.close()


@pytest.mark.asyncio
async def test_start_goal_loop_rejects_concurrent_goal_loop(event_service, tmp_path):
    await _start(event_service, tmp_path, "noop")
    judge = _scripted("{}", usage_id="judge")
    try:
        # Occupy the goal loop slot with a task that won't finish on its own.
        event_service._goal_loop_task = asyncio.create_task(asyncio.sleep(10))
        with pytest.raises(ValueError, match="goal_already_running"):
            await event_service.start_goal_loop("build x", judge_llm=judge)
    finally:
        event_service._goal_loop_task.cancel()
        event_service._goal_loop_task = None
        await event_service.close()


@pytest.mark.asyncio
async def test_stop_goal_loop_when_idle_returns_false(event_service, tmp_path):
    await _start(event_service, tmp_path, "noop")
    try:
        assert await event_service.stop_goal_loop() is False
    finally:
        await event_service.close()


@pytest.mark.asyncio
async def test_user_message_stops_running_goal_loop(event_service, tmp_path):
    # A user message on the normal chat path cancels a running goal loop before
    # being processed.
    await _start(event_service, tmp_path, "noop")
    try:
        event_service._goal_loop_task = asyncio.create_task(asyncio.sleep(30))
        await event_service.send_message(
            Message(role="user", content=[TextContent(text="hello")]), run=False
        )
        assert event_service._goal_loop_task.done()
    finally:
        await event_service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["stop", "interrupt"])
async def test_stop_running_goal_loop_emits_interrupted(
    event_service, tmp_path, operation
):
    await _start(event_service, tmp_path, "did the work", "extra run")
    judge = _gated_judge(_NOT_DONE)
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=judge, max_iterations=5
        )
        # Wait until the judge is blocked: the goal is mid-audit, no run in flight.
        await asyncio.wait_for(judge._entered.wait(), timeout=5)

        if operation == "stop":
            assert await event_service.stop_goal_loop() is True
        else:
            await asyncio.wait_for(event_service.interrupt(), timeout=5)
        assert judge._cancelled
        assert (
            sum(
                isinstance(e, MessageEvent) and e.source == "agent"
                for e in event_service.get_conversation().state.events
            )
            == 1
        )
        updates = _goal_status_updates(event_service)
        assert updates[-1]["status"] == "interrupted"
        assert updates[-1]["active"] is False
        # The audit was abandoned, so the round is not counted as completed.
        assert updates[-1]["iteration"] == 0
    finally:
        await event_service.close()


@pytest.mark.asyncio
async def test_resume_from_interrupted_status(event_service, tmp_path):
    await _start(event_service, tmp_path, "resumed and finished")
    # Simulate a goal loop that was interrupted at round 1 of 5.
    conversation = event_service.get_conversation()
    with conversation._state:
        conversation._on_event(
            ConversationStateUpdateEvent(
                key="goal",
                value={
                    "active": False,
                    "status": "interrupted",
                    "iteration": 1,
                    "max_iterations": 5,
                    "objective": "build x",
                    "verdict": None,
                },
            )
        )
    judge = _scripted(
        '{"score": 1.0, "complete": true, "missing": ""}', usage_id="judge"
    )
    try:
        await event_service.resume_goal_loop(judge_llm=judge)
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)

        outcome = event_service._goal_loop_outcome
        assert outcome is not None
        assert outcome.status == "complete"
        assert outcome.iterations == 2  # resumed from round 1 -> completed at round 2
    finally:
        await event_service.close()


@pytest.mark.asyncio
async def test_resume_after_failed_audit_never_exceeds_cap(event_service, tmp_path):
    await _start(event_service, tmp_path, "did the work")
    failing_judge = TestLLM.from_messages(
        [RuntimeError("judge network error") for _ in range(3)], usage_id="judge"
    )
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=failing_judge, max_iterations=1
        )
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)
        for _ in range(2):
            await event_service.resume_goal_loop(judge_llm=failing_judge)
            await asyncio.wait_for(event_service._goal_loop_task, timeout=15)
        failed = [u for u in _goal_status_updates(event_service) if not u["active"]]
        assert len(failed) == failing_judge.call_count == 3
        assert all(u["status"] == "interrupted" and not u["iteration"] for u in failed)
        assert all(u["attempts"] == 1 for u in failed)
    finally:
        await event_service.close()

    service = _reopen(event_service, tmp_path)
    await service.start()
    try:
        service.get_conversation().switch_llm(_scripted("extra", usage_id="agent"))
        await service.resume_goal_loop(judge_llm=_scripted(_NOT_DONE, usage_id="judge"))
        assert service._goal_loop_task is not None
        await asyncio.wait_for(service._goal_loop_task, timeout=15)
        final = _goal_status_updates(service)[-1]
        assert final["status"] == "capped"
        assert final["iteration"] == final["attempts"] == 1
        assert final["evaluation_id"]
        assert {u["evaluation_id"] for u in failed} == {final["evaluation_id"]}
        assert (
            sum(
                isinstance(e, MessageEvent)
                for e in service.get_conversation().state.events
            )
            == 2
        )
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_resume_does_not_retry_a_judge_on_changed_evidence(
    event_service, tmp_path
):
    await _start(event_service, tmp_path, "first", "extra")
    judge = TestLLM.from_messages([RuntimeError("unavailable")], usage_id="judge")
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=judge, max_iterations=1
        )
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)
        await event_service.send_message(
            Message(role="user", content=[TextContent(text="Changed")])
        )
        await event_service.resume_goal_loop(judge_llm=judge)
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)
        status = _goal_status_updates(event_service)[-1]
        assert status["status"] == "capped"
        assert status["attempts"] == judge.call_count == 1
        assert status["iteration"] == 0
    finally:
        await event_service.close()


@pytest.mark.asyncio
async def test_resume_cannot_move_a_receipt_to_another_branch(
    event_service, tmp_path, monkeypatch
):
    await _start(event_service, tmp_path, "first", "extra")
    judge = TestLLM.from_messages([RuntimeError("unavailable")], usage_id="judge")
    conversation = event_service.get_conversation()
    begin = GoalSession.begin

    def navigate_then_begin(session, current):
        conversation.navigate_to(None)
        conversation.send_message("New branch")
        begin(session, current)

    try:
        await event_service.start_goal_loop("build x", judge_llm=judge)
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)
        original = last_goal_event(conversation)
        assert original and original.parent_id
        monkeypatch.setattr(GoalSession, "begin", navigate_then_begin)
        await event_service.resume_goal_loop(judge_llm=judge)
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)
        assert last_goal_event(conversation) == original
        with pytest.raises(ValueError, match="no_resumable_goal"):
            await event_service.resume_goal_loop(judge_llm=judge)
        assert judge.call_count == 1
    finally:
        await event_service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored_iteration", "stored_max", "override_max", "final_iteration"),
    [(1, 1, None, 1), (3, 5, 2, 2)],
    ids=["stored-at-cap", "lower-max-override"],
)
async def test_resume_from_status_at_cap_never_exceeds_cap(
    event_service,
    tmp_path,
    stored_iteration,
    stored_max,
    override_max,
    final_iteration,
):
    await _start(event_service, tmp_path, "resumed")
    conversation = event_service.get_conversation()
    with conversation._state:
        conversation._on_event(
            ConversationStateUpdateEvent(
                key="goal",
                value={
                    "active": False,
                    "status": "interrupted",
                    "iteration": stored_iteration,
                    "max_iterations": stored_max,
                    "objective": "build x",
                    "verdict": None,
                },
            )
        )
    try:
        await event_service.resume_goal_loop(
            judge_llm=_scripted(_NOT_DONE, usage_id="judge"),
            max_iterations=override_max,
        )
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)

        updates = _goal_status_updates(event_service)[1:]  # skip the stored one
        assert updates[-1]["status"] == "capped"
        assert updates[-1]["iteration"] == final_iteration
        assert not any(isinstance(e, MessageEvent) for e in conversation.state.events)
        assert all(u["iteration"] <= u["max_iterations"] for u in updates)
    finally:
        await event_service.close()


@pytest.mark.asyncio
async def test_resume_without_resumable_goal_loop_raises(event_service, tmp_path):
    await _start(event_service, tmp_path, "noop")
    judge = _scripted("{}", usage_id="judge")
    try:
        with pytest.raises(ValueError, match="no_resumable_goal"):
            await event_service.resume_goal_loop(judge_llm=judge)
    finally:
        await event_service.close()


@pytest.mark.asyncio
async def test_resume_after_completed_goal_loop_raises(event_service, tmp_path):
    # A completed (or capped) goal loop is not resumable.
    await _start(event_service, tmp_path, "noop")
    conversation = event_service.get_conversation()
    with conversation._state:
        conversation._on_event(
            ConversationStateUpdateEvent(
                key="goal",
                value={
                    "active": False,
                    "status": "complete",
                    "iteration": 2,
                    "max_iterations": 5,
                    "objective": "build x",
                    "verdict": None,
                },
            )
        )
    judge = _scripted("{}", usage_id="judge")
    try:
        with pytest.raises(ValueError, match="no_resumable_goal"):
            await event_service.resume_goal_loop(judge_llm=judge)
    finally:
        await event_service.close()


@pytest.mark.asyncio
async def test_goal_loop_halts_on_run_error_as_interrupted(event_service, tmp_path):
    # Simulate "out of credits": the agent's run raises. The goal loop must record an
    # interrupted (resumable) status, not die silently with no outcome.
    (tmp_path / "workspace").mkdir(exist_ok=True)
    await event_service.start()
    event_service.get_conversation().switch_llm(
        TestLLM.from_messages([RuntimeError("out of credits")], usage_id="agent")
    )
    judge = _scripted(
        '{"score": 0.1, "complete": false, "missing": "x"}', usage_id="judge"
    )
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=judge, max_iterations=1
        )
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)

        updates = _goal_status_updates(event_service)
        assert updates[-1]["status"] == "interrupted"
        assert updates[-1]["active"] is False
        assert updates[-1]["attempts"] == 1
        assert event_service._goal_loop_outcome is None
        await event_service.resume_goal_loop(judge_llm=judge)
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)
        assert _goal_status_updates(event_service)[-1]["status"] == "capped"
        assert judge.call_count == 0
    finally:
        await event_service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("made_progress", [True, False])
async def test_goal_only_judges_stuck_runs_with_new_work(
    event_service, tmp_path, made_progress
):
    await _start(event_service, tmp_path, "turn 1", "turn 2")
    conversation = event_service.get_conversation()
    original_arun = conversation.arun

    async def first_stuck():
        conversation.arun = original_arun
        if made_progress:
            await original_arun()
        with conversation.state:
            conversation.state.execution_status = ConversationExecutionStatus.STUCK

    conversation.arun = first_stuck
    judge = _scripted(_NOT_DONE, _DONE, usage_id="judge")
    try:
        await event_service.start_goal_loop("build x", judge_llm=judge)
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)
        status = _goal_status_updates(event_service)[-1]
        assert status["status"] == ("complete" if made_progress else "interrupted")
        assert status["iteration"] == judge.call_count == (2 if made_progress else 0)
    finally:
        await event_service.close()


@pytest.mark.asyncio
async def test_goal_loop_emits_interrupted_on_unexpected_error(event_service, tmp_path):
    # A judge LLM that *raises* (e.g. a network error) crashes the loop via the
    # generic `except Exception` path -- distinct from a run error surfaced as
    # ConversationExecutionStatus.ERROR (test above). The loop must still record
    # a terminal interrupted (resumable) status; otherwise the last persisted
    # event stays active=True/running and the UI shows a dead goal as running.
    await _start(event_service, tmp_path, "did the work")
    judge = TestLLM.from_messages(
        [RuntimeError("judge network error")], usage_id="judge"
    )
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=judge, max_iterations=5
        )
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)

        updates = _goal_status_updates(event_service)
        assert updates[-1]["status"] == "interrupted"
        assert updates[-1]["active"] is False
        assert event_service._goal_loop_outcome is None
    finally:
        await event_service.close()


@pytest.mark.asyncio
async def test_start_goal_loop_rejected_while_run_active(event_service, tmp_path):
    # /goal must refuse with conversation_already_running (-> 409) when a normal
    # run is already in flight, instead of slipping in beside it and judging that
    # run's unrelated transcript. A placeholder _run_task stands in for the active
    # run (same pattern as test_start_goal_loop_rejects_concurrent_goal_loop).
    await _start(event_service, tmp_path, "noop")
    judge = _scripted("{}", usage_id="judge")
    try:
        event_service._run_task = asyncio.create_task(asyncio.sleep(10))
        with pytest.raises(ValueError, match="conversation_already_running"):
            await event_service.start_goal_loop("build x", judge_llm=judge)
        assert event_service._goal_loop_task is None
    finally:
        event_service._run_task.cancel()
        event_service._run_task = None
        await event_service.close()


@pytest.mark.asyncio
async def test_resume_goal_loop_rejected_while_run_active(event_service, tmp_path):
    # Resume uses the same busy guard; reuse the placeholder _run_task approach.
    await _start(event_service, tmp_path, "noop")
    conversation = event_service.get_conversation()
    with conversation._state:
        conversation._on_event(
            ConversationStateUpdateEvent(
                key="goal",
                value={
                    "active": False,
                    "status": "interrupted",
                    "iteration": 1,
                    "max_iterations": 5,
                    "objective": "build x",
                    "verdict": None,
                },
            )
        )
    judge = _scripted("{}", usage_id="judge")
    try:
        event_service._run_task = asyncio.create_task(asyncio.sleep(10))
        with pytest.raises(ValueError, match="conversation_already_running"):
            await event_service.resume_goal_loop(judge_llm=judge)
    finally:
        event_service._run_task.cancel()
        event_service._run_task = None
        await event_service.close()


@pytest.mark.asyncio
async def test_goal_loop_holds_capacity_across_rounds(event_service, tmp_path):
    """Every goal round must run on the permit the loop reserved up front.

    Only the first round ran on the reserved permit; later rounds called a plain
    ``run()`` and needed a fresh one, and between rounds the permit was free
    while the judge LLM call ran. A competing request could take it there, and
    the next round's ``run()`` would then raise ``ConversationRunLimitExceeded``
    (a ``RuntimeError``, not a ``ValueError``), escaping to the outer handler and
    ending the goal as ``interrupted`` with work still remaining. The loop keeps
    one permit for its whole lifetime instead.
    """
    await _start(event_service, tmp_path, "turn 1", "turn 2")
    event_service._run_semaphore = asyncio.Semaphore(1)
    judge = _gated_judge(_NOT_DONE, _DONE)
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=judge, max_iterations=5
        )
        # Mid-audit: the first round finished and no run is in flight, but the
        # loop must still hold capacity for the round it is about to start.
        await asyncio.wait_for(judge._entered.wait(), timeout=5)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(event_service._run_semaphore.acquire(), timeout=0.25)

        judge._gate.set()
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)

        outcome = event_service._goal_loop_outcome
        assert outcome is not None
        assert outcome.status == "complete"
        assert outcome.iterations == 2

        # The permit is returned to the shared pool once the loop is done.
        await asyncio.wait_for(event_service._run_semaphore.acquire(), timeout=5)
        event_service._run_semaphore.release()
    finally:
        await event_service.close()


@pytest.mark.asyncio
async def test_goal_loop_release_returns_capacity(event_service, tmp_path):
    """A finished goal loop must not leak the permit it reserved."""
    await _start(event_service, tmp_path, "done")
    event_service._run_semaphore = asyncio.Semaphore(1)
    judge = _scripted(_DONE, usage_id="judge")
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=judge, max_iterations=3
        )
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)
        assert event_service._run_session_slot is None
        assert event_service._run_session_pins == 0
        await asyncio.wait_for(event_service._run_semaphore.acquire(), timeout=5)
        event_service._run_semaphore.release()
    finally:
        await event_service.close()


def _reopen(service: EventService, tmp_path) -> EventService:
    """A fresh EventService over the same persisted conversation (a restart)."""
    return EventService(
        stored=service.stored,
        conversations_dir=tmp_path / "conversations",
    )


def _persist_goal_status(service: EventService, **value) -> None:
    conversation = service.get_conversation()
    with conversation._state:
        conversation._state.goal = {
            "iteration": 1,
            "max_iterations": 5,
            "objective": "build x",
            "verdict": None,
            **value,
        }


@pytest.mark.asyncio
async def test_graceful_restart_marks_active_goal_interrupted(event_service, tmp_path):
    await _start(event_service, tmp_path, "did the work")
    judge = _gated_judge(_NOT_DONE)
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=judge, max_iterations=5
        )
        await asyncio.wait_for(judge._entered.wait(), timeout=5)
        assert _goal_status_updates(event_service)[-1]["status"] == "running"
        # Graceful shutdown with the loop active: close() records nothing.
        await event_service.close()
    finally:
        judge._gate.set()

    restarted = _reopen(event_service, tmp_path)
    await restarted.start()
    try:
        last = _goal_status_updates(restarted)[-1]
        assert last["active"] is False
        assert last["status"] == "interrupted"
        assert last["objective"] == "build x"
        assert last["iteration"] == 0
        assert last["max_iterations"] == 5
        assert last["policy_id"] and last["goal_id"]
        other_judge = TestLLM.from_messages([], model="other-model")
        with pytest.raises(ValueError, match="goal_policy_mismatch"):
            await restarted.resume_goal_loop(judge_llm=other_judge)
        assert _goal_status_updates(restarted)[-1] == last
        restarted.get_conversation().switch_llm(_scripted("done", usage_id="agent"))
        await restarted.resume_goal_loop(judge_llm=_scripted(_DONE, usage_id="judge"))
        assert restarted._goal_loop_task is not None
        await asyncio.wait_for(restarted._goal_loop_task, timeout=15)
        result = _goal_status_updates(restarted)[-1]
        assert result["goal_id"] == last["goal_id"]
        assert result["status"] == "complete"
    finally:
        await restarted.close()


@pytest.mark.asyncio
async def test_hard_kill_restart_marks_active_goal_interrupted_and_resumable(
    event_service, tmp_path
):
    await _start(event_service, tmp_path, "noop")
    # The last status a killed process left behind: still active.
    _persist_goal_status(event_service, active=True, status="running")
    await event_service.close()

    restarted = _reopen(event_service, tmp_path)
    await restarted.start()
    try:
        updates = _goal_status_updates(restarted)
        assert updates[-1] == {
            "active": False,
            "status": "interrupted",
            "iteration": 1,
            "max_iterations": 5,
            "objective": "build x",
            "verdict": None,
        }
        restarted.get_conversation().switch_llm(
            _scripted("resumed and finished", usage_id="agent")
        )
        await restarted.resume_goal_loop(judge_llm=_scripted(_DONE, usage_id="judge"))
        task = restarted._goal_loop_task
        assert task is not None
        await asyncio.wait_for(task, timeout=15)
        outcome = restarted._goal_loop_outcome
        assert outcome is not None
        assert outcome.status == "complete"
        assert outcome.iterations == 2
    finally:
        await restarted.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["complete", "capped", "interrupted"])
async def test_restart_leaves_inactive_goal_status_alone(
    event_service, tmp_path, status
):
    await _start(event_service, tmp_path, "noop")
    _persist_goal_status(event_service, active=False, status=status)
    before = _goal_status_updates(event_service)
    await event_service.close()

    restarted = _reopen(event_service, tmp_path)
    await restarted.start()
    try:
        assert _goal_status_updates(restarted) == before
    finally:
        await restarted.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("answer_in_chat", [False, True], ids=["card", "chat"])
async def test_goal_resume_waits_for_a_real_answer(
    event_service, tmp_path, answer_in_chat, monkeypatch
):
    assert isinstance(event_service.agent, Agent)
    event_service.agent.tools.append(Tool(name=AskUserTool.name))
    await _start(event_service, tmp_path)
    conversation = event_service.get_conversation()
    conversation.switch_llm(
        TestLLM.from_messages(
            [
                Message(
                    role="assistant",
                    tool_calls=[
                        MessageToolCall(
                            id="ask",
                            name="ask_user",
                            arguments=json.dumps(QUESTION),
                            origin="completion",
                        )
                    ],
                ),
                Message(role="assistant", content=[TextContent(text="Shipped")]),
            ],
            usage_id="asking-agent",
        )
    )
    judge = _scripted(_DONE, usage_id="judge")
    published = asyncio.Event()
    release = asyncio.Event()
    run_loop = event_service._run_goal_loop

    async def hold_after_publication(session, generation):
        await run_loop(session, generation)
        published.set()
        await release.wait()

    monkeypatch.setattr(event_service, "_run_goal_loop", hold_after_publication)
    try:
        await event_service.start_goal_loop("Ship the fix", judge_llm=judge)
        await asyncio.wait_for(published.wait(), timeout=15)
        status = _goal_status_updates(event_service)[-1]
        assert status["status"] == "interrupted"
        assert not status["active"]
        assert judge.call_count == 0
        assert (
            sum(
                isinstance(e, MessageEvent) and e.source == "user"
                for e in conversation.state.events
            )
            == 1
        )
        pending = find_pending_ask(conversation.state.events)
        assert pending is not None
        asyncio.get_running_loop().call_soon(release.set)
        with pytest.raises(ValueError, match="pending_ask"):
            await event_service.resume_goal_loop(judge_llm=judge)
        assert event_service._run_session_pins == 0
        assert event_service._run_session_slot is None
        assert find_pending_ask(conversation.state.events) == pending

        await event_service.send_message(
            Message(role="user", content=[TextContent(text="Synthetic goal nudge")]),
            _from_goal_loop=True,
        )
        assert find_pending_ask(conversation.state.events) == pending

        if answer_in_chat:
            message = Message(role="user", content=[TextContent(text="Use the flag")])
        else:
            _, message = conversation.answer_ask(pending.ask_id, option_index=0)
        await event_service.send_message(message)
        await event_service.resume_goal_loop(judge_llm=judge)
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)
        assert find_pending_ask(conversation.state.events) is None
        assert event_service._goal_loop_outcome is not None
        assert event_service._goal_loop_outcome.status == "complete"
    finally:
        release.set()
        await event_service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", [_DONE, _NOT_DONE], ids=["pass", "correction"])
@pytest.mark.parametrize("change", ["pause", "navigate", "message"])
async def test_goal_discards_stale_judgment(event_service, tmp_path, change, verdict):
    await _start(event_service, tmp_path, "work", "resumed after user input")
    judge = _gated_judge(verdict, _DONE)
    try:
        await event_service.start_goal_loop("build x", judge_llm=judge)
        task = event_service._goal_loop_task
        await asyncio.wait_for(judge._entered.wait(), timeout=5)
        if change == "pause":
            await event_service.pause()
        elif change == "navigate":
            await event_service.navigate_to(None)
        else:
            event_service.get_conversation().send_message("Wait.")
        judge._gate.set()
        await asyncio.wait_for(task, timeout=5)

        update = _goal_status_updates(event_service)[-1]
        assert update["status"] == "interrupted"
        assert update["iteration"] == 0
        assert update["verdict"] is None
        assert event_service._goal_loop_outcome is None
        if change == "navigate":
            with pytest.raises(ValueError, match="no_resumable_goal"):
                await event_service.resume_goal_loop(judge_llm=judge)
        assert [
            event.llm_message.content
            for event in event_service.get_conversation().state.events
            if isinstance(event, MessageEvent) and event.source == "agent"
        ] == [[TextContent(text="work")]]
        if change == "message":
            await event_service.resume_goal_loop(judge_llm=judge)
            await asyncio.wait_for(event_service._goal_loop_task, timeout=15)
            assert _goal_status_updates(event_service)[-1]["attempts"] == 2
            assert [
                event.llm_message.content
                for event in event_service.get_conversation().state.events
                if isinstance(event, MessageEvent) and event.sender == "goal"
            ] == [[TextContent(text="build x")], [TextContent(text=RESUME_PROMPT)]]
    finally:
        judge._gate.set()
        await event_service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("verdict", [_DONE, _NOT_DONE], ids=["pass", "correction"])
@pytest.mark.parametrize("run", [False, True])
async def test_goal_continues_after_kept_message_during_check(
    event_service, tmp_path, verdict, run
):
    await _start(event_service, tmp_path, "draft", "updated work")
    judge = _gated_judge(verdict, _DONE)
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=judge, max_iterations=1
        )
        task = event_service._goal_loop_task
        assert task is not None
        await asyncio.wait_for(judge._entered.wait(), timeout=5)
        await event_service.send_message(
            Message(
                role="user", content=[TextContent(text="Worker updated the draft.")]
            ),
            keep_goal_loop=True,
            run=run,
        )
        judge._gate.set()
        await asyncio.wait_for(task, timeout=15)
        status = _goal_status_updates(event_service)[-1]
        assert status["status"] == "complete"
        assert status["iteration"] == status["attempts"] == 1
        assert judge.call_count == 2
        conversation = event_service.get_conversation()
        assert [
            e.llm_message.content
            for e in conversation.state.events
            if isinstance(e, MessageEvent) and e.source == "agent"
        ] == [[TextContent(text="draft")], [TextContent(text="updated work")]]
        assert [
            e.llm_message.content
            for e in conversation.state.events
            if isinstance(e, MessageEvent) and e.sender == "goal"
        ] == [[TextContent(text="build x")]]
    finally:
        judge._gate.set()
        await event_service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("navigate_first", [False, True])
async def test_kept_message_cannot_resume_a_navigated_goal_branch(
    event_service, tmp_path, navigate_first
):
    await _start(event_service, tmp_path, "draft", "unrelated work")
    judge = _gated_judge(_DONE)
    try:
        await event_service.start_goal_loop("build x", judge_llm=judge)
        task = event_service._goal_loop_task
        assert task is not None
        await asyncio.wait_for(judge._entered.wait(), timeout=5)
        if navigate_first:
            await event_service.navigate_to(None)
        await event_service.send_message(
            Message(
                role="user", content=[TextContent(text="Worker updated the draft.")]
            ),
            keep_goal_loop=True,
        )
        if not navigate_first:
            await event_service.navigate_to(None)
        judge._gate.set()
        await asyncio.wait_for(task, timeout=15)
        status = _goal_status_updates(event_service)[-1]
        assert status["status"] == "interrupted" and status["iteration"] == 0
        assert judge.call_count == 1
        with pytest.raises(ValueError, match="no_resumable_goal"):
            await event_service.resume_goal_loop(judge_llm=judge)
    finally:
        judge._gate.set()
        await event_service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("run", [False, True])
async def test_goal_continues_after_kept_message_during_agent(
    event_service, tmp_path, run
):
    await _start(event_service, tmp_path)
    agent = _gated_judge("draft", "updated work")
    event_service.get_conversation().switch_llm(agent)
    judge = _scripted(_DONE, usage_id="checker")
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=judge, max_iterations=1
        )
        task = event_service._goal_loop_task
        assert task is not None
        await asyncio.wait_for(agent._entered.wait(), timeout=5)
        await event_service.send_message(
            Message(
                role="user", content=[TextContent(text="Worker updated the draft.")]
            ),
            sender="worker",
            keep_goal_loop=True,
            run=run,
        )
        agent._gate.set()
        await asyncio.wait_for(task, timeout=15)
        status = _goal_status_updates(event_service)[-1]
        assert status["status"] == "complete"
        assert status["iteration"] == status["attempts"] == judge.call_count == 1
        assert agent.call_count == 2
    finally:
        agent._gate.set()
        await event_service.close()


@pytest.mark.asyncio
async def test_goal_accepts_kept_message_queued_during_a_tool_step(
    event_service, tmp_path
):
    GATE.started.clear()
    GATE.release.clear()
    assert isinstance(event_service.agent, Agent)
    event_service.agent.tools.append(Tool(name=_StepHoldTool.name))
    await _start(event_service, tmp_path)
    conversation = event_service.get_conversation()
    conversation.switch_llm(
        TestLLM.from_messages(
            [
                _tool_call_message(),
                Message(role="assistant", content=[TextContent(text="done")]),
            ],
            usage_id="tool-agent",
        )
    )
    judge = _scripted(_DONE, usage_id="checker")
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=judge, max_iterations=1
        )
        task = event_service._goal_loop_task
        assert task is not None
        assert await asyncio.to_thread(GATE.started.wait, 5)
        await asyncio.wait_for(
            event_service.send_message(
                Message(
                    role="user", content=[TextContent(text="Worker updated the draft.")]
                ),
                sender="worker",
                keep_goal_loop=True,
                run=True,
            ),
            timeout=2,
        )
        GATE.release.set()
        await asyncio.wait_for(task, timeout=15)
        status = _goal_status_updates(event_service)[-1]
        assert status["status"] == "complete"
        assert status["iteration"] == status["attempts"] == judge.call_count == 1
        assert any(
            isinstance(event, MessageEvent) and event.sender == "worker"
            for event in conversation.state.events
        )
    finally:
        GATE.release.set()
        await event_service.close()


@pytest.mark.asyncio
async def test_stop_goal_before_first_round_releases_capacity(event_service, tmp_path):
    await _start(event_service, tmp_path, "done", _DONE)
    event_service._run_semaphore = asyncio.Semaphore(1)
    try:
        await event_service.start_goal_loop("build x")
        assert await event_service.stop_goal_loop()
        await asyncio.wait_for(event_service._run_semaphore.acquire(), timeout=1)
        event_service._run_semaphore.release()
        stopped = _goal_status_updates(event_service)[-1]
        assert stopped["status"] == "interrupted" and stopped["attempts"] == 0
        await event_service.resume_goal_loop()
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)
        result = _goal_status_updates(event_service)[-1]
        assert result["status"] == "complete"
        assert result["goal_id"] == stopped["goal_id"]
        assert [
            event.llm_message.content
            for event in event_service.get_conversation().state.events
            if isinstance(event, MessageEvent) and event.source == "user"
        ] == [[TextContent(text="build x")]]
    finally:
        await event_service.close()


@pytest.mark.asyncio
async def test_goal_waits_for_explicit_tool_approval(event_service, tmp_path):
    event_service.agent.include_default_tools.append("ThinkTool")
    event_service.stored.confirmation_policy = AlwaysConfirm()
    await _start(event_service, tmp_path)
    conversation = event_service.get_conversation()
    conversation.switch_llm(
        TestLLM.from_messages(
            [
                Message(
                    role="assistant",
                    tool_calls=[
                        MessageToolCall(
                            id=tool_id,
                            name="think",
                            arguments='{"thought":"Check the work"}',
                            origin="completion",
                        )
                        for tool_id in ("check", "verify")
                    ],
                )
            ],
            usage_id="tool-agent",
        )
    )
    judge = _scripted(_DONE, usage_id="judge")
    try:
        await event_service.start_goal_loop("build x", judge_llm=judge)
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)
        assert _goal_status_updates(event_service)[-1]["status"] == "interrupted"
        assert (
            conversation.state.execution_status
            == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        )
        assert judge.call_count == 0
        with pytest.raises(ValueError, match="pending_approval"):
            await event_service.resume_goal_loop(judge_llm=judge)
        with pytest.raises(ValueError, match="pending_approval"):
            await event_service.start_goal_loop("build y", judge_llm=judge)
        assert [e.tool_call_id for e in conversation.state.waiting_actions()] == [
            "check",
            "verify",
        ]
    finally:
        await event_service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("user_input", [False, True])
async def test_goal_pause_before_first_run_preserves_the_prompt_and_budget(
    event_service, tmp_path, restart, user_input
):
    await _start(event_service, tmp_path, "done")
    conversation = event_service.get_conversation()
    judge = _scripted(_DONE, usage_id="judge")
    service = event_service
    try:
        session = GoalSession.prepare(conversation, "build x", judge, 1)
        session.begin(lambda: True)
        conversation.pause()
        assert session.runner is not None
        await session.runner.arun()
        session.interrupt()
        last = _goal_status_updates(service)[-1]
        assert last["phase"] == "ready"
        assert last["attempts"] == last["iteration"] == judge.call_count == 0
        if restart:
            await service.close()
            service = _reopen(event_service, tmp_path)
            await service.start()
            conversation = service.get_conversation()
            conversation.switch_llm(_scripted("done", usage_id="agent"))
        if user_input:
            await service.send_message(
                Message(role="user", content=[TextContent(text="Additional context")])
            )
        await service.resume_goal_loop(judge_llm=judge)
        assert service._goal_loop_task is not None
        await asyncio.wait_for(service._goal_loop_task, timeout=15)
        final = _goal_status_updates(service)[-1]
        assert final["status"] == "complete"
        assert final["attempts"] == final["iteration"] == judge.call_count == 1
        assert [
            e.llm_message.content
            for e in conversation.state.events
            if isinstance(e, MessageEvent) and e.sender == "goal"
        ] == [[TextContent(text="build x")]]
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True], ids=["pause", "restart"])
async def test_goal_running_attempt_is_resumable_at_cap(
    event_service, tmp_path, restart
):
    await _start(event_service, tmp_path)
    agent = _gated_judge("draft")
    conversation = event_service.get_conversation()
    conversation.switch_llm(agent)
    judge = _scripted(_DONE, usage_id="checker")
    service = event_service
    try:
        await service.start_goal_loop("build x", judge_llm=judge, max_iterations=1)
        task = service._goal_loop_task
        assert task is not None
        await asyncio.wait_for(agent._entered.wait(), timeout=5)
        if restart:
            await service.close()
            service = _reopen(event_service, tmp_path)
            await service.start()
            conversation = service.get_conversation()
        else:
            await service.pause()
            agent._gate.set()
            await asyncio.wait_for(task, timeout=15)
        last = _goal_status_updates(service)[-1]
        assert last["status"] == "interrupted"
        assert last["phase"] == "running"
        assert last["attempts"] == 1 and last["iteration"] == judge.call_count == 0
        conversation.switch_llm(_scripted("completed", usage_id="agent"))
        await service.resume_goal_loop(judge_llm=judge)
        task = service._goal_loop_task
        assert task is not None
        await asyncio.wait_for(task, timeout=15)
        final = _goal_status_updates(service)[-1]
        assert final["status"] == "complete"
        assert final["iteration"] == final["attempts"] == judge.call_count == 1
        assert [
            e.llm_message.content
            for e in conversation.state.events
            if isinstance(e, MessageEvent) and e.sender == "goal"
        ] == [[TextContent(text="build x")]]
    finally:
        agent._gate.set()
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["stop", "interrupt", "supersede"])
async def test_stopped_running_attempt_is_resumable_at_cap(
    event_service, tmp_path, operation
):
    await _start(event_service, tmp_path)
    agent = _gated_judge("draft", "after input")
    event_service.get_conversation().switch_llm(agent)
    judge = _scripted(_DONE, usage_id="checker")
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=judge, max_iterations=1
        )
        task = event_service._goal_loop_task
        assert task is not None
        await asyncio.wait_for(agent._entered.wait(), timeout=5)
        if operation == "interrupt":
            await event_service.interrupt()
        elif operation == "stop":
            assert await event_service.stop_goal_loop()
        else:
            await event_service.send_message(
                Message(role="user", content=[TextContent(text="New instruction")])
            )
        agent._gate.set()
        done, _ = await asyncio.wait({task}, timeout=5)
        assert task in done
        await event_service.wait_for_run_completion(timeout=5)
        assert agent._cancelled == (operation == "interrupt")
        last = _goal_status_updates(event_service)[-1]
        assert last["status"] == "interrupted" and last["attempts"] == 1
        assert last["iteration"] == judge.call_count == 0
        assert last["phase"] == (None if operation == "supersede" else "running")
        await event_service.resume_goal_loop(judge_llm=judge)
        await asyncio.wait_for(event_service._goal_loop_task, timeout=5)
        final = _goal_status_updates(event_service)[-1]
        assert final["attempts"] == 1 and final["goal_id"] == last["goal_id"]
        if operation == "supersede":
            assert final["status"] == "capped" and judge.call_count == 0
        else:
            assert final["status"] == "complete"
            assert final["iteration"] == agent.call_count == judge.call_count == 1
        assert [
            e.llm_message.content
            for e in event_service.get_conversation().state.events
            if isinstance(e, MessageEvent) and e.sender == "goal"
        ] == [[TextContent(text="build x")]]
    finally:
        agent._gate.set()
        await event_service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("settled", [True, False])
@pytest.mark.parametrize("restart", [True, False])
async def test_interrupt_resumes_only_settled_tool_work(
    event_service, tmp_path, settled, restart
):
    assert isinstance(event_service.agent, Agent)
    event_service.agent.tools.append(Tool(name=_StepHoldTool.name))
    await _start(event_service, tmp_path)
    conversation = event_service.get_conversation()
    agent = cast(
        _GatedJudge,
        _GatedJudge.from_messages(
            [
                _tool_call_message(),
                Message(role="assistant", content=[TextContent(text="done")]),
            ],
            usage_id="tool-agent",
        ),
    )
    conversation.switch_llm(agent)
    judge = _scripted(_DONE, usage_id="checker")
    GATE.started.clear()
    GATE.release.clear()
    agent._gate.set()
    service = event_service
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=judge, max_iterations=1
        )
        task = event_service._goal_loop_task
        assert task is not None
        assert await asyncio.to_thread(GATE.started.wait, 5)
        if settled:
            agent._gate.clear()
            agent._entered.clear()
            GATE.release.set()
            await asyncio.wait_for(agent._entered.wait(), timeout=5)
        await event_service.interrupt()
        GATE.release.set()
        await asyncio.wait_for(task, timeout=5)
        assert _goal_status_updates(event_service)[-1]["phase"] == "running"
        if not settled:
            assert any(
                isinstance(e, AgentErrorEvent) and e.cancelled
                for e in conversation.state.events
            )
        if restart:
            await event_service.close()
            service = _reopen(event_service, tmp_path)
            await service.start()
            conversation = service.get_conversation()
            conversation.switch_llm(_scripted("done", usage_id="resumed-agent"))
        if not settled:
            with pytest.raises(ValueError, match="goal_reconciliation_required"):
                await service.resume_goal_loop(judge_llm=judge)
            assert judge.call_count == 0
        else:
            agent._gate.set()
            await service.resume_goal_loop(judge_llm=judge)
            task = service._goal_loop_task
            assert task is not None
            await asyncio.wait_for(task, timeout=5)
            final = _goal_status_updates(service)[-1]
            assert final["status"] == "complete"
            assert final["iteration"] == final["attempts"] == judge.call_count == 1
            assert (
                sum(isinstance(e, ObservationEvent) for e in conversation.state.events)
                == 1
            )
        assert sum(isinstance(e, ActionEvent) for e in conversation.state.events) == 1
    finally:
        GATE.release.set()
        agent._gate.set()
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["checking", "delivering", "ready"])
async def test_restart_after_check_requires_a_durable_feedback_receipt(
    event_service, tmp_path, monkeypatch, phase
):
    await _start(event_service, tmp_path, "draft")
    conversation = event_service.get_conversation()
    judge = _scripted(_NOT_DONE, _DONE, usage_id="judge")

    def crash(*args, **kwargs):
        raise SystemExit

    try:
        session = GoalSession.prepare(conversation, "build x", judge, 2)
        session.begin(lambda: True)
        assert session.runner is not None
        session.runner.run()
        ctx = session.snapshot()
        assert ctx is not None
        decision = session.controller.evaluate(ctx, conversation=conversation)
        if phase == "delivering":
            monkeypatch.setattr(session, "_publish", crash)
            with pytest.raises(SystemExit):
                session.commit(ctx, decision, lambda: True)
        elif phase == "ready":
            session.commit(ctx, decision, lambda: True)
    finally:
        await event_service.close()

    service = _reopen(event_service, tmp_path)
    await service.start()
    try:
        status = _goal_status_updates(service)[-1]
        assert status["status"] == "interrupted" and status["phase"] == phase
        assert status["evaluation_id"] == ctx.evaluation_id
        assert status["attempts"] == 1
        if phase != "checking":
            assert status["verdict"]["missing"] == "tests"
            assert status["iteration"] == 1
        if phase == "ready":
            service.get_conversation().switch_llm(_scripted("fixed", usage_id="agent"))
            await service.resume_goal_loop(judge_llm=judge)
            assert service._goal_loop_task is not None
            await asyncio.wait_for(service._goal_loop_task, timeout=15)
            final = _goal_status_updates(service)[-1]
            assert final["status"] == "complete"
            assert final["attempts"] == final["iteration"] == judge.call_count == 2
        else:
            with pytest.raises(ValueError, match="goal_reconciliation_required"):
                await service.resume_goal_loop(judge_llm=judge)
            assert judge.call_count == 1
        assert sum(
            isinstance(e, MessageEvent) and e.sender == "goal"
            for e in service.get_conversation().state.events
        ) == (1 if phase == "checking" else 2)
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["message", "ready", "run", "running"])
async def test_goal_superseded_before_agent_start(
    event_service, tmp_path, when, monkeypatch
):
    def navigate_on_publication(event):
        if when == "message" and isinstance(event, MessageEvent):
            conversation.navigate_to(None)
        if (
            when in ("ready", "running")
            and isinstance(event, ConversationStateUpdateEvent)
            and event.key == "goal"
            and event.value.get("phase") == when
        ):
            conversation.navigate_to(None)

    monkeypatch.setattr(event_service, "_track_goal_input", navigate_on_publication)
    await _start(event_service, tmp_path, "unrelated turn")
    conversation = event_service.get_conversation()
    original_arun = conversation.arun

    async def move_branch_then_run():
        await event_service.navigate_to(None)
        await original_arun()

    if when == "run":
        conversation.arun = move_branch_then_run
    judge = _scripted(_DONE, usage_id="judge")
    try:
        await event_service.start_goal_loop("build x", judge_llm=judge)
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)
        assert _goal_status_updates(event_service)[-1]["status"] == "interrupted"
        assert _goal_status_updates(event_service)[-1]["attempts"] == 0
        assert judge.call_count == 0
        assert not any(
            isinstance(e, MessageEvent) and e.source == "agent"
            for e in conversation.state.events
        )
        with pytest.raises(ValueError, match="no_resumable_goal"):
            await event_service.resume_goal_loop(judge_llm=judge)
    finally:
        await event_service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("separate_judge", [False, True])
async def test_goal_charges_agent_and_judge_once_per_round(
    event_service, tmp_path, monkeypatch, separate_judge
):
    responses = iter(("draft", None, _NOT_DONE, "fixed", _DONE))

    async def transport(**kwargs):
        content = next(responses)
        if content is None:
            raise RuntimeError("judge unavailable")
        return create_mock_litellm_response(
            content=content,
            model=kwargs["model"],
            response_id=str(uuid4()),
            prompt_tokens=17,
            completion_tokens=5,
        )

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_acompletion", transport)
    (tmp_path / "workspace").mkdir()

    def model(usage_id):
        return LLM(
            model="gpt-4o-mini",
            api_key=SecretStr("test"),
            usage_id=usage_id,
            num_retries=0,
        )

    event_service.agent = Agent(llm=model("agent"), tools=[])
    await event_service.start()
    conversation = event_service.get_conversation()
    try:
        await event_service.start_goal_loop(
            "build x",
            judge_llm=model("judge") if separate_judge else None,
            max_iterations=2,
        )
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)
        assert _goal_status_updates(event_service)[-1]["status"] == "interrupted"
        await event_service.resume_goal_loop(
            judge_llm=model("judge") if separate_judge else None
        )
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)
        assert _goal_status_updates(event_service)[-1]["status"] == "complete"
        metrics = conversation.state.stats.get_combined_metrics()
        assert metrics.accumulated_token_usage.prompt_tokens == 4 * 17
        assert metrics.accumulated_token_usage.completion_tokens == 4 * 5
    finally:
        await event_service.close()

    service = _reopen(event_service, tmp_path)
    await service.start()
    try:
        metrics = service.get_conversation().state.stats.get_combined_metrics()
        assert metrics.accumulated_token_usage is not None
        assert metrics.accumulated_token_usage.prompt_tokens == 4 * 17
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_resume_cannot_bypass_a_blocked_objective(event_service, tmp_path):
    command = python_command(
        "import sys; sys.exit(2 if 'build x' in sys.stdin.read() else 0)"
    )
    event_service.stored.hook_config = HookConfig(
        user_prompt_submit=[HookMatcher(hooks=[HookDefinition(command=command)])]
    )
    await _start(event_service, tmp_path, "should not run")
    judge = _scripted(_DONE, usage_id="judge")
    try:
        await event_service.start_goal_loop("build x", judge_llm=judge)
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)
        await event_service.resume_goal_loop(judge_llm=judge)
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)
        assert [
            u["delivery"]
            for u in _goal_status_updates(event_service)
            if not u["active"]
        ] == [
            "blocked",
            "blocked",
        ]
        assert not any(
            isinstance(e, MessageEvent)
            for e in event_service.get_conversation().state.events
        )
        assert judge.call_count == 0
    finally:
        await event_service.close()


async def _block_correction(event_service, tmp_path):
    marker = tmp_path / "allow-goal-feedback"
    command = python_command(
        "import pathlib, sys; "
        f"allowed = pathlib.Path({str(marker)!r}).exists(); "
        "sys.exit(2 if 'Outstanding: tests' in sys.stdin.read() and not allowed else 0)"
    )
    event_service.stored.hook_config = HookConfig(
        user_prompt_submit=[HookMatcher(hooks=[HookDefinition(command=command)])]
    )
    await _start(event_service, tmp_path, "draft", "manual repair")
    judge = _scripted(_NOT_DONE, _DONE, usage_id="judge")
    await event_service.start_goal_loop("build x", judge_llm=judge, max_iterations=2)
    await asyncio.wait_for(event_service._goal_loop_task, timeout=15)
    receipts = _goal_status_updates(event_service)
    assert receipts[-1]["delivery"] == "blocked"
    return judge, receipts


@pytest.mark.asyncio
async def test_blocked_correction_requires_fresh_input_on_this_branch(
    event_service, tmp_path
):
    try:
        judge, receipts = await _block_correction(event_service, tmp_path)
        for _ in range(2):
            with pytest.raises(ValueError, match="goal_feedback_blocked"):
                await event_service.resume_goal_loop(judge_llm=judge)
        assert _goal_status_updates(event_service) == receipts
        assert judge.call_count == 1
    finally:
        await event_service.close()

    service = _reopen(event_service, tmp_path)
    await service.start()
    conversation = service.get_conversation()
    conversation.switch_llm(_scripted("fixed", usage_id="restarted-agent"))
    try:
        with conversation.state:
            conversation._on_event(
                MessageEvent(
                    source="user",
                    llm_message=Message(
                        role="user", content=[TextContent(text="Recovery")]
                    ),
                )
            )
            conversation._on_event(ConversationStateUpdateEvent(key="telemetry"))
            tip = conversation.state.leaf_event_id
        message = Message(
            role="user", content=[TextContent(text="I resolved the blocker.")]
        )
        await service.send_message(message)
        await service.navigate_to(tip)
        with pytest.raises(ValueError, match="goal_feedback_blocked"):
            await service.resume_goal_loop(judge_llm=judge)
        assert _goal_status_updates(service) == receipts
        assert judge.call_count == 1

        await service.send_message(message)
        (tmp_path / "allow-goal-feedback").touch()
        await service.resume_goal_loop(judge_llm=judge)
        assert service._goal_loop_task is not None
        await asyncio.wait_for(service._goal_loop_task, timeout=15)
        result = _goal_status_updates(service)[-1]
        assert result["status"] == "complete"
        assert result["goal_id"] == receipts[-1]["goal_id"]
        assert result["iteration"] == judge.call_count == 2
        assert [
            e.llm_message.content
            for e in conversation.state.events
            if isinstance(e, MessageEvent) and e.sender == "goal"
        ] == [
            [TextContent(text="build x")],
            [TextContent(text=FOLLOWUP_PROMPT.format(iteration=1, missing="tests"))],
        ]
    finally:
        await service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("run", [True, False])
async def test_blocked_correction_recovers_after_new_persisted_work(
    event_service, tmp_path, run
):
    try:
        judge, receipts = await _block_correction(event_service, tmp_path)
        await event_service.send_message(
            Message(role="user", content=[TextContent(text="Earlier input.")])
        )
        denied = Message(role="user", content=[TextContent(text="Outstanding: tests")])
        await event_service.send_message(denied, run=True)
        await event_service.wait_for_run_completion()
        with pytest.raises(ValueError, match="goal_feedback_blocked"):
            await event_service.resume_goal_loop(judge_llm=judge)
        assert _goal_status_updates(event_service) == receipts

        await event_service.send_message(
            Message(role="user", content=[TextContent(text="Fix the draft.")]), run=run
        )
        await event_service.wait_for_run_completion()
        (tmp_path / "allow-goal-feedback").touch()
    finally:
        await event_service.close()

    service = _reopen(event_service, tmp_path)
    await service.start()
    try:
        service.get_conversation().switch_llm(_scripted("fixed", usage_id="resumed"))
        await service.resume_goal_loop(judge_llm=judge)
        assert service._goal_loop_task is not None
        await asyncio.wait_for(service._goal_loop_task, timeout=15)
        assert _goal_status_updates(service)[-1]["status"] == "complete"
        assert judge.call_count == 2
    finally:
        await service.close()


def _append_agent_messages(service: EventService, count: int) -> None:
    conversation = service.get_conversation()
    with conversation._state:
        for i in range(count):
            conversation._on_event(
                MessageEvent(
                    source="agent",
                    llm_message=Message(
                        role="assistant", content=[TextContent(text=f"note {i}")]
                    ),
                )
            )


def _count_event_reads():
    """Count events touched through the log's index and iterator paths."""
    calls = {"n": 0}
    get_item = EventLog._get_single_item
    read_event = EventLog._read_event

    def counting_get_item(self, idx):
        calls["n"] += 1
        return get_item(self, idx)

    def counting_read_event(self, i, path):
        calls["n"] += 1
        return read_event(self, i, path)

    patches = (
        patch.object(EventLog, "_get_single_item", counting_get_item),
        patch.object(EventLog, "_read_event", counting_read_event),
    )
    return calls, patches


@pytest.mark.asyncio
@pytest.mark.parametrize("with_goal", [False, True], ids=["no-goal", "goal"])
async def test_goal_status_lookups_never_read_the_event_log(
    event_service, tmp_path, with_goal
):
    await _start(event_service, tmp_path, "noop")
    if with_goal:
        _persist_goal_status(event_service, active=True, status="running")
    _append_agent_messages(event_service, 300)
    await event_service.close()

    restarted = _reopen(event_service, tmp_path)
    await restarted.start()
    try:
        calls, (p1, p2) = _count_event_reads()
        with p1, p2:
            restarted._reconcile_stale_goal_status()
            conversation = restarted.get_conversation()
            last = conversation.state.goal
            receipt = last_goal_event(conversation)
            with conversation.state:
                assert not conversation.state._recover_goal_state()
        assert calls["n"] == 0
        if with_goal:
            assert last is not None
            assert last["status"] == "interrupted"
            assert receipt is not None and receipt.value == last
        else:
            assert last is None and receipt is None
    finally:
        await restarted.close()


def _goal_state_file(service: EventService, tmp_path):
    return tmp_path / "conversations" / service.stored.id.hex / BASE_STATE


def _strip_goal_snapshot(service: EventService, tmp_path, *, keep_status=False):
    path = _goal_state_file(service, tmp_path)
    data = json.loads(path.read_text())
    if not keep_status:
        data.pop("goal", None)
    data.pop("goal_receipt", None)
    data.pop("goal_log_cursor", None)
    path.write_text(json.dumps(data))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "keep_status", [False, True], ids=["legacy-events", "state-only"]
)
async def test_restart_adopts_a_legacy_goal_status_from_the_log_tail(
    event_service, tmp_path, keep_status
):
    await _start(event_service, tmp_path, "noop")
    _persist_goal_status(event_service, active=True, status="running")
    _append_agent_messages(event_service, 5)
    await event_service.close()
    _strip_goal_snapshot(event_service, tmp_path, keep_status=keep_status)

    restarted = _reopen(event_service, tmp_path)
    await restarted.start()
    try:
        goal = restarted.get_conversation()._state.goal
        assert goal is not None
        assert goal["status"] == "interrupted"
        assert goal["iteration"] == 1
        updates = _goal_status_updates(restarted)
        assert [u["status"] for u in updates] == ["running", "interrupted"]

        restarted.get_conversation().switch_llm(
            _scripted("resumed and finished", usage_id="agent")
        )
        await restarted.resume_goal_loop(judge_llm=_scripted(_DONE, usage_id="judge"))
        task = restarted._goal_loop_task
        assert task is not None
        await asyncio.wait_for(task, timeout=15)
        outcome = restarted._goal_loop_outcome
        assert outcome is not None
        assert outcome.status == "complete"
        assert outcome.iterations == 2
    finally:
        await restarted.close()


@pytest.mark.asyncio
async def test_legacy_goal_status_search_stays_within_the_log_tail(
    event_service, tmp_path
):
    await _start(event_service, tmp_path, "noop")
    _persist_goal_status(event_service, active=False, status="interrupted")
    _append_agent_messages(event_service, 50)
    await event_service.close()

    _strip_goal_snapshot(event_service, tmp_path)
    restarted = _reopen(event_service, tmp_path)
    counts = []
    recover = ConversationState._recover_goal_state

    def count_recovery(state):
        calls, (p1, p2) = _count_event_reads()
        with p1, p2:
            recovered = recover(state)
        counts.append(calls["n"])
        return recovered

    with (
        patch("openhands.sdk.conversation.state.LEGACY_GOAL_STATUS_SCAN_LIMIT", 20),
        patch.object(ConversationState, "_recover_goal_state", count_recovery),
    ):
        await restarted.start()
        try:
            assert 0 < counts[0] <= 40
            conversation = restarted.get_conversation()
            assert conversation.state.goal is None
            with conversation.state:
                assert not conversation.state._recover_goal_state()
            assert counts[1:] == [0]
            with pytest.raises(ValueError, match="no_resumable_goal"):
                await restarted.resume_goal_loop(
                    judge_llm=_scripted(_DONE, usage_id="judge")
                )
        finally:
            await restarted.close()


@pytest.mark.asyncio
async def test_restart_recovers_a_goal_event_after_the_saved_state(
    event_service, tmp_path
):
    await _start(event_service, tmp_path, "done")
    conversation = event_service.get_conversation()
    judge = _scripted(_DONE, usage_id="judge")
    session = GoalSession.prepare(conversation, "build x", judge, 1)
    session.begin(lambda: True)
    path = _goal_state_file(event_service, tmp_path)
    before = path.read_bytes()
    session.interrupt()
    receipt = last_goal_event(conversation)
    assert receipt is not None and receipt.value["phase"] == "ready"
    await event_service.close()
    path.write_bytes(before)

    restarted = _reopen(event_service, tmp_path)
    await restarted.start()
    try:
        conversation = restarted.get_conversation()
        assert last_goal_event(conversation) == receipt
        conversation.switch_llm(_scripted("done", usage_id="agent"))
        await restarted.resume_goal_loop(judge_llm=judge)
        task = restarted._goal_loop_task
        assert task is not None
        await asyncio.wait_for(task, timeout=15)
        status = conversation.state.goal
        assert status is not None and status["status"] == "complete"
        assert judge.call_count == 1
        assert [
            e.llm_message.content
            for e in conversation.state.events
            if isinstance(e, MessageEvent) and e.sender == "goal"
        ] == [[TextContent(text="build x")]]
    finally:
        await restarted.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", [False, True], ids=["unreadable", "missing"])
async def test_restart_cannot_resume_a_stale_goal_after_a_lost_receipt(
    event_service, tmp_path, missing
):
    await _start(event_service, tmp_path, "noop")
    _persist_goal_status(event_service, active=False, status="interrupted")
    path = _goal_state_file(event_service, tmp_path)
    before = path.read_bytes()
    _persist_goal_status(event_service, active=True, status="running")
    conversation = event_service.get_conversation()
    receipt = last_goal_event(conversation)
    assert receipt is not None
    index = conversation.state.events.get_index(receipt.id)
    event_path = path.parent / conversation.state.events._path(index)
    _append_agent_messages(event_service, 1)
    await event_service.close()
    path.write_bytes(before)
    if missing:
        event_path.unlink()
    else:
        event_path.write_text("")

    restarted = _reopen(event_service, tmp_path)
    await restarted.start()
    try:
        assert restarted.get_conversation().state.goal is None
        with pytest.raises(ValueError, match="no_resumable_goal"):
            await restarted.resume_goal_loop(
                judge_llm=_scripted(_DONE, usage_id="judge")
            )
    finally:
        await restarted.close()


@pytest.mark.asyncio
async def test_state_only_legacy_status_remains_resumable(event_service, tmp_path):
    await _start(event_service, tmp_path, "noop")
    _persist_goal_status(event_service, active=False, status="interrupted")
    _append_agent_messages(event_service, 30)
    await event_service.close()
    _strip_goal_snapshot(event_service, tmp_path, keep_status=True)

    restarted = _reopen(event_service, tmp_path)
    with patch("openhands.sdk.conversation.state.LEGACY_GOAL_STATUS_SCAN_LIMIT", 20):
        await restarted.start()
    try:
        conversation = restarted.get_conversation()
        status = conversation.state.goal
        assert status is not None and status["status"] == "interrupted"
        assert conversation.state.goal_receipt is None
        conversation.switch_llm(_scripted("done", usage_id="agent"))
        await restarted.resume_goal_loop(judge_llm=_scripted(_DONE, usage_id="judge"))
        task = restarted._goal_loop_task
        assert task is not None
        await asyncio.wait_for(task, timeout=15)
        status = conversation.state.goal
        assert status is not None and status["status"] == "complete"
    finally:
        await restarted.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("restart", [False, True], ids=["pause", "graceful-restart"])
async def test_goal_retries_interrupted_final_check(event_service, tmp_path, restart):
    await _start(event_service, tmp_path, "draft")
    judge = _gated_judge(_DONE, _DONE)
    service = event_service
    try:
        await service.start_goal_loop("build x", judge_llm=judge, max_iterations=1)
        task = service._goal_loop_task
        assert task is not None
        await asyncio.wait_for(judge._entered.wait(), timeout=5)
        checking = _goal_status_updates(service)[-1]
        if restart:
            await service.close()
            service = _reopen(event_service, tmp_path)
            await service.start()
            checker = _scripted(_DONE, usage_id="judge")
            service.get_conversation().switch_llm(
                _scripted("unexpected", usage_id="agent")
            )
        else:
            await service.pause()
            judge._gate.set()
            await asyncio.wait_for(task, timeout=15)
            checker = judge
        interrupted = _goal_status_updates(service)[-1]
        assert interrupted["status"] == "interrupted"
        assert interrupted["iteration"] == 0
        assert interrupted["evaluation_id"] == checking["evaluation_id"]
        await service.resume_goal_loop(judge_llm=checker)
        task = service._goal_loop_task
        assert task is not None
        await asyncio.wait_for(task, timeout=15)
        final = _goal_status_updates(service)[-1]
        assert final["status"] == "complete"
        assert final["iteration"] == final["attempts"] == 1
        assert final["evaluation_id"] == checking["evaluation_id"]
        assert [
            e.llm_message.content
            for e in service.get_conversation().state.events
            if isinstance(e, MessageEvent) and e.source == "agent"
        ] == [[TextContent(text="draft")]]
    finally:
        judge._gate.set()
        await service.close()


@pytest.mark.asyncio
async def test_goal_cannot_move_branches_before_begin(event_service, tmp_path):
    await _start(event_service, tmp_path, "unrelated work")
    conversation = event_service.get_conversation()
    judge = _scripted(_DONE, usage_id="judge")
    try:
        await event_service.send_message(
            Message(role="user", content=[TextContent(text="Original branch")])
        )
        session = GoalSession.prepare(conversation, "build x", judge, 1)
        source = conversation.state.leaf_event_id
        await event_service.navigate_to(None)
        await event_service.send_message(
            Message(role="user", content=[TextContent(text="Other branch")])
        )
        session.begin(lambda: True)
        receipt = last_goal_event(conversation)
        assert receipt is not None and receipt.parent_id == source
        with pytest.raises(ValueError, match="no_resumable_goal"):
            await event_service.resume_goal_loop(judge_llm=judge)
        assert judge.call_count == 0
    finally:
        await event_service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_type",
    [
        LLMTimeoutError,
        LLMNoResponseError,
        LLMServiceUnavailableError,
        LLMRateLimitError,
    ],
)
async def test_goal_retries_transient_agent_failure_before_work(
    event_service, tmp_path, error_type
):
    await _start(event_service, tmp_path)
    conversation = event_service.get_conversation()
    conversation.switch_llm(
        TestLLM.from_messages(
            [
                error_type(),
                Message(role="assistant", content=[TextContent(text="finished")]),
            ],
            usage_id="retry-agent",
        )
    )
    judge = _scripted(_DONE, usage_id="judge")
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=judge, max_iterations=1
        )
        task = event_service._goal_loop_task
        assert task is not None
        await asyncio.wait_for(task, timeout=15)
        status = _goal_status_updates(event_service)[-1]
        assert status["status"] == "interrupted" and status["phase"] == "running"
        assert status["attempts"] == 1 and status["iteration"] == judge.call_count == 0
        await event_service.resume_goal_loop(judge_llm=judge)
        task = event_service._goal_loop_task
        assert task is not None
        await asyncio.wait_for(task, timeout=15)
        final = _goal_status_updates(event_service)[-1]
        assert (
            final["status"] == "complete"
            and final["attempts"] == final["iteration"] == judge.call_count == 1
        )
    finally:
        await event_service.close()


@pytest.mark.asyncio
async def test_blocked_correction_uses_input_on_the_active_sibling(
    event_service, tmp_path
):
    try:
        judge, receipts = await _block_correction(event_service, tmp_path)
        conversation = event_service.get_conversation()
        receipt = last_goal_event(conversation)
        assert receipt is not None and receipt.parent_id is not None
        await event_service.send_message(
            Message(role="user", content=[TextContent(text="Resolved on A")])
        )
        branch_a = conversation.state.leaf_event_id
        await event_service.navigate_to(receipt.parent_id)
        await event_service.send_message(
            Message(role="user", content=[TextContent(text="Resolved on B")])
        )
        await event_service.navigate_to(branch_a)
        (tmp_path / "allow-goal-feedback").touch()
        await event_service.resume_goal_loop(judge_llm=judge)
        task = event_service._goal_loop_task
        assert task is not None
        await asyncio.wait_for(task, timeout=15)
        final = _goal_status_updates(event_service)[-1]
        assert (
            final["status"] == "complete"
            and final["goal_id"] == receipts[-1]["goal_id"]
        )
    finally:
        await event_service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["settled", "orphaned", "navigated"])
async def test_goal_restart_recovers_only_trustworthy_action_history(
    event_service, tmp_path, mode
):
    await _start(event_service, tmp_path, "done")
    conversation = event_service.get_conversation()
    judge = _scripted(_DONE, usage_id="judge")
    session = GoalSession.prepare(conversation, "build x", judge, 1)
    session.begin(lambda: True)
    with conversation.state:
        assert session._start_attempt(lambda: True)
        conversation.state.transition(
            ConversationExecutionStatus.RUNNING, "run started"
        )
    anchor = conversation.state.leaf_event_id
    path = _goal_state_file(event_service, tmp_path)
    before = path.read_bytes()
    action = ActionEvent(
        source="agent",
        thought=[],
        action=TerminalAction(command="echo done"),
        tool_name="terminal",
        tool_call_id="call_1",
        tool_call=MessageToolCall(
            id="call_1",
            name="terminal",
            arguments='{"command":"echo done"}',
            origin="completion",
        ),
        llm_response_id="response_1",
    )
    with conversation.state:
        conversation._on_event(action)
        if mode != "orphaned":
            conversation._on_event(
                ObservationEvent(
                    observation=TerminalObservation.from_text(
                        "done", command="echo done", exit_code=0
                    ),
                    action_id=action.id,
                    tool_name="terminal",
                    tool_call_id="call_1",
                )
            )
    if mode == "navigated":
        conversation.navigate_to(anchor)
        before = path.read_bytes()
    await event_service.close()
    path.write_bytes(before)
    restarted = _reopen(event_service, tmp_path)
    await restarted.start()
    try:
        conversation = restarted.get_conversation()
        branch = conversation.state.active_branch()
        assert any(e.id == action.id for e in branch) == (mode != "navigated")
        assert any(
            isinstance(e, AgentErrorEvent) and e.recovery_reason == "server_restart"
            for e in branch
        ) == (mode == "orphaned")
        if mode != "settled":
            with pytest.raises(ValueError, match="goal_reconciliation_required"):
                await restarted.resume_goal_loop(judge_llm=judge)
            assert judge.call_count == 0
        else:
            conversation.switch_llm(_scripted("done", usage_id="agent"))
            await restarted.resume_goal_loop(judge_llm=judge)
            task = restarted._goal_loop_task
            assert task is not None
            await asyncio.wait_for(task, timeout=15)
            final = _goal_status_updates(restarted)[-1]
            assert (
                final["status"] == "complete"
                and final["attempts"] == final["iteration"] == judge.call_count == 1
            )
            assert (
                sum(isinstance(e, ActionEvent) for e in conversation.state.events) == 1
            )
    finally:
        await restarted.close()


@pytest.mark.asyncio
async def test_goal_restart_recovers_ready_correction_after_saved_head(
    event_service, tmp_path
):
    await _start(event_service, tmp_path, "draft")
    conversation = event_service.get_conversation()
    judge = _scripted(_NOT_DONE, _DONE, usage_id="judge")
    session = GoalSession.prepare(conversation, "build x", judge, 2)
    session.begin(lambda: True)
    assert session.runner is not None
    session.runner.run()
    ctx = session.snapshot()
    assert ctx is not None
    path = _goal_state_file(event_service, tmp_path)
    before = path.read_bytes()
    session.commit(
        ctx, session.controller.evaluate(ctx, conversation=conversation), lambda: True
    )
    receipt = last_goal_event(conversation)
    assert receipt is not None and receipt.value["phase"] == "ready"
    await event_service.close()
    path.write_bytes(before)
    restarted = _reopen(event_service, tmp_path)
    await restarted.start()
    try:
        conversation = restarted.get_conversation()
        assert conversation.state.leaf_event_id == receipt.parent_id
        assert conversation.state.execution_status == ConversationExecutionStatus.IDLE
        conversation.switch_llm(_scripted("fixed", usage_id="agent"))
        await restarted.resume_goal_loop(judge_llm=judge)
        task = restarted._goal_loop_task
        assert task is not None
        await asyncio.wait_for(task, timeout=15)
        final = _goal_status_updates(restarted)[-1]
        assert (
            final["status"] == "complete"
            and final["attempts"] == final["iteration"] == judge.call_count == 2
        )
        assert (
            len(
                [
                    e
                    for e in conversation.state.events
                    if isinstance(e, MessageEvent) and e.sender == "goal"
                ]
            )
            == 2
        )
    finally:
        await restarted.close()
