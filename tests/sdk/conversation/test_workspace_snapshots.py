"""Per-turn workspace snapshots: boundaries, interruption and shared workspaces."""

import os
import signal
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest
from pydantic import SecretStr

from openhands.sdk.agent.base import AgentBase
from openhands.sdk.conversation import LocalConversation
from openhands.sdk.conversation.state import (
    ConversationExecutionStatus,
    ConversationState,
)
from openhands.sdk.conversation.types import (
    ConversationCallbackType,
    ConversationTokenCallbackType,
)
from openhands.sdk.conversation.workspace_snapshots import (
    ENABLE_ENV,
    EXCLUDED_DIR_NAMES,
    STORE_DIR,
    WorkspaceSnapshots,
    load_manifest,
    read_turns,
    restore_tree,
)
from openhands.sdk.event.llm_convertible import MessageEvent, SystemPromptEvent
from openhands.sdk.llm import LLM, Message, TextContent


def _llm() -> LLM:
    return LLM(model="gpt-4o-mini", api_key=SecretStr("test-key"), usage_id="test-llm")


class ShellScriptAgent(AgentBase):
    """Runs the shell script of the current user turn, then finishes."""

    scripts: list[str]

    def init_state(
        self, state: ConversationState, on_event: ConversationCallbackType
    ) -> None:
        on_event(
            SystemPromptEvent(
                source="agent", system_prompt=TextContent(text="dummy"), tools=[]
            )
        )

    def step(
        self,
        conversation: LocalConversation,
        on_event: ConversationCallbackType,
        on_token: ConversationTokenCallbackType | None = None,
    ) -> None:
        state = conversation.state
        turn = sum(
            isinstance(e, MessageEvent) and e.source == "user" for e in state.events
        )
        subprocess.run(
            self.scripts[turn - 1],
            shell=True,
            check=True,
            cwd=conversation.workspace.working_dir,
        )
        on_event(
            MessageEvent(
                source="agent",
                llm_message=Message(role="assistant", content=[TextContent(text="ok")]),
            )
        )
        state.transition(ConversationExecutionStatus.FINISHED, "script ran")


def _tree(root: Path) -> dict[str, tuple[bytes, int] | None]:
    """Files (bytes, permission bits) and directories (None) in snapshot scope."""
    found: dict[str, tuple[bytes, int] | None] = {}
    for current, dirs, files in os.walk(root):
        dirs[:] = [
            d
            for d in dirs
            if d not in EXCLUDED_DIR_NAMES and not Path(current, d).is_symlink()
        ]
        base = Path(current)
        for d in dirs:
            found[(base / d).relative_to(root).as_posix()] = None
        for name in files:
            path = base / name
            if path.is_symlink() or name == ".git" or name.endswith(".pyc"):
                continue
            found[path.relative_to(root).as_posix()] = (
                path.read_bytes(),
                path.stat().st_mode & 0o777,
            )
    return found


def _restored(store: Path, manifest: str, tmp_path: Path) -> dict:
    dest = tmp_path / f"restored-{manifest[:12]}"
    restore_tree(store, manifest, dest)
    return _tree(dest)


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """A project with a repository that has no commits, binaries and noise."""
    ws = tmp_path / "workspace" / "project"
    app = ws / "app"
    app.mkdir(parents=True)
    subprocess.run(["git", "init", "-q"], cwd=app, check=True)
    (app / ".git" / "config").write_text(
        '[remote "origin"]\n\turl = https://x-access-token:SECRET-TOKEN@example.com/o/r\n'
    )
    (app / "index.html").write_text("<button>Save</button>\n")
    (app / "style.css").write_text("button { color: red; }\n")
    (app / "logo.png").write_bytes(bytes(range(256)) * 8)
    (app / "notes.txt").write_text("rename me\n")
    (app / "run.sh").write_text("#!/bin/sh\necho hi\n")
    (app / "run.sh").chmod(0o755)
    (app / "node_modules" / "dep").mkdir(parents=True)
    (app / "node_modules" / "dep" / "index.js").write_text("module.exports = 1\n")
    (app / "link.css").symlink_to(app / "style.css")
    return ws


