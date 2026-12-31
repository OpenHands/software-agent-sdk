"""Verify conversation recovery across damaged event files."""

import json
import uuid
from pathlib import Path

import pytest

from openhands.sdk.agent import Agent
from openhands.sdk.conversation import Conversation, LocalConversation
from openhands.sdk.conversation.event_store import UNREADABLE_EVENT_FILE_CODE
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import SystemPromptEvent
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.testing import TestLLM


def _agent(replies: list[str]) -> Agent:
    return Agent(
        llm=TestLLM.from_messages(
            [Message(role="assistant", content=[TextContent(text=r)]) for r in replies]
        ),
        tools=[],
    )


def _open(tmp_path: Path, cid: uuid.UUID, replies: list[str]) -> LocalConversation:
    conversation = Conversation(
        agent=_agent(replies),
        workspace=str(tmp_path / "ws"),
        persistence_dir=str(tmp_path / "persist"),
        conversation_id=cid,
        delete_on_close=False,
    )
    assert isinstance(conversation, LocalConversation)
    return conversation


@pytest.mark.parametrize(
    "damage", ["{not json", "", None], ids=["corrupt", "empty", "missing"]
)
def test_conversation_resumes_over_damaged_event_file(
    tmp_path: Path, damage: str | None
):
    cid = uuid.uuid4()
    persist_dir = tmp_path / "persist"
    first = _open(tmp_path, cid, ["first answer", "second answer"])
    first.send_message("first")
    first.run()
    first.send_message("second")
    first.run()
    ids_before = [e.id for e in first.state.events]
    first.close()

    files = sorted(persist_dir.rglob("events/event-*.json"))
    assert len(files) == len(ids_before)
    damaged_index = len(files) // 2
    damaged = files[damaged_index]
    expected_ids = ids_before.copy()
    if damage is None:
        damaged.unlink()
        del expected_ids[damaged_index]
    else:
        damaged.write_text(damage)

    resumed = _open(tmp_path, cid, ["third answer"])
    try:
        events_after = list(resumed.state.events)
        assert [e.id for e in events_after] == expected_ids
        if damage is not None:
            stand_in = events_after[damaged_index]
            assert isinstance(stand_in, ConversationErrorEvent)
            assert stand_in.code == UNREADABLE_EVENT_FILE_CODE

        # The resumed conversation keeps working and persists new events.
        resumed.send_message("third")
        resumed.run()
        assert resumed.state.events[-1].id not in ids_before
    finally:
        resumed.close()


def test_conversation_resumes_when_stored_system_prompt_names_unknown_tool(
    tmp_path: Path,
):
    """The stored system prompt lists a tool whose class no longer exists
    (its custom module is gone). The prompt is still read, not replaced by a
    stand-in, so the conversation is not mistaken for one that lost it."""
    cid = uuid.uuid4()
    first = _open(tmp_path, cid, ["first answer"])
    first.send_message("first")
    first.run()
    ids_before = [e.id for e in first.state.events]
    first.close()

    prompt_file = sorted((tmp_path / "persist").rglob("events/event-*.json"))[0]
    stored = json.loads(prompt_file.read_text())
    assert stored["kind"] == "SystemPromptEvent"
    kept = [t["title"] for t in stored["tools"]]
    stored["tools"].append({**stored["tools"][0], "kind": "QaGoneTool"})
    prompt_file.write_text(json.dumps(stored))

    resumed = _open(tmp_path, cid, ["second answer"])
    try:
        prompt = resumed.state.events[0]
        assert isinstance(prompt, SystemPromptEvent)
        assert prompt.id == ids_before[0]
        assert [t.name for t in prompt.tools] == kept

        resumed.send_message("second")
        resumed.run()
        ids_after = [e.id for e in resumed.state.events]
        assert ids_after[: len(ids_before)] == ids_before
        assert len(set(ids_after)) == len(ids_after)
        assert resumed.state.execution_status == ConversationExecutionStatus.FINISHED
    finally:
        resumed.close()
