"""Tests for the flat file toolset (read, edit, write, glob, grep)."""

import base64
import os
from pathlib import Path
from uuid import uuid4

import pytest
from pydantic import SecretStr

from openhands.sdk.agent import Agent
from openhands.sdk.context.agent_context import AgentContext
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.state import ConversationState
from openhands.sdk.event import ActionEvent, ObservationEvent
from openhands.sdk.llm import LLM, ImageContent, Message, MessageToolCall, TextContent
from openhands.sdk.skills import PathTrigger, Skill
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import Tool, resolve_tool
from openhands.sdk.workspace import LocalWorkspace
from openhands.tools.file import (
    FileToolSet,
    FlatFileEditAction,
    FlatFileEditObservation,
    FlatFileEditTool,
    FlatFileReadAction,
    FlatFileReadObservation,
    FlatFileReadTool,
    FlatFileWriteAction,
    FlatFileWriteObservation,
    FlatFileWriteTool,
)
from openhands.tools.preset import get_flat_file_agent, get_flat_file_tools


_MINIMAL_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


def _conv_state(tmp_path: Path, *, vision: bool = False) -> ConversationState:
    llm = LLM(
        model="gpt-4o" if vision else "test-model",
        api_key=SecretStr("test-key"),
        usage_id="test-llm",
    )
    agent = Agent(llm=llm, tools=[], include_default_tools=[])
    return ConversationState.create(
        id=uuid4(),
        agent=agent,
        workspace=LocalWorkspace(working_dir=str(tmp_path)),
    )


def test_file_read_text_and_pagination(tmp_path: Path) -> None:
    target = tmp_path / "sample.py"
    target.write_text("line1\nline2\nline3\nline4\nline5\n", encoding="utf-8")

    read_tool = FlatFileReadTool.create(_conv_state(tmp_path))[0]

    full = read_tool(FlatFileReadAction(path="sample.py"))
    assert isinstance(full, FlatFileReadObservation)
    assert not full.is_error
    assert full.total_lines == 5
    assert not full.is_truncated
    assert "     1\tline1" in full.text
    assert "     5\tline5" in full.text

    sliced = read_tool(FlatFileReadAction(path=str(target), offset=2, limit=2))
    assert isinstance(sliced, FlatFileReadObservation)
    assert not sliced.is_error
    assert sliced.is_truncated
    assert sliced.lines_shown == (2, 3)
    assert "     2\tline2" in sliced.text
    assert "     3\tline3" in sliced.text
    assert "line4" not in sliced.text
    assert "offset=4" in sliced.text


def test_file_read_empty_file_and_edge_errors(tmp_path: Path) -> None:
    empty = tmp_path / "empty.txt"
    empty.write_text("", encoding="utf-8")
    binary = tmp_path / "blob.bin"
    binary.write_bytes(b"\x00\x01\x02\xff\xfe\xfd" * 32)

    read_tool = FlatFileReadTool.create(_conv_state(tmp_path))[0]

    empty_obs = read_tool(FlatFileReadAction(path="empty.txt"))
    assert not empty_obs.is_error
    assert "empty file" in empty_obs.text

    bad_offset_empty = read_tool(FlatFileReadAction(path="empty.txt", offset=2))
    assert bad_offset_empty.is_error

    missing_obs = read_tool(FlatFileReadAction(path="does_not_exist.py"))
    assert missing_obs.is_error
    assert "not found" in missing_obs.text.lower()

    binary_obs = read_tool(FlatFileReadAction(path="blob.bin"))
    assert binary_obs.is_error
    assert "binary" in binary_obs.text.lower()

    blank_path_obs = read_tool(FlatFileReadAction(path="   "))
    assert blank_path_obs.is_error


@pytest.mark.skipif(os.name == "nt", reason="POSIX-only drive-path rejection check")
def test_file_tools_reject_windows_drive_paths_on_posix(tmp_path: Path) -> None:
    state = _conv_state(tmp_path)
    read_tool = FlatFileReadTool.create(state)[0]
    write_tool = FlatFileWriteTool.create(state)[0]
    edit_tool = FlatFileEditTool.create(state)[0]

    assert read_tool(FlatFileReadAction(path=r"C:\temp\foo.txt")).is_error
    assert write_tool(
        FlatFileWriteAction(path=r"C:\temp\foo.txt", content="x")
    ).is_error
    assert edit_tool(
        FlatFileEditAction(path=r"C:\temp\foo.txt", old_string="a", new_string="b")
    ).is_error
    assert not list(tmp_path.iterdir())


