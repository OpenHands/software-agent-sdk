"""Save a daily learning without automatically loading it next session.

Offline example for a local POSIX workspace. TestLLM scripts only the model
responses. The SDK dispatch, file writes and next session are real. Like
other tool inputs, notes appear in events; configure event retention separately.
"""

import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

from openhands.sdk import Agent, AgentContext, LocalConversation, Tool
from openhands.sdk.event import ObservationEvent, SystemPromptEvent
from openhands.sdk.llm import Message, MessageToolCall, TextContent
from openhands.sdk.testing import TestLLM
from openhands.tools.record_learning import (
    DailyMarkdownWriter,
    RecordLearningTool,
    bind_learning_writer,
)


note = "Clear the build cache after upgrading the compiler."
call = Message(
    role="assistant",
    tool_calls=[
        MessageToolCall(
            id="remember",
            name=RecordLearningTool.name,
            arguments=json.dumps({"note": note}),
            origin="completion",
        )
    ],
)
done = Message(role="assistant", content=[TextContent(text="Done.")])
with TemporaryDirectory() as workspace:
    root = Path(workspace)
    agent = Agent(
        llm=TestLLM.from_messages([call, done]),
        tools=[Tool(name=RecordLearningTool.name)],
        agent_context=AgentContext(load_memory=False),
    )
    with closing(
        LocalConversation(agent=agent, workspace=root, visualizer=None)
    ) as first:
        with bind_learning_writer(first, DailyMarkdownWriter(root)):
            first.send_message("Save the compiler cache tip.")
            first.run()
        receipt = next(
            event.observation
            for event in first.state.events
            if isinstance(event, ObservationEvent)
            and event.tool_name == RecordLearningTool.name
        )
        assert not receipt.is_error
        print(receipt.text)

    # Only the separately curated index should enter the startup prompt.
    memory = root / ".openhands/memory"
    assert note in next(memory.glob("????-??-??.md")).read_text()
    index = "Use uv for this project."
    (memory / "MEMORY.md").write_text(index)
    reader = Agent(
        llm=TestLLM.from_messages([done]),
        tools=[],
        agent_context=AgentContext(load_memory=True),
    )
    with closing(
        LocalConversation(agent=reader, workspace=root, visualizer=None)
    ) as second:
        second.send_message("Start a new session.")
        second.run()
        prompt = next(
            e for e in second.state.events if isinstance(e, SystemPromptEvent)
        )
        assert prompt.dynamic_context
        assert index in prompt.dynamic_context.text
        assert note not in prompt.dynamic_context.text
        print("New session loaded the index and left the daily note on disk.")

print("EXAMPLE_COST: 0")
