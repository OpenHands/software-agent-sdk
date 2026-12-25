"""run_goal with an application completion check (`evaluate=`), and its guards.

Usage: goal_check.py check|guards

  check   scripted agents (`finish` each round) and an evaluator that records
          the GoalContext it gets: Complete on round 2 (value kept), Stop
          (reason and value kept), Continue until max_followups runs out
          (capped, followup_limit), max_followups=0, a user Message objective,
          a round cut by max_iteration_per_run (stop_reason iteration_limit),
          an evaluator that raises, and the argument checks.
  guards  confirmation on (AlwaysConfirm) is refused for the evaluator and
          for a judge LLM before anything is sent; a conversation with a tool
          call still waiting for its result is refused too.
Scripted: no model call is made.
"""

import sys

from sdk_verify import emit, make_llm, run_paths

from openhands.sdk import Agent, Conversation, Tool
from openhands.sdk.conversation.goal import (
    Complete,
    Continue,
    GoalContext,
    Stop,
    run_goal,
)
from openhands.sdk.event import ActionEvent, MessageEvent
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.security.confirmation_policy import AlwaysConfirm
from openhands.tools.terminal import TerminalTool


mode = sys.argv[1]
paths = run_paths()
out: dict = {"mode": mode}


def attempt(fn):
    try:
        return fn(), None
    except Exception as exc:
        return None, f"{type(exc).__name__}: {exc}"[:300]


def conversation_for(script, **kw):
    return Conversation(
        agent=Agent(llm=make_llm(script), tools=[Tool(name=TerminalTool.name)]),
        workspace=str(paths["workspace"]),
        visualizer=None,
        **kw,
    )


def user_messages(conversation) -> list[dict]:
    return [
        {
            "text": "".join(c.text for c in e.llm_message.content),
            "sender": e.sender,
        }
        for e in conversation.state.events
        if isinstance(e, MessageEvent) and e.source == "user"
    ]


def result_dict(result) -> dict:
    return {
        "status": result.status,
        "iterations": result.iterations,
        "reason": result.reason,
        "value": result.value,
    }


