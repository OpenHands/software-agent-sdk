"""``MessageEvent.sender_kind``: what a message from another conversation is,
and the migration that gives it to events saved before the field existed."""

import pytest

from openhands.sdk.agent import Agent
from openhands.sdk.conversation import Conversation
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.event import Event, MessageEvent
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.testing import TestLLM


SENDER = "conversation:" + "ab" * 16


def _saved(sender: str | None, *texts: str) -> dict:
    """A MessageEvent as an older server saved it: no ``sender_kind``."""
    event = MessageEvent(
        source="user",
        llm_message=Message(role="user", content=[TextContent(text="x")]),
    )
    data = event.model_dump(mode="json")
    data["llm_message"]["content"] = [{"type": "text", "text": t} for t in texts]
    data["sender"] = sender
    data.pop("sender_kind", None)
    return data


@pytest.mark.parametrize(
    ("header", "kind"),
    [
        (
            "[Sent by [Docs](conversation:abab), another conversation, …]",
            "agent_message",
        ),
        ("[Update from [Docs](conversation:abab), a conversation in …]", "update"),
        ("[Reply in [Docs](conversation:abab), a conversation in …]", "reply_to_user"),
        ("[Message from the user in [Docs](conversation:abab), …]", "user_message"),
        ("[Reaction from the user in [Docs](conversation:abab), …]", "user_reaction"),
        ("[Paused by the user: [Docs](conversation:abab), …]", "paused"),
    ],
)
def test_an_older_event_gets_its_kind_from_its_header(header, kind):
    event = Event.model_validate(_saved(SENDER, header, "Body"))

    assert isinstance(event, MessageEvent)
    assert event.sender_kind == kind
    # Nothing else changes: the agent reads exactly what it read before.
    assert [c.text for c in event.llm_message.content] == [header, "Body"]  # type: ignore[union-attr]


@pytest.mark.parametrize(
    ("sender", "text"),
    [
        (None, "[Sent by me, the user, typing a bracket]"),
        ("goal", "[Update from the goal loop]"),
        (SENDER, "A child's task, with no header"),
    ],
)
def test_other_messages_get_no_kind(sender, text):
    event = Event.model_validate(_saved(sender, text))

    assert isinstance(event, MessageEvent)
    assert event.sender_kind is None


def test_a_saved_kind_round_trips():
    event = MessageEvent(
        source="user",
        llm_message=Message(role="user", content=[TextContent(text="Hi")]),
        sender=SENDER,
        sender_kind="update",
    )

    again = Event.model_validate_json(event.model_dump_json())

    assert isinstance(again, MessageEvent)
    assert again.sender_kind == "update"


def test_message_parked_during_a_step_keeps_its_sender_kind(tmp_path):
    """A message queued while a step holds the state lock keeps its kind."""
    agent = Agent(llm=TestLLM.from_messages([]), tools=[])
    convo = Conversation(
        agent=agent, persistence_dir=str(tmp_path), workspace=str(tmp_path)
    )
    assert isinstance(convo, LocalConversation)

    convo._step_holds_state_lock = True
    convo.send_message(
        "[Update from worker]", sender="conversation:abc", sender_kind="update"
    )
    assert len(convo._inbox) == 1

    convo._step_holds_state_lock = False
    convo._drain_inbox()

    saved = [
        e
        for e in convo.state.events
        if isinstance(e, MessageEvent) and e.sender == "conversation:abc"
    ]
    assert [e.sender_kind for e in saved] == ["update"]
