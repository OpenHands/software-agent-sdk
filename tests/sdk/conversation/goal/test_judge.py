"""Tests for judge_goal / GoalVerdict (the goal-completion judge kernel)."""

import asyncio
from collections.abc import Callable
from contextlib import closing
from threading import Event, get_ident
from typing import cast

import pytest
from pydantic import PrivateAttr

from openhands.sdk import Agent, LocalConversation
from openhands.sdk.conversation.goal import (
    Complete,
    GoalController,
    GoalOutcome,
    GoalVerdict,
    judge_goal,
    run_goal,
)
from openhands.sdk.conversation.goal.judge import ajudge_goal
from openhands.sdk.event import MessageEvent
from openhands.sdk.llm import LLM, LLMResponse, Message, TextContent
from openhands.sdk.testing import TestLLM


def _judge(*texts: str) -> TestLLM:
    return TestLLM.from_messages(
        [Message(role="assistant", content=[TextContent(text=text)]) for text in texts],
        usage_id="judge",
    )


class _SyncOnlyJudge(LLM):
    _respond: Callable[[list[Message]], LLMResponse] = PrivateAttr()

    def completion(self, messages: list[Message], *args, **kwargs) -> LLMResponse:
        return self._respond(messages)


@pytest.fixture
def sync_only_judge(monkeypatch) -> _SyncOnlyJudge:
    async def unexpected_completion(*args, **kwargs):
        raise AssertionError("Bypassed the synchronous completion override")

    monkeypatch.setattr(LLM, "acompletion", unexpected_completion)
    return _SyncOnlyJudge(model="gpt-4o", usage_id="judge")


async def test_async_judge_preserves_sync_completion_override(sync_only_judge):
    scripted = _judge("Invalid response", '{"score": 1, "complete": true}')
    caller_thread = get_ident()

    def respond(messages):
        assert get_ident() != caller_thread
        return scripted.completion(messages)

    sync_only_judge._respond = respond
    verdict = await ajudge_goal(sync_only_judge, "build it", [], require_valid=True)

    assert verdict.complete
    assert scripted.call_count == 2


async def test_async_sync_only_judge_drains_cancelled_call(sync_only_judge):
    scripted = _judge("Invalid response", '{"score": 1, "complete": true}')
    loop = asyncio.get_running_loop()
    entered = asyncio.Event()
    release = Event()

    def respond(messages):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(timeout=5)
        return scripted.completion(messages)

    sync_only_judge._respond = respond
    task = asyncio.create_task(
        ajudge_goal(sync_only_judge, "build it", [], require_valid=True)
    )
    try:
        await asyncio.wait_for(entered.wait(), timeout=5)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)

    assert task.cancelled()
    assert scripted.call_count == 1


class _StreamGuardLLM(TestLLM):
    """TestLLM that enforces the real LLM's streaming guard.

    Lets us prove ``judge_goal`` disables streaming before calling
    ``completion()`` (plain ``TestLLM`` ignores ``stream`` entirely).
    """

    def completion(
        self,
        messages,
        tools=None,
        add_security_risk_prediction=False,
        on_token=None,
        call_context=None,
        **kwargs,
    ):
        if self.stream and on_token is None:
            raise ValueError("Streaming requires an on_token callback")
        return super().completion(
            messages,
            tools,
            add_security_risk_prediction,
            on_token,
            call_context,
            **kwargs,
        )


@pytest.mark.parametrize(
    ("response", "score", "complete", "missing"),
    [
        # exact-JSON verdict
        ('{"score": 0.9, "complete": true, "missing": ""}', 0.9, True, ""),
        # incomplete verdict surfaces the missing work
        (
            '{"score": 0.1, "complete": false, "missing": "tests not run"}',
            0.1,
            False,
            "tests not run",
        ),
        # JSON embedded in prose / a code fence is still extracted
        (
            "Here is my verdict:\n```json\n"
            '{"score": 0.4, "complete": false, "missing": "lint"}\n```',
            0.4,
            False,
            "lint",
        ),
        # unparseable -> conservative (keeps the caller working)
        ("I cannot decide.", 0.0, False, "Judge verdict could not be parsed."),
        (
            '{"score": 1.0, "complete": "false"}',
            0.0,
            False,
            "Judge verdict could not be parsed.",
        ),
        (
            '{"score":"invalid","complete":true}',
            0.0,
            False,
            "Judge verdict could not be parsed.",
        ),
        ('{"complete":true}', 0.0, True, ""),
        ('{"score":null,"complete":true}', 0.0, True, ""),
        ('{"score":0.9,"complete":true,"missing":null}', 0.9, True, ""),
        ('{"score":"0.9","complete":true}', 0.9, True, ""),
        ('{"score":1.0}', 0.0, False, "Judge verdict could not be parsed."),
        (
            '{"score":true,"complete":true}',
            0.0,
            False,
            "Judge verdict could not be parsed.",
        ),
        (
            '{"score":"NaN","complete":true}',
            0.0,
            False,
            "Judge verdict could not be parsed.",
        ),
        (
            '{"score":Infinity,"complete":true}',
            0.0,
            False,
            "Judge verdict could not be parsed.",
        ),
        (
            '{"score":1.0,"complete":true,"missing":[]}',
            0.0,
            False,
            "Judge verdict could not be parsed.",
        ),
        (
            '[{"score":1.0,"complete":true}]',
            0.0,
            False,
            "Judge verdict could not be parsed.",
        ),
        # out-of-range score is clamped into [0, 1]
        ('{"score": 1.5, "complete": true, "missing": ""}', 1.0, True, ""),
    ],
    ids=[
        "complete",
        "incomplete",
        "json-in-fence",
        "unparseable",
        "malformed-bool",
        "malformed-score",
        "missing-score",
        "null-score",
        "null-missing",
        "numeric-text-score",
        "missing-complete",
        "boolean-score",
        "nan-score",
        "infinite-score",
        "malformed-missing",
        "array-verdict",
        "clamped-score",
    ],
)
@pytest.mark.parametrize("asynchronous", [False, True])
async def test_judge_goal_parses_verdict(
    response, score, complete, missing, asynchronous
):
    llm = _judge(response)
    verdict = (
        await ajudge_goal(llm, "build it", [])
        if asynchronous
        else judge_goal(llm, "build it", [])
    )
    assert isinstance(verdict, GoalVerdict)
    assert verdict.score == score
    assert verdict.complete is complete
    assert verdict.missing == missing
    assert llm.call_count == 1