def test_file_read_directory_listing_and_pagination(tmp_path: Path) -> None:
    (tmp_path / "subdir").mkdir()
    (tmp_path / "b.txt").write_text("b", encoding="utf-8")
    (tmp_path / "a.txt").write_text("a", encoding="utf-8")

    read_tool = FlatFileReadTool.create(_conv_state(tmp_path))[0]

    obs = read_tool(FlatFileReadAction(path="."))
    assert isinstance(obs, FlatFileReadObservation)
    assert not obs.is_error
    assert obs.is_directory
    assert obs.total_lines == 3
    assert "a.txt" in obs.text
    assert "subdir/" in obs.text

    page = read_tool(FlatFileReadAction(path=".", offset=2, limit=1))
    assert isinstance(page, FlatFileReadObservation)
    assert not page.is_error
    assert page.is_truncated
    assert page.lines_shown == (2, 2)
    assert "b.txt" in page.text
    assert "a.txt" not in page.text

    past_end = read_tool(FlatFileReadAction(path=".", offset=10))
    assert past_end.is_error

    empty_dir = tmp_path / "empty_dir"
    empty_dir.mkdir()
    empty_obs = read_tool(FlatFileReadAction(path="empty_dir"))
    assert not empty_obs.is_error
    assert "empty directory" in empty_obs.text


def test_file_read_caps_long_lines_and_total_bytes(tmp_path: Path) -> None:
    long_line_file = tmp_path / "minified.js"
    long_line_file.write_text("x" * 5000 + "\n", encoding="utf-8")

    big_file = tmp_path / "big.txt"
    big_file.write_text(
        "".join(f"row-{i:04d}-" + ("a" * 200) + "\n" for i in range(400)),
        encoding="utf-8",
    )

    read_tool = FlatFileReadTool.create(_conv_state(tmp_path))[0]

    minified_obs = read_tool(FlatFileReadAction(path="minified.js"))
    assert not minified_obs.is_error
    assert "[line truncated]" in minified_obs.text

    big_obs = read_tool(FlatFileReadAction(path="big.txt"))
    assert isinstance(big_obs, FlatFileReadObservation)
    assert not big_obs.is_error
    assert big_obs.is_truncated
    assert "50 KB" in big_obs.text


def test_file_read_image_respects_vision_capability(tmp_path: Path) -> None:
    img = tmp_path / "dot.png"
    img.write_bytes(_MINIMAL_PNG)

    vision_tool = FlatFileReadTool.create(_conv_state(tmp_path, vision=True))[0]
    vision_obs = vision_tool(FlatFileReadAction(path="dot.png"))
    assert not vision_obs.is_error
    assert any(isinstance(block, ImageContent) for block in vision_obs.content)

    text_only_tool = FlatFileReadTool.create(_conv_state(tmp_path, vision=False))[0]
    text_only_obs = text_only_tool(FlatFileReadAction(path="dot.png"))
    assert text_only_obs.is_error
    assert "binary" in text_only_obs.text.lower()


