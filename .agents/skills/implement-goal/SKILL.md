---
name: implement-goal
description: Implement or review a bounded local OpenHands SDK run_goal evaluator when an application can check the agent's work, send corrections, or stop on a blocker. Use for explicit submissions, incomplete artifacts, or premature Finish. For model-judged goals use the existing judge_llm overload.
---

# Implement an application completion check

Start with the artifact or evidence the host can trust. Decide which question the
evaluator can answer. A solver may only need to attempt a task. A verifier may
need to pass independent behavioral checks. The same event can establish the first
and say nothing about the second.

## Pick the boundary

- For immediate feedback on editing, validation, or a single probe, return a tool
  observation. The agent can fix an invalid call within its current attempt.
- For a final check, use one local conversation with confirmation off. Leave the
  configured approval policy intact if the workflow requires human confirmation.
  In that case use ordinary conversation execution.
- For an explicit submission, use a dedicated tool with `ends_turn = True` on SDK
  versions that support it. An error observation leaves the turn open. A success
  ends it **after sibling calls run**. Record intent in the tool. Validate the
  settled artifact or an immutable revision of it in the evaluator before accepting.
  A user pause interrupts the goal.
- Keep periodic supervision, model routing, task scheduling and durable recovery
  in the application. Goal checks settled attempts.

## Write the evaluator

Pass the final user objective once, as a string or a user `Message` for multimodal
content. Seed earlier history before calling `run_goal`. Use a model that supports
the input. The transcript judge accepts a string.

```python
from openhands.sdk.conversation.goal import (
    Complete, Continue, GoalContext, Stop, run_goal,
)


def evaluate(check: GoalContext) -> Complete | Continue | Stop:
    report = inspect_submission(check.attempt_events)
    if report.blocker:
        return Stop("blocked", report.evidence_ref)
    if report.accepted:
        return Complete(report.artifact_ref)
    return Continue(report.public_feedback)


result = run_goal(conversation, objective, evaluate=evaluate, max_followups=2)
```

Replace `inspect_submission` with the smallest check that can establish the
application's contract. The SDK calls it after a finish, stuck detection, or an
iteration limit. Check the actual evidence even on the last allowed attempt.

- `check.attempt_events` contains the current attempt in chronological order.
  It excludes the triggering prompt, earlier attempts and abandoned branches.
  Use `get_agent_final_response(check.attempt_events)` from `openhands.sdk.conversation`
  for a reply. Inspect successful observations for executed work. A requested tool
  call alone proves no effect.
- If evidence can survive a correction, keep just that fact in a closure scoped to
  one goal, or recheck the current artifact. A previous task's Finish must never
  qualify the current response. Keep changing workspace reads outside the state lock.
- `Complete(value)` returns a verified result. `Stop(reason, value)` identifies a
  blocker that another agent turn cannot fix. Verify a reported blocker before
  routing it. Let unexpected checker exceptions propagate.
- `Continue(feedback)` needs nonempty, safe guidance. Name the failing item,
  show the observed discrepancy, and suggest an action available to this agent.
  For example, “Storage is missing. Classify it as local or external and resend
  the full JSON object.” Keep private examples, expected answers and raw logs
  out of the correction.
- For repeated failures, compare evidence of progress and the failure reason
  before spending another follow-up. Enforce model usage and time limits separately.
  Two follow-ups permit at most three evaluations. Tool calls and provider retries
  have separate costs.

Accept only `result.status == "complete"` as success. Handle `stopped`, `capped`
and `interrupted` explicitly. Preserve a terminal decision for the work assessed.
Let the SDK suppress stale corrections after a pause, new input or branch change.

## Exercise the contract

Run [three scripted examples](../../../examples/01_standalone_sdk/64_goal_evaluators.py)
from a configured SDK checkout. Use the local cost map to avoid a network lookup.

```sh
LITELLM_LOCAL_MODEL_COST_MAP=True .venv/bin/python examples/01_standalone_sdk/64_goal_evaluators.py
```

| Example | Evidence to inspect | Regression to try |
| --- | --- | --- |
| Solver | A successful read and Finish | Finish without inspecting the workspace |
| Services | Coverage and allowed labels in the latest answer | A correct answer in history and a missing field now |
| Verifier | An independent control set | A rule that accepts the reference but rejects a valid alternative |

Use `TestLLM.from_messages` with real tools for reproducible checks. Seed an old
turn with `conversation.send_message(...)` and `conversation.run()` before
starting the goal. Inspect messages with `sender == "goal"` to see which prompts
were sent, and compare `llm.call_count` with the expected model calls. Include a
first-attempt success, a correctable failure, an irrecoverable blocker, and a
failure at the follow-up limit. Verify what the next attempt receives and that
a terminal decision causes no extra model call. For a verifier, distinguish
a measured failure from missing evidence or a broken runner. The latter cannot
justify grading a candidate.

For a file-based check see [the artifact example](../../../examples/01_standalone_sdk/63_goal_completion_check.py).
Run `uv run pytest tests/sdk/conversation/goal` when changing the SDK contract.