if mode == "check":
    # Complete on the second round; the evaluator sees each round's events.
    seen: list[dict] = []

    def complete_on_two(check: GoalContext):
        seen.append(
            {
                "stop_reason": check.stop_reason,
                "round": check.round,
                "remaining_followups": check.remaining_followups,
                "attempt_kinds": [type(e).__name__ for e in check.attempt_events],
                "attempt_has_user_message": any(
                    isinstance(e, MessageEvent) and e.source == "user"
                    for e in check.attempt_events
                ),
            }
        )
        if check.round == 2:
            return Complete({"ok": True})
        return Continue("QA_S04_FEEDBACK: add the tests")

    conversation = conversation_for([{"finish": "one"}, {"finish": "two"}])
    result = run_goal(
        conversation, "QA_S04_OBJECTIVE", evaluate=complete_on_two, max_followups=3
    )
    out["complete"] = {
        **result_dict(result),
        "seen": seen,
        "user_messages": user_messages(conversation),
    }
    conversation.close()

    # Stop.
    conversation = conversation_for([{"finish": "one"}])
    result = run_goal(
        conversation,
        "QA_S04_OBJECTIVE",
        evaluate=lambda _check: Stop("no_progress", 7),
        max_followups=3,
    )
    out["stop"] = result_dict(result)
    conversation.close()

    # Continue every time: capped once the follow-ups run out.
    conversation = conversation_for([{"finish": "a"}, {"finish": "b"}])
    result = run_goal(
        conversation,
        "QA_S04_OBJECTIVE",
        evaluate=lambda _check: Continue("again"),
        max_followups=1,
    )
    out["capped"] = {
        **result_dict(result),
        "user_messages": len(user_messages(conversation)),
    }
    conversation.close()

    conversation = conversation_for([{"finish": "a"}])
    result = run_goal(
        conversation,
        "QA_S04_OBJECTIVE",
        evaluate=lambda _check: Continue("again"),
        max_followups=0,
    )
    out["no_followups"] = result_dict(result)
    conversation.close()

    # A user Message as the objective.
    conversation = conversation_for([{"finish": "a"}])
    result = run_goal(
        conversation,
        Message(role="user", content=[TextContent(text="QA_S04_MESSAGE_OBJECTIVE")]),
        evaluate=lambda _check: Complete(),
    )
    out["message_objective"] = {
        **result_dict(result),
        "user_messages": user_messages(conversation),
    }
    conversation.close()

    # A round cut by max_iteration_per_run.
    reasons: list[str] = []

    def record_reason(check: GoalContext):
        reasons.append(check.stop_reason)
        return Stop(check.stop_reason)

    conversation = conversation_for(
        [
            {"tool": "terminal", "args": {"command": "echo a"}},
            {"tool": "terminal", "args": {"command": "echo b"}},
        ],
        max_iteration_per_run=1,
    )
    result = run_goal(conversation, "QA_S04_OBJECTIVE", evaluate=record_reason)
    out["iteration_limit"] = {**result_dict(result), "stop_reasons": reasons}
    conversation.close()

    # An evaluator that raises: the error propagates.
    def broken(_check: GoalContext):
        raise RuntimeError("QA_S04_EVALUATOR_FAILED")

    conversation = conversation_for([{"finish": "a"}])
    _, out["evaluator_error"] = attempt(
        lambda: run_goal(conversation, "QA_S04_OBJECTIVE", evaluate=broken)
    )
    _, out["wrong_return"] = attempt(
        lambda: run_goal(
            conversation_for([{"finish": "a"}]),
            "QA_S04_OBJECTIVE",
            evaluate=lambda _check: True,
        )
    )
    conversation.close()

    # Argument checks: nothing is sent.
    conversation = conversation_for([])
    judge = make_llm([], usage_id="judge")
    errors = {}
    for name, call in {
        "both": lambda: run_goal(
            conversation, "x", judge, evaluate=lambda _c: Complete()
        ),
        "neither": lambda: run_goal(conversation, "x"),
        "max_iterations_with_evaluate": lambda: run_goal(
            conversation, "x", evaluate=lambda _c: Complete(), max_iterations=3
        ),
        "negative_followups": lambda: run_goal(
            conversation, "x", evaluate=lambda _c: Complete(), max_followups=-1
        ),
        "blank_objective": lambda: run_goal(
            conversation, "  ", evaluate=lambda _c: Complete()
        ),
        "assistant_message": lambda: run_goal(
            conversation,
            Message(role="assistant", content=[TextContent(text="x")]),
            evaluate=lambda _c: Complete(),
        ),
        "message_with_judge": lambda: run_goal(
            conversation, Message(role="user", content=[TextContent(text="x")]), judge
        ),
        "blank_feedback": lambda: Continue(" "),
        "blank_stop_reason": lambda: Stop(""),
    }.items():
        _, errors[name] = attempt(call)
    out["argument_errors"] = errors
    out["argument_checks_sent"] = len(user_messages(conversation))
    conversation.close()

elif mode == "guards":
    judge = make_llm([], usage_id="judge")
    conversation = conversation_for([])
    conversation.set_confirmation_policy(AlwaysConfirm())
    _, out["confirm_evaluate"] = attempt(
        lambda: run_goal(conversation, "x", evaluate=lambda _c: Complete())
    )
    _, out["confirm_judge"] = attempt(lambda: run_goal(conversation, "x", judge))
    out["confirm_sent"] = len(user_messages(conversation))
    out["confirm_judge_calls"] = (
        judge.call_count if hasattr(judge, "call_count") else None
    )
    conversation.close()

    # A tool call waiting for its result (confirmation on, then switched off).
    conversation = conversation_for(
        [{"tool": "terminal", "args": {"command": "echo pending"}}]
    )
    conversation.set_confirmation_policy(AlwaysConfirm())
    conversation.send_message("run echo")
    conversation.run()
    out["pending_status"] = conversation.state.execution_status.value
    from openhands.sdk.security.confirmation_policy import NeverConfirm

    conversation.set_confirmation_policy(NeverConfirm())
    _, out["pending_while_waiting"] = attempt(
        lambda: run_goal(conversation, "x", evaluate=lambda _c: Complete())
    )
    conversation.close()

    # A tool call whose result is not on the active branch (navigated back to it).
    conversation = conversation_for(
        [{"tool": "terminal", "args": {"command": "echo a"}}, {"finish": "done"}]
    )
    conversation.send_message("run echo")
    conversation.run()
    call = next(e for e in conversation.state.events if isinstance(e, ActionEvent))
    conversation.navigate_to(call.id)
    before = len(conversation.state.events)
    _, out["pending_after_navigate"] = attempt(
        lambda: run_goal(conversation, "x", evaluate=lambda _c: Complete())
    )
    out["pending_sent"] = len(conversation.state.events) - before
    conversation.close()

emit(out)
