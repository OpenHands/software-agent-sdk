import asyncio
import json
import os
import signal
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path
from uuid import uuid4

import pytest

from openhands.sdk import Agent, Tool
from openhands.sdk.conversation import LocalConversation
from openhands.sdk.event import ObservationEvent
from openhands.sdk.llm import Message, MessageToolCall
from openhands.sdk.observability import trajectory_journal
from openhands.sdk.observability.trajectory_capture import TrajectoryCapture
from openhands.sdk.observability.trajectory_journal import (
    SPOOL_ENV,
    SPOOL_MAX_BYTES_ENV,
    last_row,
)
from openhands.sdk.testing import TestLLM
from tests.sdk.observability.trajectory_support import (
    Provider,
    WaitExecutor,
    WaitTool,
    error_reply,
    journals,
    kinds,
    opened,
    payload,
    rows,
    streamed_reply,
    text_reply,
    tool_reply,
)


@pytest.fixture
def provider():
    provider = Provider()
    yield provider
    provider.close()


@pytest.fixture
def spool(tmp_path, monkeypatch):
    path = tmp_path / "spool"
    monkeypatch.setenv(SPOOL_ENV, str(path))
    return path


def test_capture_off_changes_nothing(provider, tmp_path, monkeypatch):
    conversation_id = uuid4()

    def run(name: str) -> tuple[list, list, set[str]]:
        provider.requests.clear()
        provider.script(tool_reply("hello"), text_reply("done"))
        with opened(
            provider,
            tmp_path / name,
            conversation_id,
            workspace=tmp_path / "workspace",
        ) as conversation:
            conversation.send_message("Say hello.")
            conversation.run()
            threads = {thread.name for thread in threading.enumerate()}
            events = [
                (type(event).__name__, event.source)
                for event in conversation.state.events
            ]
        return events, list(provider.requests), threads

    monkeypatch.delenv(SPOOL_ENV, raising=False)
    off_events, off_requests, off_threads = run("off")
    assert list(tmp_path.rglob("*.sqlite3")) == []

    monkeypatch.setenv(SPOOL_ENV, str(tmp_path / "spool"))
    on_events, on_requests, on_threads = run("on")

    assert on_events == off_events
    assert on_requests == off_requests
    assert "trajectory-writer" not in off_threads
    assert "trajectory-writer" in on_threads


def test_records_a_conversation(provider, tmp_path, spool):
    conversation_id = uuid4()
    provider.script(tool_reply("hello"), text_reply("done"))
    with opened(provider, tmp_path, conversation_id) as conversation:
        conversation.send_message("Say hello.")
        conversation.run()

    (journal,) = journals(spool, conversation_id)
    journal_rows = rows(journal)
    assert [row["seq"] for row in journal_rows] == list(range(1, len(journal_rows) + 1))
    kind_list = kinds(journal_rows)
    assert kind_list[0] == "capture_start"
    assert kind_list[-1] == "capture_end"
    assert kind_list.count("attempt_start") == kind_list.count("attempt_end") == 2
    assert kind_list.count("run_start") == kind_list.count("run_end") == 1
    assert kind_list.index("tool_start") < kind_list.index("tool_result")

    start = journal_rows[0]["data"]
    assert start["conversation_id"] == conversation_id.hex
    assert start["capture_id"] == journal.stem
    assert start["reason"] == "new"
    run_id = next(row["run_id"] for row in journal_rows if row["kind"] == "run_start")
    assert {
        row["run_id"]
        for row in journal_rows
        if row["kind"].startswith(("attempt_", "tool_"))
    } == {run_id}

    ends = [row["data"] for row in journal_rows if row["kind"] == "attempt_end"]
    assert [end["status"] for end in ends] == ["completed", "completed"]
    assert ends[1]["cost"] == 0.0005
    assert ends[1]["cost_source"] == "provider_header"
    assert ends[1]["usage"]["prompt_tokens"] == 11
    assert payload(journal_rows, ends[1]["cost_header"]) == "0.0005"
    assert '"done"' in payload(journal_rows, ends[1]["raw_response"])

    first, second = (
        row["data"] for row in journal_rows if row["kind"] == "attempt_start"
    )
    assert first["usage_id"] == "agent"
    assert second["request_id"] != first["request_id"]
    assert second["input"][: len(first["input"])] == first["input"]
    assert len(second["input"]) > len(first["input"])
    assert "api_key" in first["omitted_params"]
    assert "model" in payload(journal_rows, first["params"])
    stored = [key for row in journal_rows for key in row["payloads"]]
    assert len(stored) == len(set(stored))

    result = next(row["data"] for row in journal_rows if row["kind"] == "tool_result")
    (observation,) = [payload(journal_rows, ref) for ref in result["results"]]
    assert observation["observation"]["content"][0]["text"] == "hello"


