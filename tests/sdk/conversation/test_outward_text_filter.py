"""Tests for the outward text filter: the agent's terminal text (plain
answers and the finish message) can be rewritten before it is stored."""

import asyncio
import json
from pathlib import Path

import pytest

from openhands.sdk.agent import Agent
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.outward_text import filter_outward_message
from openhands.sdk.event import MessageEvent
from openhands.sdk.llm import Message, MessageToolCall, TextContent, ThinkingBlock
from openhands.sdk.testing import TestLLM


def _upper(text: str) -> str:
    return text.upper()


def _never_finish(_name: str) -> bool:
    return False


def _finish_call(arguments: str) -> MessageToolCall:
    return MessageToolCall(
        id="tc1", name="finish", arguments=arguments, origin="completion"
    )


def test_answer_text_parts_are_filtered_and_the_rest_kept():
    message = Message(
        role="assistant",
        content=[TextContent(text="done"), TextContent(text="  ")],
    )

    filtered = filter_outward_message(message, _upper, _never_finish)

    assert [c.text for c in filtered.content] == ["DONE", "  "]  # type: ignore[union-attr]


def test_unchanged_text_passes_through():
    same = Message(role="assistant", content=[TextContent(text="SAME")])
    assert filter_outward_message(same, _upper, _never_finish) is same


def test_finish_message_is_filtered_and_the_thought_kept():
    message = Message(
        role="assistant",
        content=[TextContent(text="wrapping up")],
        thinking_blocks=[ThinkingBlock(thinking="t", signature="s")],
        tool_calls=[_finish_call('{"message": "all done", "extra": 1}')],
    )

    filtered = filter_outward_message(message, _upper, lambda n: n == "finish")

    assert filtered.tool_calls is not None
    assert json.loads(filtered.tool_calls[0].arguments) == {
        "message": "ALL DONE",
        "extra": 1,
    }
    assert filtered.content == message.content
    assert filtered.thinking_blocks == message.thinking_blocks


def test_other_tool_calls_and_unparsable_finish_calls_pass_through():
    other = Message(
        role="assistant",
        content=[TextContent(text="looking")],
        tool_calls=[
            MessageToolCall(
                id="t",
                name="terminal",
                arguments='{"message": "x"}',
                origin="completion",
            )
        ],
    )
    assert filter_outward_message(other, _upper, lambda n: n == "finish") is other
    broken = Message(
        role="assistant", content=[], tool_calls=[_finish_call("{not json")]
    )
    assert filter_outward_message(broken, _upper, lambda n: n == "finish") is broken


@pytest.mark.parametrize("use_arun", [False, True])
def test_conversation_stores_the_filtered_answer(tmp_path: Path, use_arun: bool):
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

    off_loop: list[bool] = []

    def repair(text: str) -> str:
        seen.append(text)
        try:
            asyncio.get_running_loop()
            off_loop.append(False)
        except RuntimeError:
            off_loop.append(True)
        return text.replace("ðŸ‘", "👍")

    conversation.set_outward_text_filter(repair)
    conversation.send_message("fix it")
    if use_arun:
        # arun hands the filter to a worker thread: a filter that blocks
        # (on another model, say) must not run on the event loop.
        asyncio.run(conversation.arun())
    else:
        conversation.run()

    answers = [
        e
        for e in conversation.state.events
        if isinstance(e, MessageEvent) and e.source == "agent"
    ]
    assert seen == ["ðŸ‘ fixed"]
    assert off_loop == [True]
    assert answers[-1].llm_message.content[0].text == "👍 fixed"  # type: ignore[union-attr]
    conversation.close()
