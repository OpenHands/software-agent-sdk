"""Tests for the /goal driver loop in EventService (the agent-server side).

These drive a real EventService + LocalConversation with a scripted TestLLM
agent (each run finishes on a content-only reply) and a separate scripted judge.
"""

import asyncio
import json
from threading import Event
from typing import cast
from unittest.mock import MagicMock, patch
from uuid import uuid4

import pytest
from pydantic import PrivateAttr, SecretStr

from openhands.agent_server.event_service import EventService
from openhands.agent_server.models import StoredConversation
from openhands.sdk.agent import Agent
from openhands.sdk.conversation.event_store import EventLog
from openhands.sdk.conversation.goal import GoalAsked, GoalController
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import MessageEvent
from openhands.sdk.event.conversation_state import ConversationStateUpdateEvent
from openhands.sdk.event.user_input import find_pending_user_input
from openhands.sdk.llm import LLM, Message, MessageToolCall, TextContent
from openhands.sdk.security.confirmation_policy import AlwaysConfirm, NeverConfirm
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import Tool
from openhands.sdk.user_input import UserInputAnswer
from openhands.sdk.workspace import LocalWorkspace
from openhands.tools.ask_user import AskUserTool
from tests.sdk.conversation.confirmation_batch import think_batch_message
from tests.tools.ask_user.test_ask_user import QUESTION


def _scripted(*texts: str, usage_id: str) -> TestLLM:
    return TestLLM.from_messages(
        [Message(role="assistant", content=[TextContent(text=t)]) for t in texts],
        usage_id=usage_id,
    )


class _GatedLLM(TestLLM):
    """Judge LLM that blocks until released, signalling when it has entered.

    Lets a test deterministically catch the goal loop mid-audit (no run in
    flight) and stop it.
    """

    _gate: Event = PrivateAttr(default_factory=Event)
    _entered: Event = PrivateAttr(default_factory=Event)

    def completion(
        self,
        messages,
        tools=None,
        add_security_risk_prediction=False,
        on_token=None,
        call_context=None,
        **kwargs,
    ):
        self._entered.set()
        self._gate.wait(timeout=10)
        return super().completion(
            messages,
            tools,
            add_security_risk_prediction,
            on_token,
            call_context,
            **kwargs,
        )