@pytest.fixture
def goal_conversation(tmp_path):
    llm = TestLLM.from_messages(
        [Message(role="assistant", content=[TextContent(text="done")])],
        usage_id="agent",
    )
    with closing(
        LocalConversation(agent=Agent(llm=llm, tools=[]), workspace=tmp_path)
    ) as conversation:
        yield conversation, llm


@pytest.mark.parametrize(
    "reply",
    [
        '{"score": 1, "complete": true, "missing": null}',
        '{"complete": true}',
        '{"score": "1.0", "complete": true}',
    ],
)
def test_goal_loop_accepts_legacy_verdict(goal_conversation, reply):
    conversation, agent_llm = goal_conversation
    judge = _judge(reply)

    outcome = run_goal(conversation, "build it", judge, max_iterations=3)

    assert isinstance(outcome, GoalOutcome)
    assert outcome.status == "complete"
    assert outcome.iterations == 1
    assert agent_llm.call_count == judge.call_count == 1


def test_goal_loop_retries_malformed_judge_without_rerunning_agent(goal_conversation):
    conversation, agent_llm = goal_conversation
    judge = _judge("Invalid response", '{"score": "1.0", "complete": true}')

    outcome = run_goal(conversation, "build it", judge, max_iterations=1)

    assert isinstance(outcome, GoalOutcome)
    assert outcome.status == "complete"
    assert outcome.iterations == 1
    assert outcome.verdict.complete
    assert agent_llm.call_count == 1
    assert judge.call_count == 2


def test_goal_loop_rejects_repeated_malformed_judge_without_feedback(goal_conversation):
    conversation, agent_llm = goal_conversation
    judge = _judge(
        "Invalid response",
        '{"score": 1, "complete": "false"}',
        '{"score": 1, "complete": true}',
    )

    with pytest.raises(ValueError, match="Judge verdict could not be parsed"):
        run_goal(conversation, "build it", judge, max_iterations=3)

    assert agent_llm.call_count == 1
    assert judge.call_count == 2
    user_messages = [
        event
        for event in conversation.state.events
        if isinstance(event, MessageEvent) and event.source == "user"
    ]
    assert len(user_messages) == 1


@pytest.mark.parametrize("recover", [False, True])
async def test_async_goal_controller_retries_malformed_judge(recover):
    reply = '{"complete": true, "missing": null}' if recover else "Still invalid"
    judge = _judge("Invalid response", reply)
    controller = GoalController("build it", judge, max_iterations=1)
    ctx = controller.goal.context(0)

    if recover:
        decision = await controller.aevaluate(ctx)
        assert isinstance(decision, Complete)
        assert decision.value.complete
    else:
        with pytest.raises(ValueError, match="Judge verdict could not be parsed"):
            await controller.aevaluate(ctx)
    assert judge.call_count == 2


def test_judge_goal_disables_streaming_on_judge_llm():
    """A stream=True judge LLM must not trip completion()'s on_token guard."""
    llm = _StreamGuardLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[
                    TextContent(text='{"score": 1.0, "complete": true, "missing": ""}')
                ],
            )
        ],
        usage_id="judge",
        stream=True,
    )
    verdict = judge_goal(llm, "build x", [])  # would raise without the fix
    assert verdict.complete


class _CapturingJudgeLLM(TestLLM):
    """TestLLM that records the messages handed to ``completion()``."""

    _captured_messages: list = PrivateAttr(default_factory=list)

    @property
    def captured_messages(self) -> list:
        return self._captured_messages

    def completion(self, messages, **kwargs):  # type: ignore[override]
        self._captured_messages = list(messages)
        return super().completion(messages, **kwargs)


def test_judge_goal_sends_system_then_user():
    """The judge request must open with a system message before the user payload."""
    llm = cast(
        _CapturingJudgeLLM,
        _CapturingJudgeLLM.from_messages(
            [
                Message(
                    role="assistant",
                    content=[
                        TextContent(
                            text='{"score": 1.0, "complete": true, "missing": ""}'
                        )
                    ],
                )
            ]
        ),
    )

    judge_goal(llm, "build it", [])

    assert [m.role for m in llm.captured_messages] == ["system", "user"]
    # Steering/format instructions live in the system message; data in the user.
    system_text = llm.captured_messages[0].content[0].text
    user_text = llm.captured_messages[1].content[0].text
    assert "STRICT JSON" in system_text
    assert '"score"' in system_text
    assert "{{" not in system_text
    assert "<objective>" in user_text
    assert "build it" in user_text
