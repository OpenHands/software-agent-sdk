import json
from contextlib import closing
from pathlib import Path

from openhands.sdk import Agent, LocalConversation, Tool
from openhands.sdk.llm import Message, MessageToolCall, TextContent
from openhands.sdk.testing import TestLLM
from openhands.tools.file_editor import FileEditorTool
from openhands.tools.terminal import TerminalTool


def test_local_conversation_secret_rotation_masks_file_view_and_persisted_events(
    tmp_path: Path,
) -> None:
    """End-to-end LocalConversation: mid-session update_secrets() masks both
    the newly written secret in file_editor view (no $TOKEN command reference)
    and the prior token in terminal output, with zero cleartext in persistence.
    """
    tok_v1 = "deploy_secret_v1_alpha98765"
    tok_v2 = "deploy_secret_v2_bravo54321"
    env_file = tmp_path / "service.env"
    env_file.write_text(f"OLD={tok_v1}\nNEW={tok_v2}\n")
    persist_dir = tmp_path / "persist"

    llm = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[TextContent(text="")],
                tool_calls=[
                    MessageToolCall(
                        id="c1",
                        name=TerminalTool.name,
                        arguments=json.dumps(
                            {"command": "echo exported=$DEPLOY_TOKEN"}
                        ),
                        origin="completion",
                    )
                ],
            ),
            Message(role="assistant", content=[TextContent(text="turn 1 done")]),
            Message(
                role="assistant",
                content=[TextContent(text="")],
                tool_calls=[
                    MessageToolCall(
                        id="c2",
                        name=FileEditorTool.name,
                        arguments=json.dumps(
                            {"command": "view", "path": str(env_file)}
                        ),
                        origin="completion",
                    ),
                    MessageToolCall(
                        id="c3",
                        name=TerminalTool.name,
                        arguments=json.dumps(
                            {"command": (f"echo cur=$DEPLOY_TOKEN && cat {env_file}")}
                        ),
                        origin="completion",
                    ),
                ],
            ),
            Message(
                role="assistant",
                content=[TextContent(text=f"Checked {tok_v1} and {tok_v2}.")],
            ),
        ]
    )

    with closing(
        LocalConversation(
            agent=Agent(
                llm=llm,
                tools=[
                    Tool(
                        name=TerminalTool.name,
                        params={"terminal_type": "subprocess"},
                    ),
                    Tool(name=FileEditorTool.name),
                ],
            ),
            workspace=tmp_path,
            persistence_dir=persist_dir,
            visualizer=None,
            secrets={"DEPLOY_TOKEN": tok_v1},
        )
    ) as conv:
        conv.send_message("Run turn 1")
        conv.run()

        # Rotate DEPLOY_TOKEN mid-conversation before turn 2
        conv.update_secrets({"DEPLOY_TOKEN": tok_v2})
        conv.send_message("Inspect service.env and verify token")
        conv.run()

    # Check persisted event files (excluding raw model ActionEvent arguments if any)
    event_files = list(persist_dir.rglob("events/*.json"))
    assert event_files
    for ef in event_files:
        raw = ef.read_text()
        assert tok_v1 not in raw, f"Prior rotated secret leaked in {ef}"
        assert tok_v2 not in raw, f"Active updated secret leaked in {ef}"
