"""Compare a submission guard with a correctness check on the same scripted edits."""

import json
import os
from contextlib import closing
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


with (
    TemporaryDirectory() as state,
    patch.dict(
        os.environ,
        OH_PERSISTENCE_DIR=state,
        LITELLM_LOCAL_MODEL_COST_MAP="True",
        LITELLM_LOCAL_ANTHROPIC_BETA_HEADERS="True",
    ),
):
    from openhands.sdk import Agent, LocalConversation, Message, TextContent, Tool
    from openhands.sdk.conversation.goal import (
        Complete,
        Continue,
        GoalContext,
        GoalDecision,
        run_goal,
    )
    from openhands.sdk.llm import MessageToolCall
    from openhands.sdk.testing import TestLLM
    from openhands.tools.file_editor import FileEditorTool

    def require_submission(report: Path, _ctx: GoalContext) -> GoalDecision:
        try:
            text = report.read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            text = ""
        if not text:
            return Continue("Save your answer in report.txt in the workspace root.")
        return Complete(value=text)

    def check_total(report: Path, ctx: GoalContext) -> GoalDecision:
        submission = require_submission(report, ctx)
        if isinstance(submission, Complete) and submission.value != "5":
            return Continue(
                "The total is wrong. Add 2 and 3 again and update report.txt.",
                value=submission.value,
            )
        return submission

    def scripted_agent(report: Path) -> Agent:
        def edit(command: str, **args: str) -> Message:
            call = MessageToolCall(
                id=command,
                name=FileEditorTool.name,
                arguments=json.dumps({"path": str(report), "command": command, **args}),
                origin="completion",
            )
            return Message(role="assistant", tool_calls=[call])

        llm = TestLLM.from_messages(
            [
                Message(
                    role="assistant", content=[TextContent(text="I have the total.")]
                ),
                edit("create", file_text="4"),
                Message(role="assistant", content=[TextContent(text="Saved.")]),
                edit("str_replace", old_str="4", new_str="5"),
                Message(role="assistant", content=[TextContent(text="Corrected.")]),
            ],
        )
        return Agent(llm=llm, tools=[Tool(name=FileEditorTool.name)])

    for policy, expected, corrections in [
        (require_submission, "4", 1),
        (check_total, "5", 2),
    ]:
        print(policy.__name__)
        with TemporaryDirectory() as workspace:
            report = Path(workspace) / "report.txt"
            agent = scripted_agent(report)
            conversation = LocalConversation(
                agent=agent, workspace=workspace, persistence_dir=state, visualizer=None
            )
            with closing(conversation):
                result = run_goal(
                    conversation,
                    "Save the sum of 2 and 3 in report.txt as a single digit.",
                    evaluate=partial(policy, report),
                    max_followups=2,
                )
                for record in result.records:
                    if isinstance(record.decision, Continue):
                        observed = record.decision.value or "no submission"
                        print(f"Check {record.round} read {observed}")
                        print(f"Feedback {record.delivery}: {record.decision.feedback}")
                assert result.status == "complete"
                assert result.followups == corrections
                assert result.iterations == corrections + 1
                assert result.value == expected == report.read_text().strip()
                print(f"Check {result.iterations} accepted {result.value}")

    print("EXAMPLE_COST: 0")
