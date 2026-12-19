"""Record a multi-agent run, then replay it with some agents live."""

import asyncio
import json
from pathlib import Path

import pytest

from openhands.sdk import Agent, Conversation, Tool
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.conversation.response_utils import get_agent_final_response
from openhands.sdk.event import Event, LLMConvertibleEvent
from openhands.sdk.llm import LLM, Message, MessageToolCall, TextContent
from openhands.sdk.subagent.registry import _reset_registry_for_tests, register_agent
from openhands.sdk.testing import LLMRecording, LLMReplayError, TestLLM
from openhands.tools.task import TaskToolSet


def _text(text: str) -> Message:
    return Message(role="assistant", content=[TextContent(text=text)])


def _user(text: str) -> Message:
    return Message(role="user", content=[TextContent(text=text)])


def _llm(usage_id: str, *replies: str) -> TestLLM:
    return TestLLM.from_messages([_text(r) for r in replies], usage_id=usage_id)


def _review(
    recording: LLMRecording,
    writer_llm: LLM,
    critic_llm: LLM,
    workspace: Path,
) -> tuple[list[Event], list[Event]]:
    """A writer drafts, a critic reviews the draft, the writer revises."""
    writer = Conversation(
        agent=Agent(llm=recording.wrap(writer_llm), tools=[]),
        workspace=str(workspace),
        visualizer=None,
    )
    critic = Conversation(
        agent=Agent(llm=recording.wrap(critic_llm), tools=[]),
        workspace=str(workspace),
        visualizer=None,
    )
    writer.send_message("Write a haiku about rain.")
    writer.run()
    critic.send_message(get_agent_final_response(writer.state.events))
    critic.run()
    writer.send_message(get_agent_final_response(critic.state.events))
    writer.run()
    return list(writer.state.events), list(critic.state.events)


def _comparable(events: list[Event]) -> tuple[list[str], list[dict]]:
    """The event kinds and the conversation as the model sees it."""
    convertible = [e for e in events if isinstance(e, LLMConvertibleEvent)]
    return [type(e).__name__ for e in events], [
        m.model_dump(mode="json", exclude={"attempt_id"})
        for m in LLMConvertibleEvent.events_to_messages(convertible)
    ]


@pytest.fixture
def recorded(tmp_path: Path) -> tuple[Path, list[Event], list[Event]]:
    path = tmp_path / "recording"
    writer_events, critic_events = _review(
        LLMRecording.record(path),
        _llm("writer", "Rain taps the window", "Rain taps on the glass"),
        _llm("critic", "Make it about glass."),
        tmp_path,
    )
    return path, writer_events, critic_events


def test_record_then_full_replay_reproduces_the_run(recorded, tmp_path):
    path, writer_events, critic_events = recorded
    assert sorted(str(p.relative_to(path)) for p in path.glob("*/*.json")) == [
        "critic/001.json",
        "writer/001.json",
        "writer/002.json",
    ]
    # A turn file holds only the reply.
    turn = json.loads((path / "writer" / "002.json").read_text())
    assert turn == {
        "message": {
            "role": "assistant",
            "content": [{"text": "Rain taps on the glass"}],
        }
    }

    replayed = _review(
        LLMRecording.replay(path), _llm("writer"), _llm("critic"), tmp_path
    )

    assert _comparable(replayed[0]) == _comparable(writer_events)
    assert _comparable(replayed[1]) == _comparable(critic_events)


def test_live_agent_calls_its_model_while_the_others_replay(recorded, tmp_path):
    path, _, _ = recorded
    critic_llm = _llm("critic", "Make it about thunder.")

    replay = LLMRecording.replay(path, live={"critic"})
    writer_events, critic_events = _review(replay, _llm("writer"), critic_llm, tmp_path)

    assert critic_llm.call_count == 1
    assert get_agent_final_response(critic_events) == "Make it about thunder."
    # The writer answers turn by turn from the recording, whatever it is told.
    assert get_agent_final_response(writer_events) == "Rain taps on the glass"


def _replay_without_writer_turn_2(path: Path) -> None:
    (path / "writer" / "002.json").unlink()
    _review(LLMRecording.replay(path), _llm("writer"), _llm("critic"), path.parent)


@pytest.mark.parametrize(
    "start, error, match",
    [
        (lambda path: LLMRecording.replay(path / "missing"), LLMReplayError, "No "),
        (LLMRecording.record, FileExistsError, "already holds"),
        # A replay error inside a run surfaces through ConversationRunError.
        (_replay_without_writer_turn_2, ConversationRunError, "no recorded reply"),
    ],
)
def test_replay_needs_a_recorded_reply_and_record_keeps_one(
    recorded, start, error, match
):
    with pytest.raises(error, match=match):
        start(recorded[0])


