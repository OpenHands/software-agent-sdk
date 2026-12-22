"""Tests for GoalController (the transport-agnostic /goal decision logic)."""

from contextlib import closing
from uuid import uuid4

import pytest
from pydantic import SecretStr

from openhands.sdk import Agent, LocalConversation
from openhands.sdk.conversation.goal import (
    GoalContinue,
    GoalController,
    GoalDone,
    GoalOutcome,
    run_goal,
)
from openhands.sdk.llm import LLM, Message, TextContent
from openhands.sdk.llm.fallback_strategy import FallbackStrategy
from openhands.sdk.llm.router import RouterLLM
from openhands.sdk.testing import TestLLM
from tests.conftest import create_mock_litellm_response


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
    ("objective", "max_iterations"),
    [("   ", 10), ("build x", 0)],
    ids=["empty-objective", "bad-max-iterations"],
)
def test_validates_inputs(objective, max_iterations):
    with pytest.raises(ValueError):
        GoalController(objective, _judge("{}"), max_iterations=max_iterations)


def test_judge_identity_tracks_routes_and_ignores_credentials():
    first = LLM(model="gpt-4o-mini", api_key=SecretStr("key"))
    second = LLM(model="gpt-4o", api_key=SecretStr("key"))
    router = RouterLLM(llms_for_routing={"one": first, "two": second})

    def policy(llm):
        return GoalController("work", llm).policy_id

    assert policy(router) != policy(router.with_manual_route("two"))
    assert policy(router.with_manual_route("one")) != policy(
        router.with_manual_route("two")
    )
    rotated = first.model_copy(update={"api_key": SecretStr("new")})
    assert policy(router) != policy(
        RouterLLM(llms_for_routing={"one": second, "two": first})
    )
    assert policy(router) == policy(
        RouterLLM(llms_for_routing={"one": rotated, "two": second})
    )


def test_judge_identity_preserves_inference_and_routing_options():
    base = LLM(model="openai/gpt-4o", api_key=SecretStr("key"), api_mode="chat")

    def policy(**changes):
        return GoalController("work", base.model_copy(update=changes)).policy_id

    identities = [
        policy(),
        policy(api_mode="responses"),
        policy(capability_overrides={"supports_reasoning_effort": False}),
        policy(extended_thinking_budget=1024),
        policy(litellm_extra_body={"reasoning": {"effort": "low"}}),
        policy(litellm_extra_body={"reasoning": {"effort": "high"}}),
        policy(litellm_extra_body={"provider": {"order": ["a", "b"]}}),
        policy(litellm_extra_body={"provider": {"order": ["b", "a"]}}),
        policy(fallback_strategy=FallbackStrategy(fallback_llms=["a", "b"])),
        policy(fallback_strategy=FallbackStrategy(fallback_llms=["b", "a"])),
    ]
    assert len(set(identities)) == len(identities)


def test_judge_identity_ignores_nested_credentials_and_key_order():
    def policy(token, reverse):
        body = {
            "provider": {"order": ["a"], "api_key": token},
            "reasoning": {"effort": "high", "headers": {"X-Auth": token}},
            "credentials": {"secret": SecretStr(token)},
        }
        llm = LLM(
            model="openai/gpt-4o",
            api_key=SecretStr(token),
            base_url=f"https://user:{token}@judge.example/v1?api_key={token}",
            extra_headers={"Authorization": token},
            litellm_extra_body=dict(reversed(body.items())) if reverse else body,
        )
        return GoalController("work", llm).policy_id

    assert policy("one", False) == policy("two", True)


@pytest.mark.parametrize("routed", [False, True])
@pytest.mark.parametrize("budget", [None, 0.015, 0.01])
def test_separate_judge_usage_counts_towards_budget(
    tmp_path, monkeypatch, routed, budget
):
    incomplete = '{"score":0.2,"complete":false,"missing":"retry"}'
    done = '{"score":1,"complete":true,"missing":""}'
    responses = iter(("draft", incomplete, "fixed", done))

    def transport(**kwargs):
        response = create_mock_litellm_response(
            content=next(responses),
            model=kwargs["model"],
            response_id=str(uuid4()),
            prompt_tokens=17,
            completion_tokens=5,
        )
        response._hidden_params["additional_headers"] = {
            "llm_provider-x-litellm-response-cost": "0.01"
        }
        return response

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", transport)
    llm = LLM(
        model="gpt-4o-mini", api_key=SecretStr("test"), usage_id="agent", num_retries=0
    )
    judge = LLM(
        model="gpt-4o-mini",
        api_key=SecretStr("test"),
        usage_id="checker",
        num_retries=0,
    )
    policy = RouterLLM(llms_for_routing={"one": judge}) if routed else judge
    conversation_id = uuid4()

    def session():
        return closing(
            LocalConversation(
                agent=Agent(llm=llm, tools=[]),
                workspace=tmp_path,
                visualizer=None,
                max_budget_per_run=budget,
                persistence_dir=tmp_path / "state",
                conversation_id=conversation_id,
            )
        )

    with session() as conversation:
        if budget == 0.01:
            with pytest.raises(RuntimeError, match="budget_exhausted"):
                run_goal(conversation, "task", policy, max_iterations=2)
            assert judge.metrics.accumulated_cost == 0
            return
        outcome = run_goal(conversation, "task", policy, max_iterations=2)
        assert isinstance(outcome, GoalOutcome)
        assert outcome.status == ("capped" if budget else "complete")
        count = 1 if budget else 2
        assert outcome.iterations == count
        combined = conversation.state.stats.get_combined_metrics()
        assert combined.accumulated_cost == pytest.approx(count * 0.02)
        assert combined.accumulated_token_usage is not None
        assert judge.metrics.accumulated_token_usage is not None
        assert combined.accumulated_token_usage.prompt_tokens == count * 2 * 17
        assert judge.metrics.accumulated_token_usage.prompt_tokens == count * 17
    with session() as restored:
        saved = restored.state.stats.get_combined_metrics()
        assert saved.accumulated_cost == pytest.approx(count * 0.02)
