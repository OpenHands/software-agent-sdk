from unittest.mock import Mock, call

import pytest

from openhands.sdk.conversation.goal import (
    Complete,
    Continue,
    GoalContext,
    Stop,
    run_goal_loop,
)


@pytest.mark.parametrize("final", [Complete(value="v3"), Continue("retry")])
def test_final_inspection_does_not_buy_another_attempt(final):
    run = Mock(side_effect=["v1", "v2", "v3"])
    deliver = Mock(return_value="delivered")
    checks = []

    def evaluate(ctx: GoalContext):
        checks.append((ctx.round, ctx.attempt, ctx.remaining_followups))
        if ctx.round == 3:
            return final
        return Continue(f"Fix {ctx.attempt}.\nReturn JSON only.\n")

    result = run_goal_loop(
        "write report", run=run, evaluate=evaluate, deliver=deliver, max_followups=2
    )
    assert checks == [(1, "v1", 2), (2, "v2", 1), (3, "v3", 0)]
    assert deliver.call_args_list == [
        call("Fix v1.\nReturn JSON only.\n"),
        call("Fix v2.\nReturn JSON only.\n"),
    ]
    assert (result.iterations, result.followups) == (3, 2)
    assert result.records[-1].decision == final
    assert result.records[-1].delivery is None
    if isinstance(final, Complete):
        assert (result.status, result.value) == ("complete", "v3")
    else:
        assert result.status == "capped"


def test_stop_retains_work_without_declaring_success():
    deliver = Mock()
    result = run_goal_loop(
        "write report",
        run=lambda: "draft",
        evaluate=lambda ctx: Stop("review", value=ctx.attempt),
        deliver=deliver,
        max_followups=2,
    )
    assert result.status == "stopped"
    assert result.reason == "review"
    assert result.value == "draft"
    deliver.assert_not_called()


@pytest.mark.parametrize("delivery", ["blocked", "superseded"])
def test_failed_delivery_does_not_rejudge(delivery):
    run = Mock()
    evaluate = Mock(return_value=Continue("retry"))
    result = run_goal_loop(
        "write report",
        run=run,
        evaluate=evaluate,
        deliver=lambda _: delivery,
        max_followups=2,
    )
    run.assert_called_once()
    evaluate.assert_called_once()
    assert result.status == "interrupted"
    assert result.records[0].delivery == delivery
    assert result.followups == 0


@pytest.mark.parametrize("check", [True, TimeoutError()])
def test_evaluator_failure_is_never_completion(check):
    deliver = Mock()
    result = run_goal_loop(
        "write report",
        run=Mock(),
        evaluate=Mock(side_effect=[check]),
        deliver=deliver,
        max_followups=1,
    )
    assert result.status == "error"
    assert isinstance(result.error, Exception)
    if isinstance(check, TimeoutError):
        assert result.error is check
    deliver.assert_not_called()


@pytest.mark.parametrize("budget", [0, 1])
def test_budget_checked_before_work_and_after_inspection(budget):
    run = Mock()
    evaluate = Mock(return_value=Continue("retry"))
    deliver = Mock()
    result = run_goal_loop(
        "write report",
        run=run,
        evaluate=evaluate,
        deliver=deliver,
        max_followups=2,
        can_run=lambda: evaluate.call_count < budget,
    )
    assert run.call_count == evaluate.call_count == budget
    assert result.status == "capped"
    deliver.assert_not_called()


def test_evaluation_ids_are_stable_per_goal_and_attempt():
    def ids(goal_id):
        seen = []

        def evaluate(ctx: GoalContext):
            seen.append(ctx.evaluation_id)
            return Continue("retry")

        run_goal_loop(
            "write report",
            run=lambda: "draft",
            evaluate=evaluate,
            deliver=lambda _: "delivered",
            max_followups=1,
            goal_id=goal_id,
        )
        return seen

    first = ids("a")
    assert len(set(first)) == 2
    assert ids("a") == first
    assert set(first).isdisjoint(ids("b"))
