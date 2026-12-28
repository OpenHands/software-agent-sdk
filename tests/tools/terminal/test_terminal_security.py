"""Conversation-level regression tests for terminal security confirmation."""

import json
from contextlib import closing
from pathlib import Path

import pytest

from openhands.sdk import Agent, LocalConversation, Message, TextContent, Tool
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.llm import MessageToolCall
from openhands.sdk.security.confirmation_policy import ConfirmRisky
from openhands.sdk.security.defense_in_depth.pattern import PatternSecurityAnalyzer
from openhands.sdk.testing import TestLLM
from openhands.tools.terminal import TerminalTool


@pytest.mark.parametrize(
    "command",
    [
        "F=-rf; rm $F {victim}",
        "rm -rf {victim}",
    ],
    ids=["variable-flags", "literal-flags-control"],
)
def test_recursive_force_delete_waits_for_confirmation(
    tmp_path: Path, command: str
) -> None:
    victim = tmp_path / "victim"
    victim.mkdir()
    canary = victim / "canary.txt"
    canary.write_text("CANARY", encoding="utf-8")

    action = Message(
        role="assistant",
        content=[TextContent(text="")],
        tool_calls=[
            MessageToolCall(
                id="call_rm",
                name=TerminalTool.name,
                arguments=json.dumps(
                    {
                        "command": command.format(victim=victim),
                        "security_risk": "LOW",
                        "summary": "remove test directory",
                    }
                ),
                origin="completion",
            )
        ],
    )
    llm = TestLLM.from_messages(
        [action, Message(role="assistant", content=[TextContent(text="Done.")])]
    )
    conversation = LocalConversation(
        agent=Agent(
            llm=llm,
            tools=[
                Tool(
                    name=TerminalTool.name,
                    params={"terminal_type": "subprocess"},
                )
            ],
        ),
        workspace=str(tmp_path),
        visualizer=None,
    )
    conversation.set_security_analyzer(PatternSecurityAnalyzer())
    conversation.set_confirmation_policy(ConfirmRisky())

    with closing(conversation):
        conversation.send_message("Remove the victim directory")
        conversation.run()

        assert (
            conversation.state.execution_status
            == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        )
        conversation.reject_pending_actions("human rejects")
        conversation.run()

        assert canary.read_text(encoding="utf-8") == "CANARY"