def test_retry_and_stream_are_recorded(provider, tmp_path, spool):
    conversation_id = uuid4()
    provider.script(error_reply(), streamed_reply("all done"))
    with opened(provider, tmp_path, conversation_id, stream=True) as conversation:
        conversation.send_message("Hi.")
        conversation.run()

    journal_rows = rows(journals(spool, conversation_id)[0])
    starts = [row["data"] for row in journal_rows if row["kind"] == "attempt_start"]
    ends = [row["data"] for row in journal_rows if row["kind"] == "attempt_end"]
    assert [start["attempt"] for start in starts] == [1, 2]
    assert starts[0]["request_id"] == starts[1]["request_id"]
    assert [end["status"] for end in ends] == ["failed", "completed"]
    assert ends[0]["error_type"]
    (fragment,) = [
        row["data"] for row in journal_rows if row["kind"] == "stream_fragment"
    ]
    assert fragment["attempt_id"] == starts[1]["attempt_id"]
    assert "done" in json.dumps(payload(journal_rows, fragment["fragments"]))
    assert payload(journal_rows, ends[1]["cost_header"]) == "0.0007"


def test_hook_failure_leaves_the_agent_alone(provider, tmp_path, spool, monkeypatch):
    encode = trajectory_journal.canonical

    def failing(value):
        if isinstance(value, dict) and "role" in value:
            raise RuntimeError("encoder broke")
        return encode(value)

    monkeypatch.setattr(trajectory_journal, "canonical", failing)
    conversation_id = uuid4()
    provider.script(tool_reply("hello"), text_reply("done"))
    with opened(provider, tmp_path, conversation_id) as conversation:
        conversation.send_message("Say hello.")
        conversation.run()
        observations = [
            event
            for event in conversation.state.events
            if isinstance(event, ObservationEvent)
        ]

    assert len(provider.requests) == 2
    assert len(observations) == 1
    kind_list = kinds(rows(journals(spool, conversation_id)[0]))
    assert "capture_gap:hook_failed" in kind_list
    assert "attempt_start" not in kind_list
    assert kind_list[-1] == "capture_end"


