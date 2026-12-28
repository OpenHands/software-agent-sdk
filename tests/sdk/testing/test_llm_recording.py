"""Record a multi-agent run, then replay it with some agents live."""

import asyncio
import contextlib
import json
from pathlib import Path

import pytest

from openhands.sdk import Agent, Conversation, Tool
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.conversation.response_utils import get_agent_final_response
from openhands.sdk.event import Event, LLMConvertibleEvent
from openhands.sdk.llm import LLM, Message, MessageToolCall, TextContent
from openhands.sdk.llm.router.base import RouterLLM
from openhands.sdk.subagent.registry import _reset_registry_for_tests, register_agent
from openhands.sdk.testing import LLMRecording, LLMReplayError, TestLLM
from openhands.sdk.testing.recording import RecordReplayLLM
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


# Writer and writer share a folder on a case-insensitive file system.
@pytest.mark.parametrize("first, second", [("a/b", "a_b"), ("Writer", "writer")])
def test_colliding_agent_names_are_refused(tmp_path, first, second):
    recording = LLMRecording.record(tmp_path)
    recording.wrap(_llm(first, "Hi.")).completion([_user("Hello.")])

    with pytest.raises(ValueError, match="distinct usage_ids"):
        recording.wrap(_llm(second, "Hi.")).completion([_user("Hello.")])


def test_title_generated_during_a_run_takes_its_own_turn(tmp_path, monkeypatch):
    # generate_title defaults to the agent's LLM, and here blocks arun's event loop.
    completion = TestLLM.completion

    async def run(recording: LLMRecording, *replies: str) -> list[str]:
        answer = asyncio.Event()

        async def held(self, *args, **kwargs):
            await answer.wait()
            return completion(self, *args, **kwargs)

        monkeypatch.setattr(TestLLM, "acompletion", held)
        writer = Agent(llm=recording.wrap(_llm("writer", *replies)), tools=[])
        conversation = Conversation(writer, workspace=str(tmp_path), visualizer=None)
        conversation.send_message("Write.")
        running = asyncio.create_task(conversation.arun())
        while not (recording._turns or running.done()):
            await asyncio.sleep(0)
        title = conversation.generate_title()
        answer.set()
        await running
        return [title, get_agent_final_response(conversation.state.events)]

    path = tmp_path / "recording"
    recorded = asyncio.run(run(LLMRecording.record(path), "Title.", "Reply."))
    assert recorded == ["Title.", "Reply."]
    assert asyncio.run(run(LLMRecording.replay(path))) == recorded


def test_check_raises_a_replay_error_that_was_swallowed(recorded):
    recording = LLMRecording.replay(recorded[0])
    critic = recording.wrap(_llm("critic"))
    critic.completion([_user("Review.")])
    recording.check()
    # Hooks and title generation catch every exception.
    with contextlib.suppress(Exception):
        critic.completion([_user("Review again.")])

    with pytest.raises(LLMReplayError, match="no recorded reply"):
        recording.check()


def test_check_raises_for_an_edited_reply_that_does_not_parse(recorded):
    (recorded[0] / "critic" / "001.json").write_text("{", encoding="utf-8")
    recording = LLMRecording.replay(recorded[0])
    with contextlib.suppress(Exception):
        recording.wrap(_llm("critic")).completion([_user("Review.")])

    with pytest.raises(LLMReplayError, match="unreadable reply"):
        recording.check()


def test_live_takes_a_usage_id_that_is_not_a_file_name(tmp_path):
    # Hook LLMs are named agent-hook:<name>.
    recording = LLMRecording.replay(tmp_path, live={"agent-hook:lint"})
    hook = recording.wrap(_llm("agent-hook:lint", "Allow."))
    assert hook.completion([_user("Allow?")]).message == _text("Allow.")
    recording.check()


def test_live_takes_a_single_name(tmp_path):
    recording = LLMRecording.replay(tmp_path, live="critic")
    critic = recording.wrap(_llm("critic", "Fine."))
    assert critic.completion([_user("Review.")]).message == _text("Fine.")
    recording.check()


def test_check_names_a_live_agent_whose_model_never_replied(recorded):
    # A failed sub-agent reaches its parent as a tool result, not an exception.
    recording = LLMRecording.replay(recorded[0], live={"critic"})
    recording.wrap(_llm("writer")).completion([_user("Write.")])
    down = TestLLM.from_messages([RuntimeError("down")], usage_id="critic")
    with pytest.raises(RuntimeError):
        recording.wrap(down).completion([_user("Review.")])

    with pytest.raises(LLMReplayError, match="critic"):
        recording.check()


