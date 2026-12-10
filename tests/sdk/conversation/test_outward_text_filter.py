"""Tests for the outward text filter: the agent's terminal text (plain
answers and the finish message) can be rewritten before it is stored."""

from pathlib import Path

from openhands.sdk.agent import Agent
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.outward_text import filter_outward_text
from openhands.sdk.event import ActionEvent, MessageEvent
from openhands.sdk.llm import Message, MessageToolCall, TextContent, ThinkingBlock
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool.builtins.finish import FinishAction


def _upper(text: str) -> str:
    return text.upper()


def _agent_message(*parts) -> MessageEvent:
    return MessageEvent(
        source="agent", llm_message=Message(role="assistant", content=list(parts))
    )


def test_agent_text_parts_are_filtered_and_the_rest_kept():
    event = _agent_message(TextContent(text="done"), TextContent(text="  "))

    filtered = filter_outward_text(event, _upper)

    assert isinstance(filtered, MessageEvent)
    assert [c.text for c in filtered.llm_message.content] == ["DONE", "  "]  # type: ignore[union-attr]
    assert filtered.id == event.id


def test_user_messages_and_unchanged_text_pass_through():
    user = MessageEvent(
        source="user",
        llm_message=Message(role="user", content=[TextContent(text="hi")]),
    )
    assert filter_outward_text(user, _upper) is user
    same = _agent_message(TextContent(text="SAME"))
    assert filter_outward_text(same, _upper) is same


def test_finish_message_is_filtered():
    event = ActionEvent(
        thought=[TextContent(text="wrapping up")],
        thinking_blocks=[ThinkingBlock(thinking="t", signature="s")],
        action=FinishAction(message="all done"),
        tool_name="finish",
        tool_call_id="tc1",
        tool_call=MessageToolCall(
            id="tc1", name="finish", arguments="{}", origin="completion"
        ),
        llm_response_id="r1",
        source="agent",
    )

    filtered = filter_outward_text(event, _upper)

    assert isinstance(filtered, ActionEvent)
    assert isinstance(filtered.action, FinishAction)
    assert filtered.action.message == "ALL DONE"
    assert filtered.thought == event.thought


def test_conversation_stores_the_filtered_answer(tmp_path: Path):
    agent = Agent(
        llm=TestLLM.from_messages(
            [Message(role="assistant", content=[TextContent(text="ðŸ‘ fixed")])],
            model="test-model",
        ),
        tools=[],
        include_default_tools=[],
    )
    conversation = LocalConversation(
        agent=agent,
        workspace=tmp_path,
        persistence_dir=tmp_path / "conversation",
        delete_on_close=True,
    )
    seen: list[str] = []

    def repair(text: str) -> str:
        seen.append(text)
        return text.replace("ðŸ‘", "👍")

    conversation.set_outward_text_filter(repair)
    conversation.send_message("fix it")
    conversation.run()

    answers = [
        e
        for e in conversation.state.events
        if isinstance(e, MessageEvent) and e.source == "agent"
    ]
    assert seen == ["ðŸ‘ fixed"]
    assert answers[-1].llm_message.content[0].text == "👍 fixed"  # type: ignore[union-attr]
    conversation.close()
