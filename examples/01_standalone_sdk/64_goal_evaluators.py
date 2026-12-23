"""Exercise three local completion checks with scripted model responses."""

import json
from contextlib import closing
from functools import partial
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
from openhands.tools.file_editor import FileEditorObservation, FileEditorTool


def check_solver(check: GoalContext, *, notes: Path) -> Complete | Continue:
    inspected = any(
        isinstance(e, ObservationEvent)
        and isinstance(e.observation, FileEditorObservation)
        and e.observation.command == "view"
        and e.observation.path == str(notes)
        and not e.observation.is_error
        for e in check.attempt_events
    )
    finished = any(
        isinstance(e, ObservationEvent)
        and isinstance(e.observation, FinishObservation)
        and not e.observation.is_error
        for e in check.attempt_events
    )
    if not inspected or not finished:
        return Continue(f"Read {notes} with file_editor, then report with Finish.")
    return Complete(get_agent_final_response(check.attempt_events))


def check_services(check: GoalContext) -> Complete | Continue:
    try:
        labels = json.loads(get_agent_final_response(check.attempt_events))
    except ValueError:
        labels = None
    if not isinstance(labels, dict):
        return Continue("Submit a JSON object keyed by service name.")
    services = {"mail", "storage"}
    invalid = sorted(k for k in services if labels.get(k) not in ("local", "external"))
    if invalid:
        return Continue(
            f"Supply local or external for {', '.join(invalid)}. Resend all labels."
        )
    if extra := sorted(labels.keys() - services):
        return Continue(f"Remove unexpected services {', '.join(extra)}.")
    return Complete(labels)


def check_verifier(
    check: GoalContext, *, controls: list[tuple[int, bool]]
) -> Complete | Continue | Stop:
    if not controls:
        return Stop("missing_controls")
    try:
        threshold = int(get_agent_final_response(check.attempt_events))
    except ValueError:
        return Continue("Return the minimum passing score as one integer.")
    for score, expected in controls:
        if (score >= threshold) != expected:
            return Continue("Recheck the inclusive passing boundary in the rubric.")
    return Complete(threshold)


def reply(text: str) -> Message:
    return Message(role="assistant", content=[TextContent(text=text)])


def call(name: str, **args: str) -> Message:
    return Message(
        role="assistant",
        tool_calls=[
            MessageToolCall(
                id=name, name=name, arguments=json.dumps(args), origin="completion"
            )
        ],
    )


with TemporaryDirectory() as workspace:
    notes = Path(workspace) / "release.txt"
    notes.write_text("Version 2 supports offline mode.")
    solver = Agent(
        llm=TestLLM.from_messages(
            [
                reply("Done."),
                call(FileEditorTool.name, command="view", path=str(notes)),
                call("finish", message="Offline mode is supported."),
            ]
        ),
        tools=[Tool(name=FileEditorTool.name)],
    )
    with closing(Conversation(agent=solver, workspace=workspace)) as conversation:
        result = run_goal(
            conversation,
            f"Inspect {notes} for offline support.",
            evaluate=partial(check_solver, notes=notes),
            max_followups=1,
        )
        assert result.status == "complete" and result.iterations == 2

    services = Agent(
        llm=TestLLM.from_messages(
            [
                reply('{"mail":"local","storage":"local"}'),
                reply('{"mail":"external"}'),
                reply('{"mail":"external","storage":"local"}'),
            ]
        ),
        tools=[],
    )
    with closing(Conversation(agent=services, workspace=workspace)) as conversation:
        conversation.send_message("Classify yesterday's all-local setup.")
        conversation.run()
        objective = Message(
            role="user",
            content=[
                TextContent(
                    text="Label hosted mail and disk storage local or external in JSON."
                )
            ],
        )
        result = run_goal(
            conversation, objective, evaluate=check_services, max_followups=1
        )
        assert result.status == "complete" and result.iterations == 2
        assert result.value == {"mail": "external", "storage": "local"}

    controls = [(95, True), (79, False), (80, True)]
    grader = TestLLM.from_messages([reply("81"), reply("80"), reply("80")])
    verifier = Agent(llm=grader, tools=[])
    with closing(Conversation(agent=verifier, workspace=workspace)) as conversation:
        result = run_goal(
            conversation,
            "Scores of 80 or above pass. Return the integer threshold.",
            evaluate=partial(check_verifier, controls=controls),
            max_followups=1,
        )
        assert result.value == 80 and result.iterations == 2
        result = run_goal(
            conversation,
            "Check the same threshold against the new controls.",
            evaluate=partial(check_verifier, controls=[]),
        )
        assert result.status == "stopped" and result.reason == "missing_controls"
        assert grader.call_count == 3

print("Solver, service coverage and verifier checks passed.")
print("EXAMPLE_COST: 0")
