"""Give a workspace agent a bounded chance to recover from an early stop."""

import json
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from openhands.sdk import Agent, Conversation, Message, TextContent, Tool
from openhands.sdk.conversation import get_agent_final_response
from openhands.sdk.conversation.goal import (
    Complete,
    Continue,
    GoalContext,
    Stop,
    run_goal,
)
from openhands.sdk.event import ObservationEvent
from openhands.sdk.llm import MessageToolCall
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool.builtins.finish import FinishObservation
from openhands.tools.file_editor import FileEditorTool


@dataclass
class RolloutGuard:
    attempted: bool = False

    def __call__(self, check: GoalContext) -> Complete | Continue | Stop:
        if check.stop_reason == "iteration_limit":
            return Stop("iteration_limit")

        finished = False
        for event in check.attempt_events:
            if not isinstance(event, ObservationEvent) or event.observation.is_error:
                continue
            if event.tool_name in {"terminal", "file_editor"}:
                self.attempted = True
            if isinstance(event.observation, FinishObservation):
                finished = True

        if not self.attempted:
            if check.round > 1:
                return Stop("no_workspace_activity")
            return Continue(
                "Use a workspace tool to attempt the task, then call Finish."
            )
        if not finished:
            return Continue("Call Finish with your findings or a concrete blocker.")
        return Complete(get_agent_final_response(check.attempt_events))


def call(call_id: str, name: str, **args: str) -> Message:
    return Message(
        role="assistant",
        tool_calls=[
            MessageToolCall(
                id=call_id, name=name, arguments=json.dumps(args), origin="completion"
            )
        ],
    )


with TemporaryDirectory() as workspace:
    (Path(workspace) / "LICENSE").write_text("Example license")
    llm = TestLLM.from_messages(
        [
            call("1", "finish", message="I'll look into it."),
            call("2", FileEditorTool.name, command="view", path=workspace),
            Message(
                role="assistant", content=[TextContent(text="I checked the files.")]
            ),
            call("3", "finish", message="I found a LICENSE file."),
        ]
    )
    agent = Agent(llm=llm, tools=[Tool(name=FileEditorTool.name)])
    with closing(Conversation(agent=agent, workspace=workspace)) as conversation:
        result = run_goal(
            conversation,
            "Check this directory for a license file and report what you find.",
            evaluate=RolloutGuard(),
            max_followups=2,
        )
        assert result.status == "complete" and result.iterations == 3
        assert llm.call_count == 4
        print(result.value)

print("EXAMPLE_COST: 0")
