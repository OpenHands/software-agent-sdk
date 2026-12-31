import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from uuid import uuid4

import pytest

from openhands.sdk import Agent, AgentContext, LocalConversation, Tool
from openhands.sdk.event import ObservationEvent, SystemPromptEvent
from openhands.sdk.llm import Message, MessageToolCall
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import (
    Action,
    MemoryRecordingTool,
    Observation,
    ToolCallContext,
    ToolExecutor,
    current_tool_call,
    register_tool,
)
from openhands.tools.record_daily_note import RecordDailyNoteAction, RecordDailyNoteTool
from openhands.tools.record_daily_note.impl import save_note


requires_posix = pytest.mark.skipif(os.name != "posix", reason="POSIX project logs")


def _conversation(root, calls, *, tools=(RecordDailyNoteTool,), load=False):
    reply = Message(
        role="assistant",
        content=[],
        tool_calls=[
            MessageToolCall(
                id=f"call-{i}",
                name=name,
                arguments=json.dumps(args),
                origin="completion",
            )
            for i, (name, args) in enumerate(calls)
        ],
    )
    agent = Agent(
        llm=TestLLM.from_messages([reply]),
        tools=[Tool(name=t.name) for t in tools],
        agent_context=AgentContext(load_memory=load),
        tool_concurrency_limit=4,
    )
    return LocalConversation(agent=agent, workspace=root, visualizer=None)


def _prompt(conversation):
    return next(
        e for e in conversation.state.events if isinstance(e, SystemPromptEvent)
    )


FINISH = ("finish", {"message": "done"})


@requires_posix
def test_daily_note_round_trip(tmp_path, monkeypatch):
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / "home"))
    memory = tmp_path / ".openhands/memory"
    memory.mkdir(parents=True)
    (memory / "MEMORY.md").write_text("Curated fact")
    save = ("record_daily_note", {"note": "Unique daily detail"})
    skipped = ("record_daily_note", {"note": "Never submitted"})
    with closing(_conversation(tmp_path, [save, FINISH, skipped], load=True)) as convo:
        convo.send_message("Record a finding")
        convo.run()
        prompt = _prompt(convo)
        assert "Use record_daily_note" in prompt.system_prompt.text
        assert "append details to today's daily log" not in prompt.system_prompt.text
        assert prompt.dynamic_context is not None
        assert "Curated fact" in prompt.dynamic_context.text
        result = next(
            e.observation
            for e in convo.state.events
            if isinstance(e, ObservationEvent) and e.tool_name == "record_daily_note"
        )
        assert not result.is_error
        (path,) = memory.glob("????-??-??.md")
        assert result.text == f"Saved to .openhands/memory/{path.name}"
        saved = path.read_bytes()
        assert saved.count(b"Unique daily detail") == 1
        assert b"Never submitted" not in saved
        assert convo.rerun_actions()
        assert path.read_bytes() == saved

    with closing(_conversation(tmp_path, [FINISH], tools=(), load=True)) as other:
        other.send_message("Start a new session")
        prompt = _prompt(other)
        assert prompt.dynamic_context is not None
        assert "Curated fact" in prompt.dynamic_context.text
        assert "Unique daily detail" not in prompt.dynamic_context.text
        assert "record_daily_note" not in prompt.system_prompt.text
        assert "append details to today's daily log" in prompt.system_prompt.text


@requires_posix
def test_rejections_do_not_create_files_or_echo_notes(tmp_path):
    notes = ["   ", "secret-token-value", "api_key=example-value", "https://a:b@host/"]
    calls = [("record_daily_note", {"note": note}) for note in notes]
    with closing(_conversation(tmp_path, [*calls, FINISH])) as convo:
        convo.update_secrets({"TOKEN": "secret-token-value"})
        convo.send_message("Record findings")
        convo.run()
        results = [
            e.observation
            for e in convo.state.events
            if isinstance(e, ObservationEvent) and e.tool_name == "record_daily_note"
        ]
        assert len(results) == len(notes)
        assert all(r.is_error and r.text == "Note not saved." for r in results)
        manual = convo.execute_tool(
            "record_daily_note", RecordDailyNoteAction(note="x")
        )
        assert manual.is_error
    assert not (tmp_path / ".openhands/memory").exists()


@requires_posix
def test_concurrent_retries_preserve_bytes_and_distinct_actions(tmp_path):
    directory = tmp_path / ".openhands/memory"
    directory.mkdir(parents=True)
    file = directory / "2026-03-02.md"
    file.write_bytes(b"Previous\r\nnotes")
    base = ToolCallContext(uuid4(), "0", "2026-03-01T22:15:00-03:00")
    contexts = [replace(base, action_id=str(i)) for i in range(6)]
    contexts.append(replace(base, conversation_id=uuid4()))
    with ThreadPoolExecutor(max_workers=4) as pool:
        paths = list(pool.map(lambda c: save_note(tmp_path, "same", c), contexts * 2))
    assert set(paths) == {".openhands/memory/2026-03-02.md"}
    data = file.read_bytes()
    assert data.startswith(b"Previous\r\nnotes\n")
    assert data.count(b"- same ") == len(contexts)
    with pytest.raises(ValueError):
        save_note(tmp_path, "different", base)
    assert file.read_bytes() == data