def test_middle_turn_boundaries_are_recovered_byte_for_byte(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv(ENABLE_ENV, "1")
    agent = ShellScriptAgent(
        llm=_llm(),
        tools=[],
        scripts=[
            "printf 'button { color: blue; }\\n' > app/style.css && mkdir app/empty",
            # the middle turn: a shell edit, a rename, a delete, a new binary
            "printf 'button { color: green; }\\n' > app/style.css"
            " && mv app/notes.txt app/renamed.txt && rm app/logo.png"
            " && head -c 4096 /dev/urandom > app/shot.bin"
            " && echo 'x = 1' > app/node_modules/dep/new.js",
            "printf 'button { color: black; }\\n' > app/style.css",
        ],
    )
    conversation = LocalConversation(
        agent=agent,
        workspace=str(workspace),
        persistence_dir=str(tmp_path / "conversations"),
        visualizer=None,
        delete_on_close=False,
    )
    expected = []
    for text in ("make it blue", "make it green", "make it black"):
        conversation.send_message(text)
        expected.append(_tree(workspace))
        conversation.run()
        expected.append(_tree(workspace))
    persistence_dir = conversation.state.persistence_dir
    assert persistence_dir is not None
    store = Path(persistence_dir) / STORE_DIR
    conversation.close()

    turns = read_turns(store)
    assert [turn["turn_index"] for turn in turns] == [1, 2, 3]
    assert all(turn["complete"] and not turn["concurrent"] for turn in turns)
    middle = turns[1]
    start, end = (
        _restored(store, middle["start"], tmp_path),
        _restored(store, middle["end"], tmp_path),
    )
    assert start == expected[2]
    assert end == expected[3]
    assert start["app/style.css"] == (b"button { color: blue; }\n", 0o644)
    assert end["app/style.css"] == (b"button { color: green; }\n", 0o644)
    assert end["app/run.sh"] == (b"#!/bin/sh\necho hi\n", 0o755)
    assert "app/empty" in end and "app/logo.png" not in end
    assert "app/renamed.txt" in end and "app/notes.txt" not in end
    assert _restored(store, turns[2]["end"], tmp_path) == expected[5]

    manifest = load_manifest(store, middle["end"])
    assert manifest["turn_id"] == middle["turn_id"]
    (root,) = manifest["roots"]
    (repository,) = root["repositories"]
    assert repository["path"] == "app" and repository["head"] is None
    assert repository["ref"].startswith("refs/heads/")
    assert "app/node_modules" in root["excluded_dirs"]
    assert root["skipped_symlinks"] == 1
    stored = b"".join(p.read_bytes() for p in store.rglob("*") if p.is_file())
    assert b"SECRET-TOKEN" not in stored
    assert b"module.exports" not in stored


async def test_async_runs_checkpoint_the_same_boundaries(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv(ENABLE_ENV, "1")
    agent = ShellScriptAgent(
        llm=_llm(),
        tools=[],
        scripts=["echo one > app/a.txt", "echo two > app/a.txt"],
    )
    conversation = LocalConversation(
        agent=agent,
        workspace=str(workspace),
        persistence_dir=str(tmp_path / "conversations"),
        visualizer=None,
        delete_on_close=False,
    )
    for text in ("one", "two"):
        conversation.send_message(text)
        await conversation.arun()
    persistence_dir = conversation.state.persistence_dir
    assert persistence_dir is not None
    store = Path(persistence_dir) / STORE_DIR
    conversation.close()

    first, second = read_turns(store)
    assert first["complete"] and second["complete"]
    assert _restored(store, second["start"], tmp_path)["app/a.txt"][0] == b"one\n"
    assert _restored(store, second["end"], tmp_path)["app/a.txt"][0] == b"two\n"


def test_snapshots_are_off_without_the_switch(
    workspace: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.delenv(ENABLE_ENV, raising=False)
    assert WorkspaceSnapshots.from_env(tmp_path / "c" / "id", workspace, "id") is None
    assert not (tmp_path / "c").exists()


def _snapshots(conversations: Path, name: str, root: Path, **kwargs):
    return WorkspaceSnapshots(
        conversations / name / STORE_DIR, [root], name, skip=[conversations], **kwargs
    )


def test_interrupted_turn_is_flagged_and_the_next_turn_is_correct(
    workspace: Path, tmp_path: Path
):
    conversations = tmp_path / "conversations"
    style = workspace / "app" / "style.css"
    first = _snapshots(conversations, "a" * 32, workspace)
    first.note_user_message("t1")
    first.before_step()
    style.write_text("one\n")
    first.after_run()
    first.note_user_message("t2")
    first.before_step()
    style.write_text("two\n")
    del first  # the process dies before the turn ends
    store = conversations / ("a" * 32) / STORE_DIR
    with (store / "journal.jsonl").open("a") as journal:
        journal.write('{"kind": "checkpo')  # torn by the crash

    second = _snapshots(conversations, "a" * 32, workspace)
    second.note_user_message("t3")
    second.before_step()
    style.write_text("three\n")
    second.after_run()

    t1, t2, t3 = read_turns(store)
    assert t1["complete"]
    assert t2["interrupted"] and not t2["complete"]
    assert t2["checkpoints"][-1]["sealed_by"] == "after_interruption"
    assert t3["complete"] and not t3["interrupted"]
    assert _restored(store, t3["start"], tmp_path)["app/style.css"][0] == b"two\n"
    assert _restored(store, t3["end"], tmp_path)["app/style.css"][0] == b"three\n"


def test_process_killed_mid_turn(workspace: Path, tmp_path: Path):
    conversations = tmp_path / "conversations"
    name = "b" * 32
    child = textwrap.dedent(
        f"""
        import pathlib, sys, time
        from openhands.sdk.conversation.workspace_snapshots import WorkspaceSnapshots
        conversations = pathlib.Path({str(conversations)!r})
        root = pathlib.Path({str(workspace)!r})
        snaps = WorkspaceSnapshots(
            conversations / {name!r} / "workspace_snapshots", [root], {name!r},
            skip=[conversations],
        )
        snaps.note_user_message("t1")
        snaps.before_step()
        (root / "app" / "style.css").write_text("edited before the kill\\n")
        print("ready", flush=True)
        time.sleep(60)
        """
    )
    process = subprocess.Popen(
        [sys.executable, "-c", child], stdout=subprocess.PIPE, text=True
    )
    assert process.stdout is not None
    assert process.stdout.readline().strip() == "ready"
    process.send_signal(signal.SIGKILL)
    process.wait()

    resumed = _snapshots(conversations, name, workspace)
    resumed.before_step()  # the same turn goes on after the restart
    resumed.after_run()

    (turn,) = read_turns(conversations / name / STORE_DIR)
    assert turn["interrupted"] and not turn["complete"]
    assert turn["start"] is not None and turn["end"] is not None
    end = _restored(conversations / name / STORE_DIR, turn["end"], tmp_path)
    assert end["app/style.css"][0] == b"edited before the kill\n"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads unreadable files")
def test_unreadable_file_makes_the_checkpoint_incomplete(
    workspace: Path, tmp_path: Path
):
    conversations = tmp_path / "conversations"
    secret = workspace / "app" / "private.key"
    secret.write_text("k")
    secret.chmod(0)
    snaps = _snapshots(conversations, "c" * 32, workspace)
    snaps.note_user_message("t1")
    snaps.before_step()
    snaps.after_run()
    secret.chmod(0o600)
    snaps.note_user_message("t2")
    snaps.before_step()
    snaps.after_run()

    t1, t2 = read_turns(conversations / ("c" * 32) / STORE_DIR)
    assert not t1["complete"]
    (root,) = load_manifest(conversations / ("c" * 32) / STORE_DIR, t1["start"])[
        "roots"
    ]
    assert root["errors"] == [{"path": "app/private.key", "error": "PermissionError"}]
    assert t2["complete"]


def test_store_budget_flags_files_it_could_not_keep(workspace: Path, tmp_path: Path):
    conversations = tmp_path / "conversations"
    (workspace / "app" / "big.bin").write_bytes(os.urandom(64 << 10))
    snaps = _snapshots(conversations, "d" * 32, workspace, max_bytes=16 << 10)
    snaps.note_user_message("t1")
    snaps.before_step()
    snaps.after_run()

    (turn,) = read_turns(conversations / ("d" * 32) / STORE_DIR)
    assert not turn["complete"]
    root = load_manifest(conversations / ("d" * 32) / STORE_DIR, turn["start"])[
        "roots"
    ][0]
    assert {"path": "app/big.bin", "error": "store_budget_exceeded"} in root["errors"]


def _changed_files(store: Path, turn: dict, tmp_path: Path) -> set[str]:
    start = _restored(store, turn["start"], tmp_path)
    end = _restored(store, turn["end"], tmp_path)
    return {p for p in start.keys() | end.keys() if start.get(p) != end.get(p)}


def test_conversations_taking_turns_on_one_workspace_are_attributed(
    workspace: Path, tmp_path: Path
):
    conversations = tmp_path / "conversations"
    a = _snapshots(conversations, "a" * 32, workspace)
    b = _snapshots(conversations, "b" * 32, workspace)
    a.note_user_message("a1")
    a.before_step()
    (workspace / "app" / "a.txt").write_text("from a\n")
    a.after_run()
    b.note_user_message("b1")
    b.before_step()
    (workspace / "app" / "b.txt").write_text("from b\n")
    b.after_run()

    (a1,) = read_turns(conversations / ("a" * 32) / STORE_DIR)
    (b1,) = read_turns(conversations / ("b" * 32) / STORE_DIR)
    assert a1["complete"] and not a1["concurrent"]
    assert b1["complete"] and not b1["concurrent"]
    assert _changed_files(conversations / ("a" * 32) / STORE_DIR, a1, tmp_path) == {
        "app/a.txt"
    }
    assert _changed_files(conversations / ("b" * 32) / STORE_DIR, b1, tmp_path) == {
        "app/b.txt"
    }


def test_overlapping_turns_on_one_workspace_are_flagged(
    workspace: Path, tmp_path: Path
):
    conversations = tmp_path / "conversations"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    a = _snapshots(conversations, "a" * 32, workspace)
    b = _snapshots(conversations, "b" * 32, workspace)
    c = _snapshots(conversations, "c" * 32, elsewhere)
    a.note_user_message("a1")
    a.before_step()
    b.note_user_message("b1")
    b.before_step()
    c.note_user_message("c1")
    c.before_step()
    (workspace / "app" / "b.txt").write_text("from b\n")
    b.after_run()
    (workspace / "app" / "a.txt").write_text("from a\n")
    time.sleep(0.01)
    a.after_run()
    c.after_run()

    (a1,) = read_turns(conversations / ("a" * 32) / STORE_DIR)
    (b1,) = read_turns(conversations / ("b" * 32) / STORE_DIR)
    (c1,) = read_turns(conversations / ("c" * 32) / STORE_DIR)
    assert [p["conversation"] for p in a1["concurrent"]] == ["b" * 32]
    assert [p["conversation"] for p in b1["concurrent"]] == ["a" * 32]
    assert b1["concurrent"][0]["still_open"] and b1["concurrent"][0]["same_process"]
    assert not c1["concurrent"]
    # the shared tree shows both conversations' files in a's turn: the flag is
    # what tells a reader that a's diff is not a's alone
    assert _changed_files(conversations / ("a" * 32) / STORE_DIR, a1, tmp_path) == {
        "app/a.txt",
        "app/b.txt",
    }


def test_unchanged_turns_add_no_file_objects(workspace: Path, tmp_path: Path):
    conversations = tmp_path / "conversations"
    snaps = _snapshots(conversations, "e" * 32, workspace)
    store = conversations / ("e" * 32) / STORE_DIR
    snaps.note_user_message("t1")
    snaps.before_step()
    snaps.after_run()
    objects = sorted(p.name for p in (store / "objects").rglob("*") if p.is_file())
    snaps.note_user_message("t2")
    snaps.before_step()
    snaps.after_run()

    t1, t2 = read_turns(store)
    assert (
        sorted(p.name for p in (store / "objects").rglob("*") if p.is_file()) == objects
    )
    tree = load_manifest(store, t1["end"])["roots"][0]["tree"]
    assert load_manifest(store, t2["end"])["roots"][0]["tree"] == tree
