import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from openhands.sdk.agent import Agent
from openhands.sdk.conversation import LocalConversation
from openhands.sdk.conversation.goal import (
    Complete,
    Continue,
    GoalContext,
    GoalResult,
    deliver_goal_message,
    run_goal,
    run_goal_loop,
)
from openhands.sdk.conversation.types import GOAL_LOOP_SENDER
from openhands.sdk.event import (
    ActionEvent,
    Event,
    HookExecutionEvent,
    MessageEvent,
    ObservationEvent,
)
from openhands.sdk.hooks import HookConfig
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.llm.exceptions import (
    FunctionCallValidationError,
    LLMContentPolicyViolationError,
)
from openhands.sdk.testing import TestLLM
from tests.command_utils import python_command
from tests.sdk.conversation.confirmation_batch import (
    finish_call,
    park_batch,
    think_call,
)


def _conversation(
    tmp_path, *turns: Message | Exception, **kwargs
) -> closing[LocalConversation]:
    return closing(
        LocalConversation(
            agent=Agent(
                llm=TestLLM.from_messages(list(turns)),
                tools=[],
                include_default_tools=["FinishTool", "ThinkTool"],
            ),
            workspace=tmp_path,
            visualizer=None,
            **kwargs,
        )
    )


def _text(text: str) -> Message:
    return Message(role="assistant", content=[TextContent(text=text)])


def _batch(*calls: ActionEvent) -> Message:
    return Message(
        role="assistant", content=[], tool_calls=[e.tool_call for e in calls]
    )


def _hook(name: str, script: str) -> HookConfig:
    command = {"command": python_command(script), "timeout": 1}
    return HookConfig.from_dict({"hooks": {name: [{"hooks": [command]}]}})


@pytest.mark.parametrize("asynchronous", [False, True])
def test_checkpoint_yields_once_after_full_tool_batch(tmp_path, asynchronous):
    def checkpoint(event: Event) -> None:
        if isinstance(event, ActionEvent):
            conversation.request_goal_checkpoint()

    def run() -> None:
        if asynchronous:
            asyncio.run(conversation.arun())
        else:
            conversation.run()

    boundaries: list[tuple[str, int]] = []

    def evaluate(ctx: GoalContext):
        observations = sum(isinstance(e, ObservationEvent) for e in ctx.events)
        boundaries.append((ctx.boundary, observations))
        return Continue("finish now") if ctx.round == 1 else Complete()

    first = _batch(think_call("a"), think_call("b"))
    with _conversation(
        tmp_path, first, _text("done"), callbacks=[checkpoint]
    ) as conversation:
        result = run_goal(
            conversation, "go", evaluate=evaluate, max_followups=1, run=run
        )
        assert isinstance(result, GoalResult)
        assert result.status == "complete"
        assert boundaries == [("checkpoint", 2), ("finished", 2)]


def test_recheck_server_cancellation_after_prompt_hook(tmp_path):
    cancelled = False

    def cancel(event: Event) -> None:
        nonlocal cancelled
        if isinstance(event, HookExecutionEvent):
            cancelled = True

    hook = _hook("UserPromptSubmit", "print('{}')")
    with _conversation(
        tmp_path, _text("unused"), hook_config=hook, callbacks=[cancel]
    ) as conversation:
        receipt = conversation._send_goal_message(
            "task", is_current=lambda: not cancelled
        )
        assert cancelled and receipt == ("superseded", False)
        assert not any(isinstance(e, MessageEvent) for e in conversation.state.events)


def test_user_hook_denial_survives_context_injection(tmp_path):
    hook = _hook(
        "UserPromptSubmit",
        """print('{"decision":"deny","additionalContext":"private"}')""",
    )
    with _conversation(tmp_path, _text("unused"), hook_config=hook) as conversation:
        conversation.send_message("blocked")
        conversation.run()
        assert not any(
            isinstance(e, MessageEvent) and e.source == "agent"
            for e in conversation.state.events
        )


def _goal_messages(conversation: LocalConversation) -> list[MessageEvent]:
    return [
        e
        for e in conversation.state.events
        if isinstance(e, MessageEvent) and e.sender == GOAL_LOOP_SENDER
    ]


@pytest.mark.parametrize("allow", [True, False])
def test_hook_decides_correction_delivery_once(tmp_path, allow):
    hook = _hook(
        "UserPromptSubmit",
        "import json,sys; prompt=json.load(sys.stdin)['message']; "
        f"decision='allow' if {allow} or prompt=='task' else 'deny'; "
        "print(json.dumps(dict(decision=decision, additionalContext='policy')))",
    )
    checks = []

    def evaluate(ctx: GoalContext):
        checks.append(ctx.round)
        return Continue("  submit exactly\n") if ctx.round == 1 else Complete()

    with _conversation(
        tmp_path, _text("draft"), _text("fixed"), hook_config=hook
    ) as conversation:
        result = run_goal(conversation, "task", evaluate=evaluate, max_followups=1)
        assert isinstance(result, GoalResult)
        prompts = _goal_messages(conversation)
        receipts = [
            e for e in conversation.state.events if isinstance(e, HookExecutionEvent)
        ]
        assert len(receipts) == 2
        if allow:
            assert checks == [1, 2] and result.status == "complete"
            assert result.records[0].delivery == "delivered"
            assert receipts[-1].message_id == prompts[-1].id
            assert prompts[-1].llm_message.content == [
                TextContent(text="  submit exactly\n")
            ]
            assert prompts[-1].extended_content == [TextContent(text="policy")]
        else:
            assert checks == [1] and result.status == "interrupted"
            assert result.records[0].delivery == "blocked"
            assert len(prompts) == 1 and receipts[-1].blocked


