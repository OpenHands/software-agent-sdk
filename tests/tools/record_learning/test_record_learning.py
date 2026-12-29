import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from contextvars import copy_context
from datetime import timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest

from openhands.sdk import Agent, LocalConversation, Tool
from openhands.sdk.event import ActionEvent, AgentErrorEvent, ObservationEvent
from openhands.sdk.llm import Message, MessageToolCall, TextContent
from openhands.sdk.security.confirmation_policy import AlwaysConfirm
from openhands.sdk.subagent.registry import _reset_registry_for_tests, register_agent
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import ToolCallContext, current_tool_call, register_tool
from openhands.tools.record_learning import (
    DailyMarkdownWriter,
    RecordLearningAction,
    RecordLearningTool,
    bind_learning_writer,
)
from openhands.tools.task import TaskToolSet
from openhands.tools.task.manager import TaskManager


local_posix = pytest.mark.skipif(os.name != "posix", reason="local POSIX writer")


@local_posix
def test_concurrent_retry_and_distinct_actions(tmp_path):
    writer = DailyMarkdownWriter(tmp_path)
    path = tmp_path / ".openhands/memory/2026-12-29.md"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"old log")
    action = RecordLearningAction(note="same note")
    cid = uuid4()
    calls = [ToolCallContext(cid, str(i), "2026-12-29T12:00:00Z") for i in range(8)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        receipts = list(pool.map(lambda c: writer(action, c), calls * 2))
    assert receipts == [".openhands/memory/2026-12-29.md"] * 16
    assert path.read_bytes().startswith(b"old log\n")
    assert path.read_text().count("same note") == 8


def scripted_llm(tool=RecordLearningTool, fields=None, usage_id="test"):
    call = Message(
        role="assistant",
        content=[TextContent(text="")],
        tool_calls=[
            MessageToolCall(
                id="model_call",
                name=tool.name,
                arguments=json.dumps({"note": "private note", **(fields or {})}),
                origin="completion",
            )
        ],
    )
    done = Message(role="assistant", content=[TextContent(text="done")])
    return TestLLM.from_messages([call, done], usage_id=usage_id)


def conversation(root: Path, *, tool=RecordLearningTool, fields=None, **kwargs):
    agent = Agent(
        llm=scripted_llm(tool, fields),
        tools=[Tool(name=tool.name)],
    )
    return LocalConversation(
        agent=agent, workspace=str(root), visualizer=None, **kwargs
    )


def run(conv, tool=RecordLearningTool):
    conv.send_message("record this")
    conv.run()
    action = next(
        e
        for e in conv.state.events
        if isinstance(e, ActionEvent) and e.tool_name == tool.name
    )
    result = next(
        e
        for e in conv.state.events
        if isinstance(e, ObservationEvent) and e.action_id == action.id
    )
    assert current_tool_call() is None
    assert "private note" not in result.observation.text
    return action, result.observation


def test_dispatch_identity_and_private_destination(tmp_path):
    seen = []

    def private(action, context):
        seen.append(context)
        return "private"

    with closing(conversation(tmp_path)) as conv, bind_learning_writer(conv, private):
        event, result = run(conv)
        assert seen == [ToolCallContext(conv.id, event.id, event.timestamp)]
        assert not result.is_error
        assert "private" in result.text
        assert not (tmp_path / ".openhands/memory").exists()


@pytest.mark.parametrize("mode", ["missing", "reject", "failure"])
def test_no_fallback(tmp_path, mode):
    def reject(action, context):
        if mode == "failure":
            raise OSError(action.note)
        return None

    with closing(conversation(tmp_path)) as conv:
        if mode == "missing":
            _, result = run(conv)
        else:
            with bind_learning_writer(conv, reject):
                _, result = run(conv)
        assert result.is_error
        assert not (tmp_path / ".openhands/memory").exists()


@pytest.mark.parametrize(
    "note",
    [
        "  ",
        "a" * 4097,
        "api_key=PRIVATE",
        "password=hunter2",
        "passwd=example",
        "DB_PASS=example",
        "DB_PWD=example",
        "MYSQL_PWD=example",
        "STRIPE_KEY=example",
        "STRIPE_KEY: example",
        "DB_PASS: example",
        '{"DB_PASS": "example"}',
        "BORG_PASSPHRASE=example",
        "gpg --passphrase example",
        '["mysql", "--password", "example"]',
        "REDIS_PASS=example",
        "https://example.org/?subscription_key=example",
        "https://example.org/?token==example",
        "https://example.org/?access-token==example",
        "https://example.org/#token==example",
        "Use `--password example`",
        "--pwd example",
        "session_id=example",
        "https://example.org/?auth_key=example",
        "cache_key=sk-" + "z" * 30,
        "cache_key=ghp_" + "z" * 30,
        "primary_key: ASIA" + "A" * 16,
        "pwd: example",
        "session=example",
        "session_token: example",
        "AKIA" + "Z" * 16,
        "DEPLOY_PRIVATE_KEY=example",
        "https://example.org/?key=example",
        "Use --api-key example",
        "client_secret: example",
        "Use --password example for the demo.",
        "API key: example",
        "-----BEGIN OPENSSH PRIVATE KEY-----",
        "servicePassword: sample",
        "credentials: example",
        "secrets: example",
        "access_token: sample",
        "Staging login: password=example",
        "postgres://admin:example@db/app",
        '{"password": 12345}',
        '{"cookie": "abc"}',
        "Authorization: Bearer PRIVATE",
        "https://user:password@example.com",
    ],
)
def test_rejects_bad_input(tmp_path, note):
    with (
        closing(conversation(tmp_path, fields={"note": note})) as conv,
        bind_learning_writer(conv, DailyMarkdownWriter(tmp_path)),
    ):
        _, result = run(conv)
        assert result.is_error
        assert result.text == "Learning rejected."
        assert not (tmp_path / ".openhands/memory").exists()


@pytest.mark.parametrize(
    "part", [".openhands", ".openhands/memory", ".openhands/memory/2026-12-29.md"]
)
@local_posix
def test_symlinks_rejected(tmp_path, part):
    outside = tmp_path / "outside"
    outside.mkdir()
    link = tmp_path / part
    link.parent.mkdir(parents=True, exist_ok=True)
    link.symlink_to(outside)
    with pytest.raises(OSError):
        DailyMarkdownWriter(tmp_path)(
            RecordLearningAction(note="test"),
            ToolCallContext(uuid4(), "1", "2026-12-29T00:00:00Z"),
        )
    assert not list(outside.iterdir())


@local_posix
def test_append_failure_preserves_existing_file(tmp_path, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("private note")

    writer = DailyMarkdownWriter(tmp_path)
    path = tmp_path / ".openhands/memory/2026-12-29.md"
    path.parent.mkdir(parents=True)
    path.write_text("old")
    monkeypatch.setattr("openhands.tools.record_learning.writer.os.write", fail)
    with pytest.raises(OSError):
        writer(
            RecordLearningAction(note="new"),
            ToolCallContext(uuid4(), "1", "2026-12-29T00:00:00Z"),
        )
    assert list(path.parent.iterdir()) == [path]
    assert path.read_text() == "old"


class EvidenceAction(RecordLearningAction):
    evidence: str


class EvidenceTool(RecordLearningTool):
    action_schema = EvidenceAction


def test_custom_schema_and_destination(tmp_path):
    register_tool(EvidenceTool.name, EvidenceTool)
    workspace = tmp_path / "project"
    workspace.mkdir()

    def save(action, context):
        assert isinstance(action, EvidenceAction)
        (tmp_path / "vault").write_text(action.evidence)
        return "vault"

    with (
        closing(
            conversation(workspace, tool=EvidenceTool, fields={"evidence": "ref1"})
        ) as conv,
        bind_learning_writer(conv, save),
    ):
        _, result = run(conv, EvidenceTool)
        assert not result.is_error
        assert (tmp_path / "vault").read_text() == "ref1"
        assert not (workspace / ".openhands/memory").exists()


@pytest.mark.parametrize("mode", ["fork", "resume"])
def test_binding_does_not_follow_conversation(tmp_path, mode):
    store = tmp_path / "state"
    calls = []

    def private(action, context):
        calls.append(action)
        return "private"

    with (
        closing(conversation(tmp_path, persistence_dir=store)) as parent,
        bind_learning_writer(parent, private),
    ):
        parent.send_message("initial")
        if mode == "fork":
            other = parent.fork()
            # Fork rebuilds the agent from JSON; install a fresh scripted LLM.
            other.switch_llm(scripted_llm(usage_id="fork-test"))
        else:
            parent.close()
            other = conversation(
                tmp_path, persistence_dir=store, conversation_id=parent.id
            )
            assert other.id == parent.id
        with closing(other):
            _, result = run(other)
            assert result.is_error
        assert calls == []
        assert not (tmp_path / ".openhands/memory").exists()


@pytest.mark.parametrize(
    "note", ["private note", "private\nnote", "The password is private note."]
)
def test_registered_secret_is_not_persisted(tmp_path, note):
    with (
        closing(conversation(tmp_path, fields={"note": note})) as conv,
        bind_learning_writer(conv, DailyMarkdownWriter(tmp_path)),
    ):
        conv.state.secret_registry.update_secrets({"TOKEN": "private note"})
        _, result = run(conv)
        assert result.is_error
        assert not (tmp_path / ".openhands/memory").exists()


@local_posix
@pytest.mark.parametrize(
    "note",
    [
        "monkeypatch: reset after tests",
        "tokenizer: upgrade",
        "primary_key: use UUID",
        "The access token is expired.",
        "The password is case-sensitive.",
        "The secret is to clean first",
        "dedup_key: choose stable fields",
        "HTTP session: close after use",
        "sorted(items, key=str.lower)",
        "items.sort(key=len)",
        "session = requests.Session()",
        "token == expected",
        "if token==expected: refresh",
        "sorted(x, key=len)",
        "cache_key=compiler",
        "PWD=/tmp",
        "compiler_pass: optimize",
        "SQLAlchemy session: close after use",
        "partition_key: use tenant_id",
        "cache_key: compiler version",
        "token_count: 512",
        "Cache keys: include compiler version",
    ],
)
def test_stock_writer_returns_relative_path(tmp_path, note):
    with (
        closing(conversation(tmp_path, fields={"note": note})) as conv,
        bind_learning_writer(conv, DailyMarkdownWriter(tmp_path)),
    ):
        event, result = run(conv)
        assert not result.is_error
        path = f".openhands/memory/{event.timestamp[:10]}.md"
        assert result.text == f"Saved: {path}"
        assert note in (tmp_path / path).read_text()


def test_delegation_does_not_inherit_writer(tmp_path, monkeypatch):
    child_results = []
    original = TaskManager._evict_task

    def capture(self, task):
        child_results.extend(
            e.observation
            for e in task.conversation.state.events
            if isinstance(e, ObservationEvent)
            and e.tool_name == RecordLearningTool.name
        )
        original(self, task)

    monkeypatch.setattr(TaskManager, "_evict_task", capture)
    call = Message(
        role="assistant",
        tool_calls=[
            MessageToolCall(
                id="delegate",
                name="task",
                origin="completion",
                arguments=json.dumps(
                    {"prompt": "Save this", "subagent_type": "learner"}
                ),
            )
        ],
    )
    done = Message(role="assistant", content=[TextContent(text="Done.")])
    parent = Agent(
        llm=TestLLM.from_messages([call, done]), tools=[Tool(name=TaskToolSet.name)]
    )
    register_agent(
        name="learner",
        description="Test learner",
        factory_func=lambda llm: Agent(
            llm=scripted_llm(), tools=[Tool(name=RecordLearningTool.name)]
        ),
    )
    try:
        with (
            closing(
                LocalConversation(agent=parent, workspace=tmp_path, visualizer=None)
            ) as conv,
            bind_learning_writer(conv, DailyMarkdownWriter(tmp_path)),
        ):
            conv.send_message("Delegate")
            conv.run()
        assert len(child_results) == 1
        assert child_results[0].is_error
        assert not (tmp_path / ".openhands/memory").exists()
    finally:
        _reset_registry_for_tests()


@local_posix
def test_day_uses_host_timezone_and_original_event_time(tmp_path):
    writer = DailyMarkdownWriter(tmp_path, timezone(timedelta(hours=-8)))
    action = RecordLearningAction(note="midnight")
    for _ in range(2):
        call = ToolCallContext(uuid4(), "same-id", "2026-12-29T01:00:00Z")
        assert writer(action, call) == ".openhands/memory/2026-12-28.md"
    assert (tmp_path / ".openhands/memory/2026-12-28.md").read_text().count(
        "midnight"
    ) == 2


@local_posix
def test_log_limit_preserves_bytes(tmp_path):
    daily = tmp_path / ".openhands/memory/2026-12-29.md"
    daily.parent.mkdir(parents=True)
    original = b"x" * (4 * 1024 * 1024)
    daily.write_bytes(original)
    call = ToolCallContext(uuid4(), "a", "2026-12-29T01:00:00Z")
    assert (
        DailyMarkdownWriter(tmp_path)(RecordLearningAction(note="extra"), call) is None
    )
    assert daily.read_bytes() == original


def test_missing_evidence_does_not_echo_note(tmp_path):
    register_tool(EvidenceTool.name, EvidenceTool)
    calls = []
    with (
        closing(conversation(tmp_path, tool=EvidenceTool)) as conv,
        bind_learning_writer(conv, lambda a, c: calls.append(a)),
    ):
        conv.send_message("record this")
        conv.run()
        error = next(e for e in conv.state.events if isinstance(e, AgentErrorEvent))
        assert "evidence" in error.error
        assert "private note" not in error.error
        assert not calls


def test_expired_binding_cannot_be_reused_by_worker(tmp_path):
    with closing(conversation(tmp_path)) as conv:
        with bind_learning_writer(conv, lambda a, c: "unexpected"):
            worker = copy_context()
        _, result = worker.run(run, conv)
        assert result.is_error


def test_coroutine_is_not_a_receipt(tmp_path):
    async def save():
        return "never awaited"

    with (
        closing(conversation(tmp_path)) as conv,
        bind_learning_writer(conv, lambda a, c: save()),  # pyright: ignore[reportArgumentType]
    ):
        _, result = run(conv)
        assert result.is_error
        assert "Saved" not in result.text


@local_posix
def test_append_keeps_external_append_and_permissions(tmp_path, monkeypatch):
    path = tmp_path / ".openhands/memory/2026-12-29.md"
    path.parent.mkdir(parents=True)
    path.write_text("old\n")
    path.chmod(0o644)
    before = path.stat()
    write = os.write

    def append(fd, data):
        with path.open("a") as other:
            other.write("external\n")
        return write(fd, data)

    monkeypatch.setattr(os, "write", append)
    receipt = DailyMarkdownWriter(tmp_path)(
        RecordLearningAction(note="Cache key: include compiler version"),
        ToolCallContext(uuid4(), "1", "2026-12-29T00:00:00Z"),
    )
    assert receipt
    assert path.read_text().startswith("old\nexternal\n- ")
    assert "Cache key: include compiler version" in path.read_text()
    assert path.stat().st_ino == before.st_ino
    assert stat.S_IMODE(path.stat().st_mode) == 0o644


@local_posix
def test_resume_retries_a_saved_action_without_an_observation(tmp_path):
    store = tmp_path / "state"
    writer = DailyMarkdownWriter(tmp_path)
    with closing(conversation(tmp_path, persistence_dir=store)) as first:
        first.set_confirmation_policy(AlwaysConfirm())
        first.send_message("remember")
        first.run()
        event = next(e for e in first.state.events if isinstance(e, ActionEvent))
        assert isinstance(event.action, RecordLearningAction)
        assert first.decide_pending_actions(approve=True)
        # Simulate a stop after committing the entry, before saving its observation.
        receipt = writer(
            event.action, ToolCallContext(first.id, event.id, event.timestamp)
        )
        assert receipt
        cid = first.id
    with (
        closing(
            conversation(tmp_path, persistence_dir=store, conversation_id=cid)
        ) as resumed,
        bind_learning_writer(resumed, writer),
    ):
        resumed.switch_llm(
            TestLLM.from_messages(
                [Message(role="assistant", content=[TextContent(text="Done.")])],
                usage_id="retry",
            )
        )
        resumed.run()
        result = next(
            e.observation
            for e in resumed.state.events
            if isinstance(e, ObservationEvent) and e.action_id == event.id
        )
        assert result.text == f"Saved: {receipt}"
        assert (tmp_path / receipt).read_text().count("private note") == 1


@pytest.mark.asyncio
async def test_parallel_async_actions_have_their_own_identity(tmp_path):
    calls = [
        MessageToolCall(
            id=str(i),
            name=RecordLearningTool.name,
            arguments=json.dumps({"note": str(i)}),
            origin="completion",
        )
        for i in range(2)
    ]
    llm = TestLLM.from_messages(
        [
            Message(role="assistant", tool_calls=calls),
            Message(role="assistant", content=[TextContent(text="Done.")]),
        ]
    )
    agent = Agent(
        llm=llm, tools=[Tool(name=RecordLearningTool.name)], tool_concurrency_limit=2
    )
    seen = {}

    def save(action, context):
        seen[action.note] = context
        return "ok"

    with (
        closing(
            LocalConversation(agent=agent, workspace=tmp_path, visualizer=None)
        ) as conv,
        bind_learning_writer(conv, save),
    ):
        conv.send_message("remember")
        await conv.arun()
        assert len(seen) == 2
        assert seen == {
            e.action.note: ToolCallContext(conv.id, e.id, e.timestamp)
            for e in conv.state.events
            if isinstance(e, ActionEvent) and isinstance(e.action, RecordLearningAction)
        }
        assert current_tool_call() is None


@local_posix
@pytest.mark.parametrize("failure", ["file", "directory"])
def test_retry_after_sync_failure_does_not_duplicate(tmp_path, monkeypatch, failure):
    path = tmp_path / ".openhands/memory/2026-12-29.md"
    writer = DailyMarkdownWriter(tmp_path)
    context = ToolCallContext(uuid4(), "a", "2026-12-29T12:00:00Z")
    action = RecordLearningAction(note="once")
    sync = os.fsync

    def fail(fd):
        directory = stat.S_ISDIR(os.fstat(fd).st_mode)
        if (
            path.exists()
            and path.stat().st_size
            and directory == (failure == "directory")
        ):
            raise OSError("sync failed")
        sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail)
        with pytest.raises(OSError, match="sync failed"):
            writer(action, context)
    assert writer(action, context)
    assert path.read_text().count("once") == 1


@local_posix
@pytest.mark.parametrize("missing", [1, 4])
def test_retry_completes_partial_tail_without_repeating_note(
    tmp_path, monkeypatch, missing
):
    writer = DailyMarkdownWriter(tmp_path)
    context = ToolCallContext(uuid4(), "a", "2026-12-29T12:00:00Z")
    action = RecordLearningAction(note="one entry")
    write = os.write
    written = False

    def interrupted(fd, data):
        nonlocal written
        if written:
            raise OSError("disk full")
        written = True
        return write(fd, data[:-missing])

    with monkeypatch.context() as patch:
        patch.setattr(os, "write", interrupted)
        with pytest.raises(OSError):
            writer(action, context)
    receipt = writer(action, context)
    assert receipt
    assert writer(action, context) == receipt
    assert (tmp_path / receipt).read_text().count("one entry") == 1


def test_nested_manual_tool_does_not_borrow_action_identity(tmp_path):
    seen = []
    with closing(conversation(tmp_path)) as conv:

        def save(action, context):
            seen.append(context.action_id)
            if len(seen) == 1:
                nested = conv.execute_tool(
                    RecordLearningTool.name, RecordLearningAction(note="manual")
                )
                assert nested.is_error
            return "ok"

        with bind_learning_writer(conv, save):
            event, result = run(conv)
            assert not result.is_error
            assert seen == [event.id]


@local_posix
def test_hard_link_does_not_modify_external_file(tmp_path):
    external = tmp_path / "outside"
    external.write_text("unchanged")
    root = tmp_path / "project"
    path = root / ".openhands/memory/2026-12-29.md"
    path.parent.mkdir(parents=True)
    path.hardlink_to(external)
    with pytest.raises(ValueError, match="Unsafe log"):
        DailyMarkdownWriter(root)(
            RecordLearningAction(note="new"),
            ToolCallContext(uuid4(), "a", "2026-12-29T12:00:00Z"),
        )
    assert external.read_text() == "unchanged"


@local_posix
@pytest.mark.parametrize("cut", [1, 12, -4, -2, -1])
@pytest.mark.parametrize("intervening", [False, True])
def test_interrupted_entry_recovers_before_next_append(
    tmp_path, monkeypatch, cut, intervening
):
    writer = DailyMarkdownWriter(tmp_path)
    a = ToolCallContext(uuid4(), "A", "2026-12-29T01:00:00Z")
    b = ToolCallContext(uuid4(), "B", a.timestamp)
    note = RecordLearningAction(note="rebuild 缓存")
    path = tmp_path / ".openhands/memory/2026-12-29.md"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"older note")
    write = os.write
    calls = 0

    def interrupt(fd, data):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise OSError("interrupted")
        return write(fd, data[:cut])

    with monkeypatch.context() as patch:
        patch.setattr(os, "write", interrupt)
        with pytest.raises(OSError):
            writer(note, a)

    if intervening:
        assert writer(RecordLearningAction(note="other"), b)
    assert writer(note, a)
    assert writer(note, a)
    lines = path.read_text().splitlines()
    assert lines[0] == "older note"
    assert len(lines) == 2 + int(intervening)
    assert lines[1].endswith("--> rebuild 缓存")
    if intervening:
        assert lines[2].endswith("--> other")
    assert list(path.parent.iterdir()) == [path]