class _GatedJudge(TestLLM):
    """Judge LLM that blocks on its first call, to catch the inter-round gap.

    Between rounds the goal loop has no run in flight while it awaits the judge,
    which is exactly where a competing request could claim a freshly-released
    permit if the loop did not keep its own for its whole lifetime.
    """

    _gate: Event = PrivateAttr(default_factory=Event)
    _entered: Event = PrivateAttr(default_factory=Event)
    _calls: int = PrivateAttr(default=0)

    def completion(
        self,
        messages,
        tools=None,
        add_security_risk_prediction=False,
        on_token=None,
        call_context=None,
        **kwargs,
    ):
        self._calls += 1
        if self._calls == 1:
            self._entered.set()
            self._gate.wait(timeout=10)
        return super().completion(
            messages,
            tools,
            add_security_risk_prediction,
            on_token,
            call_context,
            **kwargs,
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
async def test_goal_requires_confirmation_off_for_start_and_resume(
    event_service, tmp_path
):
    assert isinstance(event_service.agent, Agent)
    event_service.agent.include_default_tools.append("ThinkTool")
    await _start(event_service, tmp_path)
    conversation = event_service.get_conversation()
    conversation.switch_llm(
        TestLLM.from_messages([think_batch_message()], usage_id="confirmation-agent")
    )
    judge = _scripted(_DONE, usage_id="judge")
    try:
        with conversation._state:
            conversation._state.goal = {
                "active": False,
                "status": "interrupted",
                "iteration": 0,
                "max_iterations": 5,
                "objective": "build x",
                "verdict": None,
            }
        await event_service.set_confirmation_policy(AlwaysConfirm())
        with pytest.raises(ValueError, match="Turn off confirmation"):
            await event_service.start_goal_loop("build x", judge_llm=judge)
        with pytest.raises(ValueError, match="Turn off confirmation"):
            await event_service.resume_goal_loop(judge_llm=judge)

        await event_service.send_message(
            Message(role="user", content=[TextContent(text="Ordinary prompt")]),
            run=True,
        )
        assert await event_service.wait_for_run_completion(timeout=10) == (
            ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        )
        pending = conversation._state.waiting_actions()
        assert len(pending) == 2
        await event_service.set_confirmation_policy(NeverConfirm())
        before = list(conversation.state.events)
        with pytest.raises(ValueError, match="Resolve pending tool approvals"):
            await event_service.start_goal_loop("build x", judge_llm=judge)
        with pytest.raises(ValueError, match="Resolve pending tool approvals"):
            await event_service.resume_goal_loop(judge_llm=judge)
        assert list(conversation.state.events) == before
        assert conversation._state.waiting_actions() == pending
        assert judge.call_count == 0
        assert event_service._goal_loop_task is None

        with conversation._state:
            conversation._state.transition(ConversationExecutionStatus.PAUSED, "test")
            conversation._on_event(
                MessageEvent(
                    source="agent",
                    llm_message=Message(
                        role="assistant", content=[TextContent(text="Later")]
                    ),
                ),
            )
            assert conversation._state.waiting_actions() == []
        before = list(conversation.state.events)
        with pytest.raises(ValueError, match="Resolve pending tool calls"):
            await event_service.start_goal_loop("build x", judge_llm=judge)
        with pytest.raises(ValueError, match="Resolve pending tool calls"):
            await event_service.resume_goal_loop(judge_llm=judge)
        assert list(conversation.state.events) == before
        assert judge.call_count == 0
    finally:
        await event_service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("verdict", "limit", "expected"),
    [(_DONE, 2, "complete"), (_NOT_DONE, 1, "capped"), (_NOT_DONE, 2, "interrupted")],
)
async def test_confirmation_during_judge_blocks_only_followups(
    event_service, tmp_path, verdict, limit, expected
):
    await _start(event_service, tmp_path, "done")
    judge = cast(
        _GatedLLM,
        _GatedLLM.from_messages(
            [Message(role="assistant", content=[TextContent(text=verdict)])],
            usage_id="judge",
        ),
    )
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=judge, max_iterations=limit
        )
        task = event_service._goal_loop_task
        assert await asyncio.to_thread(judge._entered.wait, 5)
        await event_service.set_confirmation_policy(AlwaysConfirm())
        judge._gate.set()
        await asyncio.wait_for(task, timeout=15)
        assert _goal_status_updates(event_service)[-1]["status"] == expected
        outcome = event_service._goal_loop_outcome
        if expected == "interrupted":
            assert outcome is None
        else:
            assert outcome is not None and outcome.status == expected
        messages = [
            e
            for e in event_service.get_conversation().state.events
            if isinstance(e, MessageEvent) and e.source == "user"
        ]
        assert len(messages) == 1
        assert judge.call_count == 1
    finally:
        judge._gate.set()
        await event_service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("verdict", "expected"), [(_DONE, "complete"), (_NOT_DONE, "capped")]
)
async def test_stop_does_not_overwrite_a_terminal_judgment(
    event_service, tmp_path, monkeypatch, verdict, expected
):
    await _start(event_service, tmp_path, "done")
    saved = asyncio.Event()
    release = asyncio.Event()
    run_state_op = event_service.run_state_op

    async def hold_terminal_update(fn, *args):
        result = await run_state_op(fn, *args)
        if asyncio.current_task() is event_service._goal_loop_task:
            updates = _goal_status_updates(event_service)
            if updates and updates[-1]["status"] == expected:
                saved.set()
                await release.wait()
        return result

    monkeypatch.setattr(event_service, "run_state_op", hold_terminal_update)
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=_scripted(verdict, usage_id="judge"), max_iterations=1
        )
        task = event_service._goal_loop_task
        await asyncio.wait_for(saved.wait(), 5)
        await event_service.stop_goal_loop(wait=False)
        release.set()
        await asyncio.wait_for(task, 5)
        assert _goal_status_updates(event_service)[-1]["status"] == expected
        assert event_service._goal_loop_outcome.status == expected
    finally:
        release.set()
        await event_service.close()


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
        kickoff = next(u for u in updates if u["iteration"] == 0)
        assert kickoff["verdict"] is None
        # The mid-loop "running" update for round 1 carries the round's verdict.
        round_one = next(
            u for u in updates if u["status"] == "running" and u["iteration"] == 1
        )
        assert round_one["verdict"] is not None
        assert round_one["verdict"]["score"] == 0.2
        assert round_one["verdict"]["missing"] == "tests"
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
        task = asyncio.create_task(asyncio.sleep(30))
        event_service._goal_loop_task = task
        await event_service.send_message(
            Message(role="user", content=[TextContent(text="hello")]), run=False
        )
        assert task.cancelled()
        assert event_service._goal_loop_task is None
    finally:
        await event_service.close()