def test_file_edit_exact_replace_all_crlf_and_errors(tmp_path: Path) -> None:
    target = tmp_path / "code.py"
    target.write_text("foo = 1\nbar = foo + 1\n", encoding="utf-8")
    edit_tool = FlatFileEditTool.create(_conv_state(tmp_path))[0]

    # Ambiguous without replace_all fails
    ambiguous = edit_tool(
        FlatFileEditAction(path="code.py", old_string="foo", new_string="baz")
    )
    assert ambiguous.is_error
    assert "2 occurrences" in ambiguous.text
    assert target.read_text(encoding="utf-8") == "foo = 1\nbar = foo + 1\n"

    # Unique replacement succeeds
    unique = edit_tool(
        FlatFileEditAction(path="code.py", old_string="foo = 1", new_string="foo = 2")
    )
    assert isinstance(unique, FlatFileEditObservation)
    assert not unique.is_error
    assert unique.replacements_made == 1
    assert target.read_text(encoding="utf-8") == "foo = 2\nbar = foo + 1\n"

    # replace_all replaces every occurrence
    replaced_all = edit_tool(
        FlatFileEditAction(
            path="code.py", old_string="foo", new_string="baz", replace_all=True
        )
    )
    assert isinstance(replaced_all, FlatFileEditObservation)
    assert not replaced_all.is_error
    assert replaced_all.replacements_made == 2
    assert target.read_text(encoding="utf-8") == "baz = 2\nbar = baz + 1\n"

    # CRLF file edited with LF old_string preserves CRLF endings
    crlf = tmp_path / "win.txt"
    crlf.write_bytes(b"alpha\r\nbeta\r\ngamma\r\n")
    crlf_obs = edit_tool(
        FlatFileEditAction(
            path="win.txt", old_string="alpha\nbeta", new_string="alpha\nBETA"
        )
    )
    assert not crlf_obs.is_error
    assert crlf.read_bytes() == b"alpha\r\nBETA\r\ngamma\r\n"

    # Error cases
    assert edit_tool(
        FlatFileEditAction(path="code.py", old_string="", new_string="x")
    ).is_error
    assert edit_tool(
        FlatFileEditAction(path="code.py", old_string="baz", new_string="baz")
    ).is_error
    assert edit_tool(
        FlatFileEditAction(path="code.py", old_string="missing", new_string="x")
    ).is_error
    assert edit_tool(
        FlatFileEditAction(path="missing.py", old_string="a", new_string="b")
    ).is_error
    assert edit_tool(
        FlatFileEditAction(path=".", old_string="a", new_string="b")
    ).is_error


def test_file_write_create_overwrite_and_errors(tmp_path: Path) -> None:
    write_tool = FlatFileWriteTool.create(_conv_state(tmp_path))[0]

    created = write_tool(
        FlatFileWriteAction(path="nested/dir/new.py", content="print('hi')\n")
    )
    assert isinstance(created, FlatFileWriteObservation)
    assert not created.is_error
    assert created.is_new_file
    assert created.old_content is None
    assert (tmp_path / "nested/dir/new.py").read_text(encoding="utf-8") == (
        "print('hi')\n"
    )

    updated = write_tool(
        FlatFileWriteAction(path="nested/dir/new.py", content="print('bye')\n")
    )
    assert isinstance(updated, FlatFileWriteObservation)
    assert not updated.is_error
    assert not updated.is_new_file
    assert updated.old_content == "print('hi')\n"
    assert updated.new_content == "print('bye')\n"

    dir_err = write_tool(FlatFileWriteAction(path="nested/dir", content="x"))
    assert dir_err.is_error


def test_file_tool_set_expands_flat_tools_and_schemas(tmp_path: Path) -> None:
    state = _conv_state(tmp_path)

    full = resolve_tool(Tool(name=FileToolSet.name), state)
    assert [t.name for t in full] == ["read", "edit", "write", "glob", "grep"]

    no_search = resolve_tool(
        Tool(name=FileToolSet.name, params={"include_search": False}), state
    )
    assert [t.name for t in no_search] == ["read", "edit", "write"]

    for tool in full:
        schema = tool.to_openai_tool()["function"].get("parameters")
        assert isinstance(schema, dict)
        props = schema["properties"]
        assert "command" not in props, (
            f"flat tool {tool.name!r} should not have a polymorphic command field"
        )


def test_file_tool_set_cross_tool_locking(tmp_path: Path) -> None:
    state = _conv_state(tmp_path)
    read_tool = FlatFileReadTool.create(state)[0]
    edit_tool = FlatFileEditTool.create(state)[0]
    write_tool = FlatFileWriteTool.create(state)[0]

    rel_read = read_tool.declared_resources(FlatFileReadAction(path="a.py"))
    abs_edit = edit_tool.declared_resources(
        FlatFileEditAction(path=str(tmp_path / "a.py"), old_string="x", new_string="y")
    )
    abs_write = write_tool.declared_resources(
        FlatFileWriteAction(path=str(tmp_path / "a.py"), content="z")
    )
    other_read = read_tool.declared_resources(FlatFileReadAction(path="b.py"))

    assert rel_read.declared and abs_edit.declared and abs_write.declared
    assert rel_read.keys == abs_edit.keys == abs_write.keys
    assert rel_read.keys != other_read.keys