@local_posix
@pytest.mark.parametrize("first,second", [(0, -8), (-8, 0), (-12, 14), (14, -12)])
def test_retry_finds_original_receipt_across_timezones(tmp_path, first, second):
    context = ToolCallContext(
        uuid4(),
        "A",
        "2026-12-29T11:00:00Z" if abs(first) > 8 else "2026-12-29T01:00:00Z",
    )
    action = RecordLearningAction(note="one entry")
    path = DailyMarkdownWriter(tmp_path, timezone(timedelta(hours=first)))(
        action, context
    )
    assert path
    retry = DailyMarkdownWriter(tmp_path, timezone(timedelta(hours=second)))
    assert retry(action, context) == path
    assert list((tmp_path / ".openhands/memory").iterdir()) == [tmp_path / path]
    assert (tmp_path / path).read_text().count("one entry") == 1


@local_posix
@pytest.mark.parametrize("mode", ["retry", "corrupt", "replace", "external", "link"])
def test_recovery_checks_pending_state_before_writing(tmp_path, monkeypatch, mode):
    writer = DailyMarkdownWriter(tmp_path)
    action = RecordLearningAction(note="finish once")
    event = ToolCallContext(uuid4(), "a", "2026-12-29T01:00:00Z")
    path = tmp_path / ".openhands/memory/2026-12-29.md"
    pending = path.with_name(f".{path.name}.pending")
    write = os.write

    def interrupt(fd, data):
        write(fd, data[:12])
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(os, "write", interrupt)
        with pytest.raises(OSError, match="interrupted"):
            writer(action, event)
    assert stat.S_IMODE(pending.stat().st_mode) == 0o600
    other = tmp_path / "outside"
    other.write_text("untouched")
    if mode == "corrupt":
        pending.write_bytes(b"invalid")
    elif mode == "replace":
        path.rename(tmp_path / "old")
        path.write_text("different log")
    elif mode == "external":
        with path.open("a") as file:
            file.write("external edit")
    elif mode == "link":
        pending.unlink()
        pending.symlink_to(other)

    retry = DailyMarkdownWriter(tmp_path, timezone(timedelta(hours=-8)))
    if mode == "retry":
        assert retry(action, event) == ".openhands/memory/2026-12-29.md"
        assert path.read_text().endswith("--> finish once\n")
        assert list(path.parent.iterdir()) == [path]
    elif mode in {"corrupt", "link"}:
        before = path.read_bytes()
        with pytest.raises((OSError, ValueError)):
            writer(action, event)
        assert path.read_bytes() == before
        assert other.read_text() == "untouched"
    else:
        before = path.read_bytes()
        # The stale recovery record cannot be replayed into changed bytes.
        assert writer(action, event)
        assert path.read_bytes().startswith(before + b"\n")
        assert path.read_text().count("finish once") == 1
        assert retry(action, event) == ".openhands/memory/2026-12-29.md"
        assert not pending.exists()