@pytest.mark.asyncio
async def test_stop_running_goal_loop_emits_interrupted(event_service, tmp_path):
    await _start(event_service, tmp_path, "did the work")
    judge = cast(
        _GatedLLM,
        _GatedLLM.from_messages(
            [
                Message(
                    role="assistant",
                    content=[TextContent(text='{"score": 0.2, "complete": false}')],
                )
            ],
            usage_id="judge",
        ),
    )
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=judge, max_iterations=5
        )
        # Wait until the judge is blocked: the goal is mid-audit, no run in flight.
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, judge._entered.wait, 5.0)

        assert await event_service.stop_goal_loop() is True
        updates = _goal_status_updates(event_service)
        assert updates[-1]["status"] == "interrupted"
        assert updates[-1]["active"] is False
        # The audit was abandoned, so the round is not counted as completed.
        assert updates[-1]["iteration"] == 0
    finally:
        judge._gate.set()  # release the orphaned judge thread for cleanup
        await event_service.close()


@pytest.mark.asyncio
async def test_resume_from_interrupted_status(event_service, tmp_path):
    await _start(event_service, tmp_path, "resumed and finished")
    # Simulate a goal loop that was interrupted at round 1 of 5.
    conversation = event_service.get_conversation()
    with conversation._state:
        conversation._state.goal = {
            "active": False,
            "status": "interrupted",
            "iteration": 1,
            "max_iterations": 5,
            "objective": "build x",
            "verdict": None,
        }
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
    # The only round's judge call fails -> interrupted at 0 of 1 (the failed
    # audit is not a completed round); the resume re-runs that round and caps
    # at 1 of 1, never above max_iterations.
    await _start(event_service, tmp_path, "did the work", "tried again")
    failing_judge = TestLLM.from_messages(
        [RuntimeError("judge network error")], usage_id="judge"
    )
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=failing_judge, max_iterations=1
        )
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)
        updates = _goal_status_updates(event_service)
        assert updates[-1]["status"] == "interrupted"
        assert updates[-1]["iteration"] == 0

        await event_service.resume_goal_loop(
            judge_llm=_scripted(_NOT_DONE, usage_id="judge")
        )
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)

        updates = _goal_status_updates(event_service)
        assert updates[-1]["status"] == "capped"
        assert updates[-1]["iteration"] == 1
        assert all(u["iteration"] <= u["max_iterations"] for u in updates)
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
    # An interrupted status already at (or past) the cap -- persisted by an
    # older server that counted the failed audit, or resumed with a lower
    # max_iterations -- resumes into one final round, not past the cap.
    await _start(event_service, tmp_path, "resumed")
    conversation = event_service.get_conversation()
    with conversation._state:
        conversation._state.goal = {
            "active": False,
            "status": "interrupted",
            "iteration": stored_iteration,
            "max_iterations": stored_max,
            "objective": "build x",
            "verdict": None,
        }
    try:
        await event_service.resume_goal_loop(
            judge_llm=_scripted(_NOT_DONE, usage_id="judge"),
            max_iterations=override_max,
        )
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)

        updates = _goal_status_updates(event_service)[1:]  # skip the stored one
        assert updates[-1]["status"] == "capped"
        assert updates[-1]["iteration"] == final_iteration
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
        conversation._state.goal = {
            "active": False,
            "status": "complete",
            "iteration": 2,
            "max_iterations": 5,
            "objective": "build x",
            "verdict": None,
        }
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
async def test_goal_loop_continues_past_stuck_run(event_service, tmp_path):
    # A run that ends in STUCK (the stuck-detector heuristic firing during
    # legitimate iteration) must NOT halt the goal loop as "interrupted". The
    # judge is the authoritative completion signal; the loop should proceed to
    # audit and re-prompt, keeping the "work until finished" contract. Contrast
    # with ERROR/PAUSED above, which are real stop signals.
    await _start(event_service, tmp_path, "turn 1", "turn 2")
    conversation = event_service.get_conversation()

    original_arun = conversation.arun

    async def _arun_first_stuck():
        # First run ends STUCK (simulates the stuck detector tripping mid-run).
        if not getattr(conversation, "_test_stuck_fired", False):
            conversation._test_stuck_fired = True
            with conversation._state:
                conversation._state.execution_status = ConversationExecutionStatus.STUCK
            return
        await original_arun()

    conversation.arun = _arun_first_stuck

    judge = _scripted(_NOT_DONE, _DONE, usage_id="judge")
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=judge, max_iterations=5
        )
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)

        updates = _goal_status_updates(event_service)
        # The loop must NOT have recorded a terminal "interrupted"; the STUCK
        # round was treated as a normal continue and the judge later completed.
        assert updates[-1]["status"] == "complete"
        assert updates[-1]["active"] is False
        outcome = event_service._goal_loop_outcome
        assert outcome is not None
        assert outcome.status == "complete"
        assert outcome.iterations == 2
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
        conversation._state.goal = {
            "active": False,
            "status": "interrupted",
            "iteration": 1,
            "max_iterations": 5,
            "objective": "build x",
            "verdict": None,
        }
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
    judge = cast(
        _GatedJudge,
        _GatedJudge.from_messages(
            [
                Message(role="assistant", content=[TextContent(text=_NOT_DONE)]),
                Message(role="assistant", content=[TextContent(text=_DONE)]),
            ],
            usage_id="judge",
        ),
    )
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=judge, max_iterations=5
        )
        loop = asyncio.get_running_loop()
        # Mid-audit: the first round finished and no run is in flight, but the
        # loop must still hold capacity for the round it is about to start.
        await loop.run_in_executor(None, judge._entered.wait, 5.0)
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
        judge._gate.set()  # release the judge thread if still blocked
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
@pytest.mark.parametrize("verdict", [_DONE, _NOT_DONE])
@pytest.mark.parametrize("activity", ["navigate", "pause", "interrupt", "reaction"])
async def test_goal_activity_during_judgment(
    event_service, tmp_path, activity, verdict
):
    await _start(event_service, tmp_path, "done", "revised")
    judge = cast(
        _GatedLLM,
        _GatedLLM.from_messages(
            [
                Message(role="assistant", content=[TextContent(text=text)])
                for text in (verdict, _DONE)
            ],
            usage_id="judge",
        ),
    )
    try:
        await event_service.start_goal_loop("build x", judge_llm=judge)
        task = event_service._goal_loop_task
        assert await asyncio.to_thread(judge._entered.wait, 5)
        conversation = event_service.get_conversation()
        if activity == "navigate":
            await event_service.navigate_to(conversation.state.active_branch()[0].id)
        elif activity == "pause":
            await event_service.pause()
        elif activity == "interrupt":
            await event_service.interrupt()
        else:
            await asyncio.to_thread(conversation.react, "heart")
        judge._gate.set()
        await asyncio.wait_for(asyncio.wait({task}), timeout=15)
        status = _goal_status_updates(event_service)[-1]["status"]
        if activity == "reaction":
            assert status == "complete"
            assert judge.call_count == (1 if verdict == _DONE else 2)
        else:
            assert status == "interrupted"
            assert event_service._goal_loop_outcome is None
            assert judge.call_count <= 1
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
    finally:
        judge._gate.set()
        await event_service.close()