def test_full_spool_mid_run_records_a_gap(provider, tmp_path, spool, monkeypatch):
    monkeypatch.setenv(SPOOL_MAX_BYTES_ENV, str(3 * 1024 * 1024 // 2))
    conversation_id = uuid4()
    provider.script(tool_reply("x" * (3 * 1024 * 1024)), text_reply("done"))
    with opened(provider, tmp_path, conversation_id) as conversation:
        conversation.send_message("Echo a lot.")
        conversation.run()
        status = conversation.state.execution_status.value

    assert status == "finished"
    assert len(provider.requests) == 2
    kind_list = kinds(rows(journals(spool, conversation_id)[0]))
    assert "capture_gap:spool_full" in kind_list
    assert kind_list[-1] == "capture_end"


def test_reopen_after_kill_marks_the_crash(spool):
    conversation_id = uuid4()
    script = textwrap.dedent(
        f"""
        import time
        from openhands.sdk.event import MessageEvent
        from openhands.sdk.llm import Message, TextContent
        from openhands.sdk.observability.trajectory_capture import TrajectoryCapture

        capture = TrajectoryCapture.for_conversation(
            "{conversation_id}", resumed=False
        )
        for text in ("one", "two", "three"):
            capture.event(MessageEvent(
                source="user",
                llm_message=Message(role="user", content=[TextContent(text=text)]),
            ))
        print("ready", flush=True)
        time.sleep(60)
        """
    )
    environment = {
        **os.environ,
        SPOOL_ENV: str(spool),
        "OPENHANDS_SUPPRESS_BANNER": "1",
    }
    child = subprocess.Popen(
        [sys.executable, "-c", script], stdout=subprocess.PIPE, env=environment
    )
    try:
        assert child.stdout is not None
        assert child.stdout.readline().strip() == b"ready"
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            found = journals(spool, conversation_id)
            if found and last_row(found[0])[0] == 4:
                break
            time.sleep(0.05)
    finally:
        child.send_signal(signal.SIGKILL)
        child.wait()

    capture = TrajectoryCapture.for_conversation(str(conversation_id), resumed=True)
    assert capture is not None
    capture.close()

    (journal,) = journals(spool, conversation_id)
    assert kinds(rows(journal)) == [
        "capture_start",
        "event",
        "event",
        "event",
        "capture_gap:unclean_reopen",
        "capture_end",
    ]


async def test_stalled_writer_does_not_block_the_loop(provider, tmp_path, spool):
    conversation_id = uuid4()
    provider.script(tool_reply("hello"), text_reply("done"))
    with opened(provider, tmp_path, conversation_id) as conversation:
        (journal,) = journals(spool, conversation_id)
        blocker = sqlite3.connect(journal, isolation_level=None)
        blocker.execute("BEGIN EXCLUSIVE")
        written_before = last_row(journal)[0]
        lag = 0.0

        async def ticker() -> None:
            nonlocal lag
            while True:
                started = time.monotonic()
                await asyncio.sleep(0.01)
                lag = max(lag, time.monotonic() - started - 0.01)

        ticking = asyncio.create_task(ticker())
        conversation.send_message("Say hello.")
        await conversation.arun()
        written_while_stalled = last_row(journal)[0]
        ticking.cancel()
        blocker.execute("COMMIT")
        blocker.close()

    assert written_while_stalled == written_before
    # Well under SQLite's 5 s busy timeout: a loop blocked on the writer fails.
    assert lag < 2.0
    kind_list = kinds(rows(journal))
    assert kind_list[0] == "capture_start"
    assert kind_list.count("attempt_end") == 2
    assert kind_list[-1] == "capture_end"


def test_second_writer_does_not_capture(spool):
    conversation_id = str(uuid4())
    first = TrajectoryCapture.for_conversation(conversation_id, resumed=False)
    assert first is not None
    try:
        assert (
            TrajectoryCapture.for_conversation(conversation_id, resumed=False) is None
        )
    finally:
        first.close()
    reopened = TrajectoryCapture.for_conversation(conversation_id, resumed=True)
    assert reopened is not None
    reopened.close()


@pytest.mark.parametrize("lose", ["folder", "journal", "nothing"])
def test_resume_starts_a_new_capture(provider, tmp_path, spool, lose):
    conversation_id = uuid4()
    provider.script(text_reply("first"), text_reply("second"))
    with opened(provider, tmp_path, conversation_id) as conversation:
        conversation.send_message("One.")
        conversation.run()
    (old,) = journals(spool, conversation_id)
    if lose != "nothing":
        for path in old.parent.iterdir():
            path.unlink()
    if lose == "folder":
        old.parent.rmdir()

    with opened(provider, tmp_path, conversation_id) as conversation:
        conversation.send_message("Two.")
        conversation.run()

    (new,) = [path for path in journals(spool, conversation_id) if path != old]
    journal_rows = rows(new)
    assert journal_rows[0]["kind"] == "capture_start"
    assert journal_rows[0]["data"]["reason"] == "resume"
    assert ("capture_gap:spool_lost" in kinds(journal_rows)) == (lose == "folder")


async def test_interrupted_batch_records_late_results(tmp_path, spool):
    call = MessageToolCall(
        id="wait",
        name=WaitTool.name,
        arguments='{"text": "late"}',
        origin="completion",
    )
    conversation_id = uuid4()
    conversation = LocalConversation(
        agent=Agent(
            llm=TestLLM.from_messages(
                [Message(role="assistant", content=[], tool_calls=[call])]
            ),
            tools=[Tool(name=WaitTool.name)],
        ),
        workspace=tmp_path / "workspace",
        conversation_id=conversation_id,
        visualizer=None,
    )
    conversation.send_message("Wait.")
    executor = conversation.agent.tools_map[WaitTool.name].executor
    assert isinstance(executor, WaitExecutor)
    try:
        run = asyncio.create_task(conversation.arun())
        assert await asyncio.to_thread(executor.started.wait, 5)
        conversation.interrupt()
        await asyncio.wait_for(run, 5)
        executor.release.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            await asyncio.sleep(0.05)
            if "tool_late_result" in kinds(rows(journals(spool, conversation_id)[0])):
                break
    finally:
        executor.release.set()
        conversation.close()

    kind_list = kinds(rows(journals(spool, conversation_id)[0]))
    assert kind_list.index("tool_start") < kind_list.index("tool_batch_interrupted")
    assert kind_list.index("tool_batch_interrupted") < kind_list.index("tool_result")
    assert kind_list.index("tool_result") < kind_list.index("tool_late_result")


def test_unset_spool_opens_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv(SPOOL_ENV, raising=False)
    assert TrajectoryCapture.for_conversation(str(uuid4()), resumed=False) is None
    assert list(Path(tmp_path).iterdir()) == []