@pytest.mark.parametrize(
    "target", [".openhands", ".openhands/memory", ".openhands/memory/2026-03-01.md"]
)
@requires_posix
def test_refuse_symlink_destinations(tmp_path, target):
    other = tmp_path / "outside"
    other.mkdir()
    link = tmp_path / target
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(other / "private" if link.suffix else other)
    context = ToolCallContext(uuid4(), "call", "2026-03-01T12:00:00Z")
    with pytest.raises(OSError):
        save_note(tmp_path, "note", context)
    assert link.is_symlink()
    assert not list(other.iterdir())


@requires_posix
def test_failed_write_leaves_no_temporary_file_or_receipt(tmp_path, monkeypatch):
    save = ("record_daily_note", {"note": "new finding"})
    with closing(_conversation(tmp_path, [save, FINISH])) as convo:
        convo.send_message("Record a finding")
        original = os.replace

        def fail_write(src, dst, **kwargs):
            if str(dst).endswith(".md"):
                raise OSError("Private failure details")
            original(src, dst, **kwargs)

        monkeypatch.setattr(os, "replace", fail_write)
        convo.run()
        result = next(
            e.observation
            for e in convo.state.events
            if isinstance(e, ObservationEvent) and e.tool_name == "record_daily_note"
        )
        assert result.is_error
        assert result.text == "Note not saved."
    assert not list((tmp_path / ".openhands/memory").iterdir())


class EvidenceAction(Action):
    note: str
    evidence: list[str]


class EvidenceObservation(Observation):
    pass


class EvidenceExecutor(ToolExecutor[EvidenceAction, EvidenceObservation]):
    def __init__(self):
        self.notes = {}

    def __call__(self, action, conversation=None):
        call = current_tool_call(action)
        if call is None or call.is_replay:
            return EvidenceObservation.from_text("No live action.", is_error=True)
        self.notes.setdefault(call.action_id, (action.note, action.evidence))
        return EvidenceObservation.from_text("Recorded privately")


class EvidenceTool(MemoryRecordingTool[EvidenceAction, EvidenceObservation]):
    @classmethod
    def create(cls, conv_state):
        return [
            cls(
                description="Record one finding and its evidence",
                prompt_guidance="Use evidence to report private findings.",
                action_type=EvidenceAction,
                observation_type=EvidenceObservation,
                executor=EvidenceExecutor(),
            )
        ]


register_tool(EvidenceTool.name, EvidenceTool)


def test_recorder_registration_cannot_redirect_another_tool():
    register_tool(EvidenceTool.name, EvidenceTool)
    with pytest.raises(ValueError, match="Conflicting memory recorder"):
        register_tool(EvidenceTool.name, RecordDailyNoteTool)
    with pytest.raises(TypeError, match="recorder class"):
        register_tool("fixed_evidence", EvidenceTool.create(None)[0])


def test_custom_recorder_is_scoped_to_the_conversation(tmp_path):
    call = ("evidence", {"note": "stale cache", "evidence": ["rebuild passed"]})
    for calls in ([call, FINISH], [FINISH]):
        with closing(_conversation(tmp_path, calls, tools=(EvidenceTool,))) as convo:
            convo.send_message("Try it")
            convo.run()
            prompt = _prompt(convo).system_prompt.text
            assert "Use evidence to report private findings." in prompt
            assert "Use `AGENTS.md` under the repository root" not in prompt
            assert "record_daily_note" not in prompt
            executor = convo.agent.tools_map["evidence"].executor
            assert isinstance(executor, EvidenceExecutor)
            results = [
                e
                for e in convo.state.events
                if isinstance(e, ObservationEvent) and e.tool_name == "evidence"
            ]
            assert len(results) == len(calls) - 1
            assert executor.notes == {
                e.action_id: ("stale cache", ["rebuild passed"]) for e in results
            }
    assert not (tmp_path / ".openhands/memory").exists()


@requires_posix
def test_cannot_select_both_recorders(tmp_path):
    with closing(
        _conversation(tmp_path, [FINISH], tools=(EvidenceTool, RecordDailyNoteTool))
    ) as convo:
        with pytest.raises(ValueError, match="only one memory"):
            convo.send_message("Start")
    with closing(_conversation(tmp_path, [FINISH], tools=(EvidenceTool,))) as convo:
        convo.send_message("Start")
        with pytest.raises(ValueError, match="only one memory"):
            convo.agent.add_runtime_tools(RecordDailyNoteTool.create(convo.state))