@pytest.mark.asyncio
async def test_goal_cancelled_before_first_tick_returns_capacity(
    event_service, tmp_path
):
    await _start(event_service, tmp_path, "done")
    event_service._run_semaphore = asyncio.Semaphore(1)
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=_scripted(_DONE, usage_id="judge")
        )
        await event_service.stop_goal_loop()
        assert event_service._goal_loop_task is None
        assert event_service._run_session_pins == 0
        assert not event_service._run_semaphore.locked()
    finally:
        await event_service.close()


@pytest.mark.asyncio
async def test_graceful_restart_marks_active_goal_interrupted(event_service, tmp_path):
    await _start(event_service, tmp_path, "did the work")
    judge = cast(
        _GatedLLM,
        _GatedLLM.from_messages(
            [
                Message(
                    role="assistant",
                    content=[TextContent(text='{"score": 0.2, "complete": false}')],
                )
            ],
            usage_id="judge",
        ),
    )
    try:
        await event_service.start_goal_loop(
            "build x", judge_llm=judge, max_iterations=5
        )
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, judge._entered.wait, 5.0)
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
        replacement = TestLLM.from_messages(
            [
                Message(role="assistant", content=[TextContent(text=text)])
                for text in ("verified", _DONE)
            ],
            model="replacement-model",
            usage_id="agent",
        )
        restarted.get_conversation().switch_llm(replacement)
        await restarted.resume_goal_loop()
        assert restarted._goal_loop_task is not None
        await asyncio.wait_for(restarted._goal_loop_task, timeout=15)
        assert _goal_status_updates(restarted)[-1]["status"] == "complete"
        assert replacement.call_count == 2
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
async def test_goal_loop_stops_on_a_question_for_the_user(event_service, tmp_path):
    # The agent asked the user (ask_user): no followup may land over the
    # question, so the loop stops, resumable, without judging the round.
    await _start(event_service, tmp_path, "turn 1")
    judge = _scripted(_NOT_DONE, usage_id="judge")
    try:
        with patch.object(
            GoalController,
            "on_run_finished",
            return_value=GoalAsked(ask_id="ask-1", question="Postgres or SQLite?"),
        ):
            await event_service.start_goal_loop(
                "build x", judge_llm=judge, max_iterations=5
            )
            await asyncio.wait_for(event_service._goal_loop_task, timeout=15)

        updates = _goal_status_updates(event_service)
        assert updates[-1]["status"] == "interrupted"
        assert updates[-1]["active"] is False
        user_messages = [
            e
            for e in event_service.get_conversation()._state.events
            if isinstance(e, MessageEvent) and e.source == "user"
        ]
        assert len(user_messages) == 1  # only the objective
    finally:
        await event_service.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("answer_in_chat", [False, True], ids=["card", "chat"])