def test_file_tool_set_triggers_path_rules_and_coexists_with_gemini(
    tmp_path: Path,
) -> None:
    # Importing gemini tools alongside FileToolSet must keep both usable.
    from openhands.tools.gemini import EditTool as GeminiEditTool

    assert GeminiEditTool.name == "edit"
    assert FileToolSet.name == "file_tool_set"

    rule = Skill(
        name="py-style",
        content="Follow PEP 8.",
        trigger=PathTrigger(paths=["src/**/*.py"]),
    )
    agent = Agent(
        llm=TestLLM.from_messages(
            [Message(role="assistant", content=[TextContent(text="done")])],
            model="test-model",
        ),
        tools=[Tool(name=FileToolSet.name)],
        include_default_tools=[],
        agent_context=AgentContext(skills=[rule]),
    )
    conv = LocalConversation(
        agent=agent,
        workspace=tmp_path,
        persistence_dir=tmp_path / "conv",
        delete_on_close=True,
    )
    try:
        conv._ensure_agent_ready()
        assert {"read", "edit", "write", "glob", "grep"} <= set(agent.tools_map.keys())
        assert "file_editor" not in agent.tools_map

        target = tmp_path / "src" / "app.py"
        action_event = ActionEvent(
            thought=[TextContent(text="write file")],
            action=FlatFileWriteAction(path=str(target), content="x = 1\n"),
            tool_name="write",
            tool_call_id="tc1",
            tool_call=MessageToolCall(
                id="tc1", name="write", arguments="{}", origin="completion"
            ),
            llm_response_id="r1",
            source="agent",
        )
        with conv._state:
            conv._on_event(action_event)

        obs_event = ObservationEvent(
            observation=FlatFileWriteObservation.from_text(
                text="Created file", path=str(target), is_new_file=True
            ),
            action_id=action_event.id,
            tool_name="write",
            tool_call_id="tc1",
        )
        with conv._state:
            conv._on_event(obs_event)

        persisted = next(
            e
            for e in conv.state.events
            if isinstance(e, ObservationEvent) and e.action_id == action_event.id
        )
        assert any("Follow PEP 8." in c.text for c in persisted.extended_content)
        assert conv._state.activated_path_rules == ["py-style"]
    finally:
        conv.close()


def test_flat_file_preset_helpers() -> None:
    tools = get_flat_file_tools(enable_browser=False, enable_sub_agents=True)
    assert [t.name for t in tools] == [
        "terminal",
        "file_tool_set",
        "task_tracker",
        "task_tool_set",
    ]

    llm = LLM(model="test-model", usage_id="test-llm")
    agent = get_flat_file_agent(llm=llm, cli_mode=True)
    assert [t.name for t in agent.tools] == [
        "terminal",
        "file_tool_set",
        "task_tracker",
    ]

    lean_agent = get_flat_file_agent(
        llm=LLM(model="test-model", usage_id="test-lean", max_input_tokens=262144),
        cli_mode=True,
        concise_prompt=True,
        enable_task_tracker=False,
        include_security_risk_prediction=False,
        include_action_summary=False,
        include_default_tools=[],
        working_dir="/workspace/demo",
    )
    assert [t.name for t in lean_agent.tools] == ["terminal", "file_tool_set"]
    assert lean_agent.include_security_risk_prediction is False
    assert lean_agent.include_action_summary is False
    assert lean_agent.include_default_tools == []
    assert "Working directory: /workspace/demo" in lean_agent.static_system_message
    assert "Prefer dedicated tools" in lean_agent.static_system_message
    from openhands.sdk.context.condenser import LLMSummarizingCondenser

    assert isinstance(lean_agent.condenser, LLMSummarizingCondenser)
    assert lean_agent.condenser.max_tokens == int(262144 * 0.80)
    assert lean_agent.condenser.max_size == 600