def test_check_names_a_live_agent_that_never_called_the_model(recorded):
    recording = LLMRecording.replay(recorded[0], live={"critc"})
    recording.wrap(_llm("critic")).completion([_user("Review.")])

    with pytest.raises(LLMReplayError, match="critc"):
        recording.check()


@pytest.mark.parametrize("mode", ["record", "replay"])
def test_check_raises_when_no_wrapped_llm_replied(tmp_path, mode):
    # An agent server rebuilds the agent with a plain LLM.
    recording = getattr(LLMRecording, mode)(tmp_path)
    llm = recording.wrap(_llm("writer"))
    assert type(Agent.model_validate(Agent(llm=llm).model_dump()).llm) is LLM

    with pytest.raises(LLMReplayError, match=f"nothing was {mode}ed"):
        recording.check()


def test_a_wrapped_llm_is_not_wrapped_again(tmp_path):
    recording = LLMRecording.record(tmp_path)
    with pytest.raises(ValueError, match="already wrapped"):
        recording.wrap(recording.wrap(_llm("writer")))


def test_replayed_turns_have_distinct_ids(tmp_path):
    # The stuck detector counts attempts by response ID.
    recorded = LLMRecording.record(tmp_path).wrap(_llm("writer", "One.", "Two."))
    recorded.completion([_user("Go.")])
    recorded.completion([_user("Go.")])

    replayed = LLMRecording.replay(tmp_path).wrap(_llm("writer"))
    ids = [replayed.completion([_user("Go.")]).id for _ in range(2)]
    assert ids == ["writer-001", "writer-002"]


def test_generate_keeps_the_wrapped_llms_api(tmp_path, monkeypatch):
    # An LLM subclass may pick its own API; the recording must not override it.
    monkeypatch.setattr(TestLLM, "uses_responses_api", lambda self: True)
    responses = TestLLM.responses
    calls = []

    def counted(self, *args, **kwargs):
        calls.append(self.usage_id)
        return responses(self, *args, **kwargs)

    monkeypatch.setattr(TestLLM, "responses", counted)
    LLMRecording.record(tmp_path).wrap(_llm("a", "Hi.")).generate([_user("Hello.")])
    assert calls == ["a"]
    assert (tmp_path / "a" / "001.json").is_file()


def _routed_run(
    recording: LLMRecording, workspace: Path, primary: str = "", secondary: str = ""
) -> list[str]:
    """One turn on each route, switched by hand, through a wrapped router."""
    llm = recording.wrap(
        RouterLLM(
            usage_id="lead",
            llms_for_routing={
                "primary": _llm("p", *filter(None, [primary])),
                "secondary": _llm("s", *filter(None, [secondary])),
            },
        )
    )
    assert isinstance(llm, RouterLLM)
    conversation = Conversation(
        agent=Agent(llm=llm, tools=[]), workspace=str(workspace), visualizer=None
    )
    replies = []
    for route in ("primary", "secondary"):
        conversation.switch_routed_llm(route)
        conversation.send_message("Go.")
        conversation.run()
        replies.append(get_agent_final_response(conversation.state.events))
    conversation.resume_auto_llm_routing()
    return replies


def test_a_wrapped_router_stays_a_router_and_records_each_route(tmp_path):
    path = tmp_path / "recording"
    replies = _routed_run(LLMRecording.record(path), tmp_path, "One.", "Two.")
    assert replies == ["One.", "Two."]
    assert sorted(f.relative_to(path).as_posix() for f in path.glob("*/*.json")) == [
        "p/001.json",
        "s/001.json",
    ]
    assert _routed_run(LLMRecording.replay(path), tmp_path) == replies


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


def test_copies_report_the_spend_of_their_wrapped_llm(tmp_path, monkeypatch):
    completion = TestLLM.completion

    def paid(self, *args, **kwargs):
        self.session_for(kwargs.get("call_context")).metrics.add_cost(1.5)
        return completion(self, *args, **kwargs)

    monkeypatch.setattr(TestLLM, "completion", paid)
    llm = LLMRecording.record(tmp_path).wrap(_llm("lead", "Hi.", "Allow."))
    llm.completion([_user("Hello.")])
    # Prompt hooks and the task tool copy the agent's LLM and read its metrics.
    hook = llm.model_copy(update={"usage_id": "hook"})
    hook.reset_metrics()
    hook.completion([_user("Allow?")])

    assert isinstance(hook, RecordReplayLLM)
    assert hook.wrapped.usage_id == "hook"
    assert llm.metrics.accumulated_cost == hook.metrics.accumulated_cost == 1.5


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
