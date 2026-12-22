---
name: design-goal
description: Design and test an OpenHands SDK Goal policy for an agent task. Use for completion checks, early stopping, actionable feedback, and bounded continuation in Python or Harbor.
---

# Design a verifiable goal

Read the task and locate its actual finish path, installed SDK version and existing validators. Find the evidence available to this role, what it can change, and who grades the final artifact. Keep deliberate stage restarts, sandboxing and independent final grading outside the conversation loop.

## Define the smallest achievable check

For each mandatory requirement, name the source, the evidence to check and the action that can satisfy it. Treat implementation preferences as suggestions. Verify a known-good witness, a different valid solution and a plausible invalid solution with the same permissions, environment and budget. A check that rejects a valid witness needs repair. Keep any uncertain results explicit.

A procedural guard can require an actual submission while leaving its correctness to an independent grader. For such a role, grant another attempt only on missing public evidence. Keep private tests, reference outputs and hidden verdicts out of both feedback and the decision to continue.

## Delegate continuation once

Check the installed SDK supports the intended API. See [the runnable SDK example](../../../examples/01_standalone_sdk/63_goal_policies/main.py) for two offline policies. Prefer `run_goal(conversation, objective, evaluate=check, max_followups=...)` from `openhands.sdk.conversation.goal`. Let Goal deliver the first message so a pending question or approval survives. Use `send_objective=False` only for work already admitted.

For a custom timeout or retry wrapper, pass `run=...` to `run_goal`. Use `run_goal_loop` if you also need a custom transport. With an SDK conversation, pass `conversation=conversation` and `send_objective=True`, and have the delivery callback return the receipt from `deliver_goal_message(conversation, text)`. Check `ctx.events` from the settled branch. A standalone transport owns its approval, progress, revision and interruption checks. Avoid a second retry loop around either driver.

Inspect the exact persisted revision at a settled boundary. Return one decision.

- `Complete(value=...)` when the declared check passes. Retain the checked candidate.
- `Continue(feedback)` when the agent can act on a public discrepancy. Name what failed, where to look, the next repair and how to recheck. Keep JSON-only requirements and tool restrictions intact.
- `Stop(reason, value=...)` when correction requires another party or independent review. An impossibility claim or dispute can prompt review and never awards success. Distinguish missing prerequisites from checker outages and invalid output.

For an incomplete report, a useful correction might be “Save report.json at the workspace root. The current report omits the total. Run the public report validator before submitting.” Verify the path, field and command before suggesting them. If a check fails to run, surface the checker error separately from a failed submission.

When faster checks help, use `conversation.request_goal_checkpoint()` in a tool callback. The agent yields once the active batch settles. A preview can begin with the last failed public check. Require the complete applicable checks on the retained revision before handoff. Preserve existing domain progress rules until validated replacements improve outcomes.

For a scheduled local deadline inside a run, use `conversation.pause_for_goal()` and check its return value. A scheduled checkpoint before any agent work can request a correction or stop, never complete. Use `conversation.send_goal_reminder(text)` during a running attempt or after its own scheduled pause. Require a delivered receipt before resuming. Ordinary pauses, user input and branch changes interrupt the goal.

## Bound and test recovery

Two follow-ups permit at most three attempts. Count follow-ups separately from model turns and provider retries. Keep aggregate time and spend limits across attempts and reserve enough for final checks. Use a stable `goal_id` for the same operation across process restarts. Use `ctx.evaluation_id` for external service deduplication. Reconcile ambiguous calls against durable receipts before retrying. Reuse the recorded result at finalization.

Use `inspect_iteration_limit=True` for final inspection at a turn limit. A continuation there also requires a `can_run` callback that verifies remaining aggregate budget.

Test early finish, success after a correction, final-attempt exhaustion, pending questions and approvals, blocked feedback, stale work and checker failure. Check both the decision and actual delivery. Compare old and new drivers with the same prompts, feedback, budgets and source inputs. Report independent quality, reliability, cost and any untested paths separately.
