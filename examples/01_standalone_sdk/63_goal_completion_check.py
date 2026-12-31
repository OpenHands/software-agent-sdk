"""Validate a workspace artifact with an application-supplied completion check."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory


def main() -> None:
    with TemporaryDirectory() as workspace:
        os.environ["LITELLM_LOCAL_MODEL_COST_MAP"] = "True"
        os.environ["LITELLM_LOCAL_ANTHROPIC_BETA_HEADERS"] = "True"
        os.environ["OH_PERSISTENCE_DIR"] = str(Path(workspace) / "state")

        from openhands.sdk import Agent, Conversation, Tool
        from openhands.sdk.conversation.goal import (
            Complete,
            Continue,
            GoalContext,
            run_goal,
        )
        from openhands.sdk.llm import Message, MessageToolCall, TextContent
        from openhands.sdk.testing import TestLLM
        from openhands.tools.file_editor import FileEditorTool

        def edit(call_id: str, **arguments: str) -> Message:
            return Message(
                role="assistant",
                content=[],
                tool_calls=[
                    MessageToolCall(
                        id=call_id,
                        name=FileEditorTool.name,
                        arguments=json.dumps(arguments),
                        origin="completion",
                    )
                ],
            )

        report = Path(workspace) / "report.txt"
        llm = TestLLM.from_messages(
            [
                edit("create", command="create", path=str(report), file_text="draft\n"),
                Message(
                    role="assistant", content=[TextContent(text="Report written.")]
                ),
                edit(
                    "correct",
                    command="str_replace",
                    path=str(report),
                    old_str="draft",
                    new_str="approved",
                ),
                Message(
                    role="assistant", content=[TextContent(text="Report corrected.")]
                ),
            ]
        )

        def evaluate(_check: GoalContext) -> Complete | Continue:
            text = report.read_text().strip() if report.exists() else ""
            if text == "approved":
                return Complete(text)
            return Continue("The report must contain 'approved'. Update the file.")

        conversation = Conversation(
            agent=Agent(llm=llm, tools=[Tool(name=FileEditorTool.name)]),
            workspace=workspace,
            persistence_dir=str(Path(workspace) / "state"),
        )
        result = run_goal(
            conversation,
            "Write an approved report.txt",
            evaluate=evaluate,
            max_followups=2,
        )
        assert result.status == "complete" and result.iterations == 2
        print(f"Goal {result.status}: {result.value}")
        conversation.close()
        print(f"EXAMPLE_COST: {llm.metrics.accumulated_cost}")


if __name__ == "__main__":
    main()
