"""Tests for GoalController (the transport-agnostic /goal decision logic)."""

import json

import pytest

from openhands.sdk.conversation.goal import (
    GoalContinue,
    GoalController,
    GoalDone,
)
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.testing import TestLLM


def _judge(*texts: str) -> TestLLM:
    """A judge LLM scripted to return one verdict per on_run_finished() call."""
    return TestLLM.from_messages(
        [Message(role="assistant", content=[TextContent(text=t)]) for t in texts]
    )


def test_start_returns_objective():
    controller = GoalController("build x", _judge("{}"))
    assert controller.start() == "build x"
    assert controller.iteration == 0


def test_continue_when_incomplete():
    controller = GoalController(
        "build x",
        _judge('{"score": 0.2, "complete": false, "missing": "tests"}'),
        max_iterations=3,
    )
    step = controller.on_run_finished([])
    assert isinstance(step, GoalContinue)
    assert "tests" in step.followup
    assert controller.iteration == 1
    # The verdict for the round just finished rides along so a driver can
    # publish per-round judge feedback, not just the terminal one.
    assert step.verdict.score == 0.2
    assert step.verdict.complete is False
    assert step.verdict.missing == "tests"


def test_done_when_complete():
    controller = GoalController(
        "build x", _judge('{"score": 1.0, "complete": true, "missing": ""}')
    )
    step = controller.on_run_finished([])
    assert isinstance(step, GoalDone)
    assert step.outcome.status == "complete"
    assert step.outcome.iterations == 1
    assert step.outcome.verdict.complete


def test_caps_at_max_iterations():
    incomplete = '{"score": 0.1, "complete": false, "missing": "still broken"}'
    controller = GoalController(
        "build x", _judge(incomplete, incomplete), max_iterations=2
    )

    assert isinstance(controller.on_run_finished([]), GoalContinue)  # round 1
    step = controller.on_run_finished([])  # round 2 -> capped
    assert isinstance(step, GoalDone)
    assert step.outcome.status == "capped"
    assert step.outcome.iterations == 2
    assert not step.outcome.verdict.complete


def test_failed_judge_call_does_not_count_a_round():
    # A judge call that raises is not a completed audit: the count must not
    # advance, or a resumed goal would overrun max_iterations.
    controller = GoalController(
        "build x",
        TestLLM.from_messages([RuntimeError("judge network error")]),
        max_iterations=1,
    )

    with pytest.raises(RuntimeError):
        controller.on_run_finished([])
    assert controller.iteration == 0


@pytest.mark.parametrize(
    ("objective", "max_iterations", "stall_rounds"),
    [("   ", 10, 3), ("build x", 0, 3), ("build x", 10, 1)],
    ids=["empty-objective", "bad-max-iterations", "bad-stall-rounds"],
)
def test_validates_inputs(objective, max_iterations, stall_rounds):
    with pytest.raises(ValueError):
        GoalController(
            objective,
            _judge("{}"),
            max_iterations=max_iterations,
            stall_rounds=stall_rounds,
        )


def _verdict(*items: str, score: float = 0.2) -> str:
    return json.dumps({"score": score, "complete": False, "outstanding": list(items)})


def _run(controller: GoalController, rounds: int) -> list:
    return [controller.on_run_finished([]) for _ in range(rounds)]


def test_stalls_when_outstanding_set_repeats():
    # Same findings three rounds running (whitespace, case, order and trailing
    # punctuation aside): stop as stalled rather than looping to the cap.
    controller = GoalController(
        "build x",
        _judge(
            _verdict("tests fail", "no README"),
            _verdict("No README.", "Tests  fail"),
            _verdict("tests fail", "no readme"),
        ),
    )
    first, second, third = _run(controller, 3)
    assert isinstance(first, GoalContinue)
    assert isinstance(second, GoalContinue)
    assert isinstance(third, GoalDone)
    assert third.outcome.status == "stalled"
    assert third.outcome.iterations == 3
    assert third.outcome.verdict.outstanding == ["tests fail", "no readme"]


@pytest.mark.parametrize(
    ("verdicts", "stall_rounds"),
    [
        # the outstanding set changes every round
        ((_verdict("a", "b"), _verdict("b"), _verdict("b", "c"), _verdict("c")), 3),
        # same set, but the score keeps rising: the agent is making progress
        (tuple(_verdict("a", score=s) for s in (0.2, 0.4, 0.6, 0.8)), 3),
        # repeated parse failures are a judge problem, not an agent stall
        (("not json",) * 4, 3),
        # the same set every round, with detection turned off
        ((_verdict("a"),) * 4, None),
    ],
    ids=["findings-change", "score-rises", "unparseable", "disabled"],
)
def test_no_stall_while_progressing(verdicts, stall_rounds):
    controller = GoalController(
        "build x", _judge(*verdicts), max_iterations=4, stall_rounds=stall_rounds
    )
    steps = _run(controller, 4)
    assert all(isinstance(s, GoalContinue) for s in steps[:3])
    assert isinstance(steps[3], GoalDone)
    assert steps[3].outcome.status == "capped"


def test_followup_lists_outstanding_items():
    controller = GoalController("build x", _judge(_verdict("tests fail", "no README")))
    step = controller.on_run_finished([])
    assert isinstance(step, GoalContinue)
    assert "\n- tests fail\n- no README" in step.followup