def test_file_tool_set_event_round_trip_serialization() -> None:
    from openhands.sdk.tool import Action, Observation

    actions = [
        FlatFileReadAction(path="a.py", offset=1, limit=50),
        FlatFileEditAction(
            path="a.py", old_string="x", new_string="y", replace_all=True
        ),
        FlatFileWriteAction(path="b.py", content="hello\n"),
    ]
    for action in actions:
        restored = Action.model_validate_json(action.model_dump_json())
        assert type(restored) is type(action)
        assert restored == action

    observations = [
        FlatFileReadObservation.from_text(
            text="1\tx", path="/tmp/a.py", total_lines=1, lines_shown=(1, 1)
        ),
        FlatFileEditObservation.from_text(
            text="edited",
            path="/tmp/a.py",
            replacements_made=1,
            old_content="x",
            new_content="y",
        ),
        FlatFileWriteObservation.from_text(
            text="created",
            path="/tmp/b.py",
            is_new_file=True,
            new_content="hello\n",
        ),
    ]
    for obs in observations:
        restored_obs = Observation.model_validate_json(obs.model_dump_json())
        assert type(restored_obs) is type(obs)
        assert restored_obs == obs


def test_file_edit_refuses_binary_and_preserves_cp1252(tmp_path: Path) -> None:
    state = _conv_state(tmp_path)
    read_tool = FlatFileReadTool.create(state)[0]
    edit_tool = FlatFileEditTool.create(state)[0]

    # Binary file containing an ASCII marker must be rejected without modification.
    binary = tmp_path / "payload.bin"
    raw_binary = b"\x00\x01\x02hello_marker\x00\xff\xfe"
    binary.write_bytes(raw_binary)
    bin_obs = edit_tool(
        FlatFileEditAction(
            path="payload.bin", old_string="hello_marker", new_string="changed"
        )
    )
    assert bin_obs.is_error
    assert "binary" in bin_obs.text.lower()
    assert binary.read_bytes() == raw_binary

    # Non-UTF-8 (cp1252) text file must read cleanly and preserve encoding on edit.
    cp1252_file = tmp_path / "legacy.py"
    cp1252_file.write_bytes("café = 1\n".encode("cp1252"))
    read_obs = read_tool(FlatFileReadAction(path="legacy.py"))
    assert not read_obs.is_error
    assert "café = 1" in read_obs.text
    assert "\ufffd" not in read_obs.text

    edit_obs = edit_tool(
        FlatFileEditAction(
            path="legacy.py", old_string="café = 1", new_string="café = 2"
        )
    )
    assert not edit_obs.is_error
    assert cp1252_file.read_bytes() == "café = 2\n".encode("cp1252")


def test_file_edit_and_write_atomic_on_replace_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _conv_state(tmp_path)
    edit_tool = FlatFileEditTool.create(state)[0]
    write_tool = FlatFileWriteTool.create(state)[0]

    target = tmp_path / "important.py"
    target.write_text("original = 1\n", encoding="utf-8")

    def _fail_replace(self: Path, dst: Path) -> Path:
        raise OSError("simulated ENOSPC during replace")

    monkeypatch.setattr(Path, "replace", _fail_replace)

    edit_obs = edit_tool(
        FlatFileEditAction(
            path="important.py", old_string="original = 1", new_string="updated = 2"
        )
    )
    assert edit_obs.is_error
    assert target.read_text(encoding="utf-8") == "original = 1\n"
    assert [p.name for p in tmp_path.iterdir()] == ["important.py"]

    write_obs = write_tool(FlatFileWriteAction(path="important.py", content="wiped\n"))
    assert write_obs.is_error
    assert target.read_text(encoding="utf-8") == "original = 1\n"
    assert [p.name for p in tmp_path.iterdir()] == ["important.py"]


def test_get_default_agent_uses_model_defaults() -> None:
    from openhands.sdk.agent.model_defaults import CONCISE_FLAT_FILE_PROMPT
    from openhands.tools.preset.default import get_default_agent

    ds_agent = get_default_agent(
        llm=LLM(model="deepseek/deepseek-v3.2", usage_id="ds"), cli_mode=True
    )
    assert [t.name for t in ds_agent.tools] == ["terminal", "file_tool_set"]
    assert ds_agent.system_prompt_filename == CONCISE_FLAT_FILE_PROMPT
    assert ds_agent.include_action_summary is False

    claude_agent = get_default_agent(
        llm=LLM(model="claude-sonnet-4-5", usage_id="claude"), cli_mode=True
    )
    assert [t.name for t in claude_agent.tools] == [
        "terminal",
        "file_editor",
        "task_tracker",
    ]
    assert claude_agent.system_prompt_filename == "system_prompt.j2"
    assert claude_agent.include_action_summary is True