def test_concurrent_conversations_use_their_own_writer(tmp_path):
    with (
        closing(conversation(tmp_path)) as first,
        closing(conversation(tmp_path)) as second,
        bind_learning_writer(first, lambda a, c: "first"),
        bind_learning_writer(second, lambda a, c: "second"),
        ThreadPoolExecutor(1) as pool,
    ):
        assert run(first)[1].text == "Saved: first"
        assert pool.submit(run, second).result()[1].text == "Saved: second"


def test_duplicate_binding_does_not_replace_active_writer(tmp_path):
    with closing(conversation(tmp_path)) as conv:
        with bind_learning_writer(conv, lambda a, c: "original"):
            with (
                pytest.raises(ValueError),
                bind_learning_writer(conv, lambda a, c: "other"),
            ):
                pytest.fail("Overlapping bindings must fail")
            assert run(conv)[1].text == "Saved: original"
        with bind_learning_writer(conv, lambda a, c: "new"):
            pass


@local_posix
@pytest.mark.parametrize("mode", ["oversized", "symlink", "hardlink", "corrupt"])
def test_unrelated_yesterday_does_not_block_today(tmp_path, mode):
    yesterday = tmp_path / ".openhands/memory/2026-12-28.md"
    yesterday.parent.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.write_text("untouched")
    if mode == "oversized":
        yesterday.write_bytes(b"x" * (4 * 1024 * 1024 + 1))
    elif mode == "symlink":
        yesterday.symlink_to(outside)
    elif mode == "hardlink":
        yesterday.hardlink_to(outside)
    else:
        (yesterday.parent / ".2026-12-28.md.pending").write_bytes(b"invalid")
    event = ToolCallContext(uuid4(), "a", "2026-12-29T01:00:00Z")
    writer = DailyMarkdownWriter(tmp_path)
    for _ in range(2):
        assert (
            writer(RecordLearningAction(note="today"), event)
            == ".openhands/memory/2026-12-29.md"
        )
    assert (yesterday.parent / "2026-12-29.md").read_text().count("today") == 1
    assert outside.read_text() == "untouched"


@local_posix
def test_replaced_log_with_complete_entry_can_continue(tmp_path, monkeypatch):
    path = tmp_path / ".openhands/memory/2026-12-29.md"
    writer = DailyMarkdownWriter(tmp_path)
    event = ToolCallContext(uuid4(), "a", "2026-12-29T01:00:00Z")
    action = RecordLearningAction(note="first")
    write = os.write

    def interrupt(fd, data):
        write(fd, data)
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(os, "write", interrupt)
        with pytest.raises(OSError):
            writer(action, event)
    replacement = tmp_path / "replacement"
    replacement.write_bytes(b"external edit\n" + path.read_bytes())
    replacement.replace(path)
    assert writer(action, event)
    assert writer(
        RecordLearningAction(note="second"),
        ToolCallContext(event.conversation_id, "b", event.timestamp),
    )
    assert path.read_text().startswith("external edit\n")
    assert path.read_text().count("first") == 1
    assert path.read_text().endswith("second\n")