@pytest.mark.parametrize("limit", [1, 2])
def test_finish_requires_goal_even_if_stop_skips_or_times_out(tmp_path, limit):
    def checkpoint(event: Event) -> None:
        if isinstance(event, ActionEvent):
            conversation.request_goal_checkpoint()

    hook = _hook("Stop", "import time; time.sleep(20)")
    finished = _batch(finish_call("finish"))
    with _conversation(
        tmp_path,
        finished,
        callbacks=[checkpoint],
        hook_config=hook,
        max_iteration_per_run=limit,
    ) as conversation:
        result = run_goal(
            conversation,
            "task",
            evaluate=lambda _: Continue("incomplete"),
            max_followups=0,
        )
        assert isinstance(result, GoalResult)
        assert (result.status, result.iterations) == ("capped", 1)
        receipts = [
            e for e in conversation.state.events if isinstance(e, HookExecutionEvent)
        ]
        if limit == 1:
            assert not receipts
        else:
            assert len(receipts) == 1 and "timed out" in (receipts[0].error or "")


@pytest.mark.parametrize("change", ["message", "pause", "navigate"])
@pytest.mark.parametrize("decision", [Complete(), Continue("stale correction")])
def test_concurrent_change_supersedes_decision(tmp_path, change, decision):
    def intervene() -> None:
        if change == "message":
            conversation.send_message("I have a new request")
        elif change == "pause":
            conversation.pause()
        else:
            conversation.navigate_to(None)

    def evaluate(_: GoalContext):
        pool.submit(intervene).result(timeout=3)
        return decision

    with (
        _conversation(tmp_path, _text("done")) as conversation,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        result = run_goal(conversation, "task", evaluate=evaluate, max_followups=1)
        assert isinstance(result, GoalResult)
        assert result.status == "interrupted"
        assert len(_goal_messages(conversation)) == 1


@pytest.mark.parametrize("when", ["before_delivery", "before_run", "worker", "custom"])
def test_goal_never_implicitly_confirms_pending_action(tmp_path, when):
    action = think_call("requires-approval")

    def run() -> None:
        if when != "before_delivery":
            with conversation.state:
                conversation._on_event(action)
        if when in ("worker", "custom"):
            with ThreadPoolExecutor(max_workers=1) as pool:
                pool.submit(conversation.run).result(timeout=5)
        else:
            conversation.run()

    with _conversation(tmp_path, _text("unused")) as conversation:
        if when == "before_delivery":
            park_batch(conversation, action)
        if when == "custom":
            result = run_goal_loop(
                "task",
                conversation=conversation,
                send_objective=True,
                deliver=lambda text: deliver_goal_message(conversation, text),
                evaluate=lambda _: Complete(),
                max_followups=1,
                run=run,
            )
        else:
            result = run_goal(
                conversation,
                "task",
                evaluate=lambda _: Complete(),
                max_followups=1,
                run=run,
            )
        assert isinstance(result, GoalResult)
        assert result.status == "interrupted" and not result.records
        assert [e.id for e in conversation.state.waiting_actions()] == [action.id]
        assert len(_goal_messages(conversation)) == (
            0 if when == "before_delivery" else 1
        )


@pytest.mark.parametrize("asynchronous", [False, True])
@pytest.mark.parametrize("external", [None, "changed", "blocked"])
def test_goal_distinguishes_agent_retry_from_submitted_input(
    tmp_path, monkeypatch, asynchronous, external
):
    def run() -> None:
        if asynchronous:
            asyncio.run(conversation.arun())
        else:
            conversation.run()

    def intervene(event: Event) -> None:
        if (
            external
            and isinstance(event, MessageEvent)
            and event.llm_message.content == [TextContent(text="invalid call")]
        ):
            pool.submit(conversation.send_message, external).result(timeout=3)

    monkeypatch.setattr(
        Agent, "_check_iterative_refinement", lambda *_: (True, "verify again")
    )
    hook = (
        _hook(
            "UserPromptSubmit",
            "import json,sys; "
            "sys.exit(2 if json.load(sys.stdin)['message']=='blocked' else 0)",
        )
        if external == "blocked"
        else None
    )
    with (
        ThreadPoolExecutor(max_workers=1) as pool,
        _conversation(
            tmp_path,
            FunctionCallValidationError("invalid call"),
            LLMContentPolicyViolationError(),
            _batch(finish_call("first")),
            _text("verified"),
            callbacks=[intervene],
            hook_config=hook,
        ) as conversation,
    ):
        result = run_goal(conversation, "task", evaluate=lambda _: Complete(), run=run)
        if external:
            assert (result.status, result.reason) == ("interrupted", "superseded")
            assert not result.records
        else:
            assert (result.status, result.iterations) == ("complete", 1)
            last = conversation.state.events[-1]
            assert isinstance(last, MessageEvent)
            assert last.llm_message.content == [TextContent(text="verified")]


@pytest.mark.parametrize("prompt", ["task", "correct"])
@pytest.mark.parametrize("change", ["input", "pause", "navigate"])
def test_publication_callback_supersedes_subsequent_work(tmp_path, prompt, change):
    def intervene(event):
        if not isinstance(event, MessageEvent) or event.sender != GOAL_LOOP_SENDER:
            return
        if event.llm_message.content != [TextContent(text=prompt)]:
            return
        if change == "pause":
            conversation.pause()
        elif change == "navigate":
            conversation.navigate_to(None)
        else:
            conversation.send_message("replacement")

    def check(ctx):
        return Continue("correct") if ctx.round == 1 else Complete()

    with _conversation(
        tmp_path, _text("draft"), _text("done"), callbacks=[intervene]
    ) as conversation:
        outcome = run_goal(conversation, "task", evaluate=check, max_followups=1)
        assert outcome.status == "interrupted" and outcome.reason == "superseded"
        assert outcome.iterations == outcome.followups == int(prompt == "correct")
        assert len(_goal_messages(conversation)) == outcome.followups + 1
        replies = [
            e
            for e in conversation.state.events
            if isinstance(e, MessageEvent) and e.source == "agent"
        ]
        assert len(replies) == outcome.iterations


def test_new_objective_can_resume_a_paused_conversation(tmp_path):
    with _conversation(tmp_path, _text("done")) as conversation:
        conversation.pause()
        result = run_goal(conversation, "task", evaluate=lambda _: Complete())
        assert result.status == "complete"


@pytest.mark.parametrize("asynchronous", [False, True])
def test_internal_critic_nudge_does_not_skip_requested_checkpoint(
    tmp_path, monkeypatch, asynchronous
):
    def checkpoint(event):
        if isinstance(event, ActionEvent):
            conversation.request_goal_checkpoint()

    monkeypatch.setattr(
        Agent, "_check_iterative_refinement", lambda *_: (True, "recheck")
    )
    with _conversation(
        tmp_path, _batch(finish_call("done")), _text("extra"), callbacks=[checkpoint]
    ) as conversation:
        outcome = run_goal(
            conversation,
            "task",
            evaluate=lambda ctx: Complete(ctx.boundary),
            run=(lambda: asyncio.run(conversation.arun())) if asynchronous else None,
        )
        assert outcome.value == "checkpoint"
        assert isinstance(conversation.agent.llm, TestLLM)
        assert conversation.agent.llm.call_count == 1


@pytest.mark.parametrize("allow_more", [False, True])
def test_final_inspection_needs_separate_allowance_to_extend(tmp_path, allow_more):
    def evaluate(ctx):
        return Continue("correct") if ctx.round == 1 else Complete()

    with _conversation(
        tmp_path, _batch(think_call("a")), _text("done"), max_iteration_per_run=1
    ) as conversation:
        result = run_goal(
            conversation,
            "task",
            evaluate=evaluate,
            max_followups=1,
            inspect_iteration_limit=True,
            can_run=(lambda: True) if allow_more else None,
        )
        assert result.status == ("complete" if allow_more else "capped")
        assert result.followups == int(allow_more)
        assert len(_goal_messages(conversation)) == 1 + int(allow_more)


@pytest.mark.parametrize("decision", [Complete("old"), Continue("retry")])
def test_custom_transport_drops_stale_result(tmp_path, decision):
    def inspect(ctx):
        conversation.send_message("supersede")
        return decision

    with _conversation(tmp_path, _text("draft")) as conversation:
        conversation.send_message("task")
        outcome = run_goal_loop(
            "task",
            conversation=conversation,
            run=conversation.run,
            evaluate=inspect,
            deliver=lambda _: pytest.fail("stale continuation"),
            max_followups=1,
        )
        assert outcome.status == "interrupted"
        assert outcome.value is None and outcome.followups == 0


def test_custom_transport_claims_explicit_local_goal_id(tmp_path):
    with _conversation(tmp_path, _text("done"), _text("again")) as conversation:

        def execute():
            return run_goal_loop(
                "task",
                conversation=conversation,
                goal_id="attempt",
                send_objective=True,
                run=conversation.run,
                evaluate=lambda _: Complete(),
                deliver=lambda text: deliver_goal_message(conversation, text),
                max_followups=0,
            )

        assert execute().status == "complete"
        assert execute().reason == "reconciliation_required"
        assert len(_goal_messages(conversation)) == 1