def test_replayed_turn_keeps_end_turn(recorded):
    path, _, _ = recorded
    reply = {"message": _text("Still working.").model_dump(mode="json")}
    (path / "critic" / "001.json").write_text(json.dumps(reply | {"end_turn": False}))

    critic = LLMRecording.replay(path).wrap(_llm("critic"))

    reply = critic.completion([_user("Review this.")])
    assert reply.continues_turn
    assert reply.message == _text("Still working.")
    again = LLMRecording.replay(path).wrap(_llm("critic"))
    assert asyncio.run(again.acompletion([_user("Review this.")])) == reply


def test_colliding_agent_names_are_refused(tmp_path):
    recording = LLMRecording.record(tmp_path)
    recording.wrap(_llm("a/b", "Hi.")).completion([_user("Hello.")])

    with pytest.raises(ValueError, match="distinct usage_ids"):
        recording.wrap(_llm("a_b", "Hi.")).completion([_user("Hello.")])


def test_failed_call_does_not_advance_the_turn(tmp_path):
    flaky = TestLLM.from_messages([RuntimeError("down"), _text("Hi.")], usage_id="a")
    llm = LLMRecording.record(tmp_path).wrap(flaky)
    with pytest.raises(RuntimeError):
        llm.completion([_user("Hello.")])
    llm.completion([_user("Hello.")])
    assert [p.name for p in (tmp_path / "a").iterdir()] == ["001.json"]


def _delegate(prompt: str) -> Message:
    return Message(
        role="assistant",
        content=[TextContent(text="")],
        tool_calls=[
            MessageToolCall(
                id="call_1",
                name="task",
                arguments=json.dumps({"prompt": prompt, "subagent_type": "research"}),
                origin="completion",
            )
        ],
    )


@pytest.fixture
def research_agent():
    """A sub-agent named by its own usage_id; it inherits the lead's LLM."""
    _reset_registry_for_tests()
    register_agent(
        name="research",
        factory_func=lambda llm: Agent(
            llm=llm.model_copy(update={"usage_id": "researcher"}), tools=[]
        ),
        description="Answers research questions.",
    )
    yield
    _reset_registry_for_tests()


def _lead_run(recording: LLMRecording, llm: LLM, workspace: Path) -> list[Event]:
    lead = Agent(llm=recording.wrap(llm), tools=[Tool(name=TaskToolSet.name)])
    conversation = Conversation(agent=lead, workspace=str(workspace), visualizer=None)
    conversation.send_message("Which planet is largest?")
    conversation.run()
    return list(conversation.state.events)


def test_sub_agent_copy_forwards_config_and_counts_its_spend_apart(tmp_path):
    # The task tool copies the parent's LLM and resets the copy's metrics.
    llm = LLMRecording.record(tmp_path).wrap(TestLLM.from_messages([]))
    llm.wrapped.metrics.add_cost(1.5)
    sub = llm.model_copy(update={"usage_id": "researcher"})
    sub.reset_metrics()
    assert sub.wrapped.usage_id == "researcher"
    assert sub.wrapped.metrics is not llm.wrapped.metrics
    assert llm.wrapped.metrics.accumulated_cost == 1.5


def test_sub_agent_is_recorded_and_replayed_apart(research_agent, tmp_path):
    path = tmp_path / "recording"
    # The lead and its sub-agent share one scripted model, in call order.
    lead_llm = TestLLM.from_messages(
        [_delegate("Largest planet?"), _text("Jupiter."), _text("It is Jupiter.")],
        usage_id="lead",
    )
    recorded = _lead_run(LLMRecording.record(path), lead_llm, tmp_path)
    assert sorted(p.name for p in path.iterdir()) == ["lead", "researcher"]

    replayed = _lead_run(
        LLMRecording.replay(path), TestLLM.from_messages([], usage_id="lead"), tmp_path
    )
    assert get_agent_final_response(replayed) == "It is Jupiter."
    assert len(replayed) == len(recorded)

    live_researcher = TestLLM.from_messages([_text("Saturn.")], usage_id="lead")
    mixed = _lead_run(
        LLMRecording.replay(path, live={"researcher"}), live_researcher, tmp_path
    )
    # The researcher's live answer reaches the lead, whose reply is replayed.
    assert "Saturn." in json.dumps(_comparable(mixed))
    assert get_agent_final_response(mixed) == "It is Jupiter."