async def test_goal_resume_waits_for_a_real_answer(
    event_service, tmp_path, answer_in_chat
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
    try:
        await event_service.start_goal_loop("Ship the fix", judge_llm=judge)
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)
        pending = find_pending_user_input(conversation.state.events)
        assert pending is not None
        with pytest.raises(ValueError, match="pending_ask"):
            await event_service.resume_goal_loop(judge_llm=judge)
        assert find_pending_user_input(conversation.state.events) == pending

        await event_service.send_message(
            Message(role="user", content=[TextContent(text="Synthetic goal nudge")]),
            _from_goal_loop=True,
        )
        assert find_pending_user_input(conversation.state.events) == pending

        if answer_in_chat:
            message = Message(role="user", content=[TextContent(text="Use the flag")])
        else:
            assert pending.choice is not None
            first = pending.choice.options[0].const
            _, message = conversation.answer_user_input(
                pending.request_id,
                UserInputAnswer(action="accept", content={"choice": first}),
            )
        await event_service.send_message(message)
        await event_service.resume_goal_loop(judge_llm=judge)
        await asyncio.wait_for(event_service._goal_loop_task, timeout=15)
        assert find_pending_user_input(conversation.state.events) is None
        assert event_service._goal_loop_outcome is not None
        assert event_service._goal_loop_outcome.status == "complete"
    finally:
        await event_service.close()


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
    # The goal status lives on the conversation state, so the start-up check
    # and resume read no events, however long the log is. Before, a
    # conversation that never ran a goal loop had its whole log read back on
    # every start.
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
            last = restarted._last_goal_loop_status()
        assert calls["n"] == 0
        if with_goal:
            assert last is not None
            assert last["status"] == "interrupted"
        else:
            assert last is None
    finally:
        await restarted.close()


def _persist_legacy_goal_status(service: EventService, **value) -> None:
    """Write a goal status the way servers did before ConversationState.goal."""
    conversation = service.get_conversation()
    with conversation._state:
        conversation._on_event(
            ConversationStateUpdateEvent(
                key="goal",
                value={
                    "iteration": 1,
                    "max_iterations": 5,
                    "objective": "build x",
                    "verdict": None,
                    **value,
                },
            )
        )


@pytest.mark.asyncio
async def test_restart_adopts_a_legacy_goal_status_from_the_log_tail(
    event_service, tmp_path
):
    await _start(event_service, tmp_path, "noop")
    _persist_legacy_goal_status(event_service, active=True, status="running")
    _append_agent_messages(event_service, 5)
    assert event_service.get_conversation()._state.goal is None
    await event_service.close()

    restarted = _reopen(event_service, tmp_path)
    await restarted.start()
    try:
        goal = restarted.get_conversation()._state.goal
        assert goal is not None
        assert goal["status"] == "interrupted"
        assert goal["iteration"] == 1
        # The adopted copy is not re-published; only the interrupted mark is.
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
    _persist_legacy_goal_status(event_service, active=False, status="interrupted")
    _append_agent_messages(event_service, 50)
    await event_service.close()

    restarted = _reopen(event_service, tmp_path)
    with patch(
        "openhands.agent_server.event_service.LEGACY_GOAL_STATUS_SCAN_LIMIT", 20
    ):
        await restarted.start()
        try:
            conversation = restarted.get_conversation()
            # Older than the window: not found, so nothing to resume.
            assert conversation._state.goal is None
            calls, (p1, p2) = _count_event_reads()
            with p1, p2:
                restarted._adopt_legacy_goal_status()
            assert 0 < calls["n"] <= 20
            with pytest.raises(ValueError, match="no_resumable_goal"):
                await restarted.resume_goal_loop(
                    judge_llm=_scripted(_DONE, usage_id="judge")
                )
        finally:
            await restarted.close()
