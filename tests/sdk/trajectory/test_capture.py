import asyncio
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Callable
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from litellm.types.utils import ModelResponse
from pydantic import BaseModel

from openhands.sdk import Agent, Tool
from openhands.sdk.conversation import LocalConversation
from openhands.sdk.event import ObservationEvent
from openhands.sdk.llm import Message, MessageToolCall
from openhands.sdk.llm.llm import litellm_completion
from openhands.sdk.testing import TestLLM
from openhands.sdk.trajectory import (
    capture as trajectory_capture,
    journal as trajectory_journal,
)
from openhands.sdk.trajectory.capture import (
    TrajectoryCapture,
    bind_capture,
    capture_attempt,
    capture_run,
    record_fragment,
    record_request,
    record_response,
)
from openhands.sdk.trajectory.journal import (
    SPOOL_ENV,
    SPOOL_MAX_BYTES_ENV,
    Journal,
    Payload,
    Row,
    iter_rows,
    last_row,
    lock,
    spool_bytes,
)
from tests.sdk.trajectory.support import (
    Provider,
    WaitExecutor,
    WaitTool,
    error_reply,
    journals,
    kinds,
    message_event,
    opened,
    payload,
    rows,
    started_journal,
    streamed_reply,
    text_reply,
    tool_reply,
    wait_for,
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
    assert ends[1]["cost_basis"] == "provider_header"
    assert ends[1]["response_id"] == "chatcmpl-0"
    assert ends[1]["response_model"] == "gpt-4o-mini"
    assert ends[1]["reported_usage"] == {"prompt_tokens": 11, "completion_tokens": 3}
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


@pytest.mark.parametrize("use_async", [False, True])
async def test_events_link_exact_attempts_despite_reused_ids(
    provider, tmp_path, spool, use_async
):
    conversation_id = uuid4()
    provider.script(
        error_reply(), tool_reply("one"), tool_reply("two"), text_reply("ok")
    )
    with opened(provider, tmp_path, conversation_id) as conversation:
        conversation.send_message("Use both tools.")
        if use_async:
            await conversation.arun()
        else:
            conversation.run()
        persisted = [
            json.loads(e.model_dump_json(exclude_none=True))
            for e in conversation.state.events
        ]
        status = conversation.state.execution_status.value
        leaf = conversation.state.leaf_event_id
        usage_ids = [
            usage.attempt_id
            for usage in conversation.state.stats.get_combined_metrics().token_usages
        ]

    captured = rows(journals(spool, conversation_id)[0])
    start = captured[0]["data"]
    assert start["configured_model"] == "openai/gpt-4o-mini"
    assert start["initial_event_count"] == 0
    summary = captured[-1]["data"]
    assert summary["event_count"] == len(persisted)
    assert summary["execution_status"] == status
    assert summary["leaf_event_id"] == leaf
    assert summary["last_event_seq"] == len(persisted) - 1
    complete = [
        r["data"]
        for r in captured
        if r["kind"] == "attempt_end" and r["data"]["status"] == "completed"
    ]
    assert len(complete) == 3
    assert {attempt["response_id"] for attempt in complete} == {"chatcmpl-0"}
    metrics = summary["sdk_metrics"]
    assert metrics["cost_entries"] == metrics["token_entries"] == 3
    assert metrics["cost"] == pytest.approx(sum(a["cost"] for a in complete))
    assert metrics["usage"]["prompt_tokens"] == 33
    assert metrics["usage"]["completion_tokens"] == 9
    events = [r["data"] for r in captured if r["kind"] == "event"]
    assert sorted(e["event_index"] for e in events) == list(range(len(persisted)))
    links = []
    for event in events:
        body = payload(captured, event["body"])
        assert body == persisted[event["event_index"]]
        if body.get("llm_response_id"):
            output = body.get("tool_call") or body["llm_message"]
            assert output["attempt_id"] == event["attempt_id"]
            links.append(event["attempt_id"])
        else:
            assert event.get("attempt_id") is None
    assert links == usage_ids == [attempt["attempt_id"] for attempt in complete]
    actions = [e for e in events if e["event_kind"] == "ActionEvent"]
    for kind in ("tool_start", "tool_result"):
        tools = [r["data"] for r in captured if r["kind"] == kind]
        assert [t["tool_call_id"] for t in tools] == ["call_1", "call_1"]
        assert [t["action_id"] for t in tools] == [e["event_id"] for e in actions]


def test_queued_events_are_snapshots(spool):
    conversation_id = uuid4()
    capture = open_capture(conversation_id)
    path = started_journal(spool, conversation_id)
    event = message_event("original")
    persisted = json.loads(event.model_dump_json(exclude_none=True))
    blocker = sqlite3.connect(path)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        capture.event(event)
        assert isinstance(event.llm_message.content, list)
        event.llm_message.content.clear()
    finally:
        blocker.close()
        capture.close()
    captured = rows(path)
    assert payload(captured, captured[1]["data"]["body"]) == persisted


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
    assert ends[1]["reported_usage"] is None


def test_long_stream_is_committed_before_the_response_and_survives_cancel(spool):
    conversation_id = uuid4()
    capture = open_capture(conversation_id)
    path = started_journal(spool, conversation_id)
    count = 4203
    try:
        with bind_capture(capture):

            @capture_attempt("agent")
            def interrupted():
                record_request({"stream": True, "messages": []}, "chat")
                for index in range(count):
                    record_fragment({"index": index})
                wait_for(lambda: last_row(path)[0] > 2, timeout=2.0)
                raise asyncio.CancelledError

            with pytest.raises(asyncio.CancelledError):
                interrupted()
    finally:
        capture.close()
    captured = rows(path)
    parts = [r["data"] for r in captured if r["kind"] == "stream_fragment"]
    (end,) = [r["data"] for r in captured if r["kind"] == "attempt_end"]
    assert end["status"] == "cancelled"
    assert end["fragment_count"] == count
    indices = []
    for part in parts:
        assert part["attempt_id"] == end["attempt_id"]
        assert part["offset"] == len(indices)
        assert not part["truncated"]
        chunks = payload(captured, part["fragments"])
        assert part["count"] == len(chunks)
        indices.extend(chunk["index"] for chunk in chunks)
    assert indices == list(range(count))


def test_fragment_size_limit_and_bad_chunk_keep_other_chunks(spool, monkeypatch):
    class Broken(BaseModel):
        def model_dump(self, *args, **kwargs):
            raise ValueError

    conversation_id = uuid4()
    capture = open_capture(conversation_id)
    monkeypatch.setattr(trajectory_capture, "_FRAGMENT_BYTES", 40)
    with bind_capture(capture):

        @capture_attempt("agent")
        def complete():
            record_request({"stream": True, "messages": []}, "chat")
            for value in ("a" * 24, "b" * 24, Broken(), "end"):
                record_fragment(value)
            record_response({"id": "result"})

        complete()
    capture.close()
    captured = rows(journals(spool, conversation_id)[0])
    assert kinds(captured).count("capture_gap:row_unencodable") == 1
    (gap,) = [row["data"] for row in captured if row["kind"] == "capture_gap"]
    assert gap["attempt_id"] == captured[-2]["data"]["attempt_id"]
    assert (gap["offset"], gap["count"]) == (2, 1)
    parts = [r["data"] for r in captured if r["kind"] == "stream_fragment"]
    assert [p["offset"] for p in parts] == [0, 1, 3]
    assert [payload(captured, p["fragments"]) for p in parts] == [
        ["a" * 24],
        ["b" * 24],
        ["end"],
    ]
    assert captured[-2]["data"]["fragment_count"] == 4


@pytest.mark.parametrize("stream", [False, True])
def test_distinguishes_provider_usage_from_normalization(
    provider, tmp_path, spool, stream
):
    examples = [
        (None, None),
        (
            {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            {"prompt_tokens": 0, "completion_tokens": 0},
        ),
        ({"prompt_tokens": 7}, {"prompt_tokens": 7}),
        (
            {
                "prompt_tokens": 7,
                "completion_tokens": 1,
                "total_tokens": 8,
                "cost": 0.02,
            },
            {"prompt_tokens": 7, "completion_tokens": 1},
        ),
    ]
    for given, expected in examples:
        conversation_id = uuid4()
        reply = streamed_reply("ok") if stream else text_reply("ok")
        reply.cost = None
        if reply.chunks is not None:
            if given is not None:
                reply.chunks.append({**reply.chunks[0], "choices": [], "usage": given})
        elif given is not None:
            reply.body["usage"] = given
        else:
            del reply.body["usage"]
        provider.script(reply)
        with opened(provider, tmp_path, conversation_id, stream=stream) as conversation:
            conversation.send_message("Hi.")
            conversation.run()

        captured = rows(journals(spool, conversation_id)[0])
        (end,) = [r["data"] for r in captured if r["kind"] == "attempt_end"]
        assert end["reported_usage"] == expected
        if given is not None and "cost" in given:
            assert end["reported_usage_cost"] == end["cost"] == 0.02
            assert end["cost_basis"] == (
                "chat_stream_usage" if stream else "raw_chat_usage"
            )
        else:
            assert end["reported_usage_cost"] is None
            assert end["cost_basis"] in ("litellm_pricing", "response_usage")


def test_unbound_buffered_usage_keeps_the_wire_body(
    provider, tmp_path, spool, monkeypatch
):
    def rewrite_response_id(**kwargs):
        response = litellm_completion(**kwargs)
        assert isinstance(response, ModelResponse)
        return response.model_copy(update={"id": "adapter-response"})

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", rewrite_response_id)
    conversation_id = uuid4()
    reply = text_reply("ok", cost=None)
    reply.body["usage"]["cost"] = 0.02
    provider.script(reply)
    with opened(provider, tmp_path, conversation_id) as conversation:
        conversation.send_message("Hi.")
        conversation.run()

    captured = rows(journals(spool, conversation_id)[0])
    (end,) = [row["data"] for row in captured if row["kind"] == "attempt_end"]
    assert end["status"] == "completed"
    assert end["response_id"] == "adapter-response"
    assert end["provider_response_id"] is None
    assert end["reported_usage"] is None
    assert end["reported_usage_cost"] is None
    raw = json.loads(payload(captured, end["raw_response"]))
    assert raw["id"] == reply.body["id"]
    assert raw["usage"] == reply.body["usage"]


@pytest.mark.parametrize("stream", [False, True])
def test_provider_model_is_observed_even_without_usage(
    provider, tmp_path, spool, stream
):
    conversation_id = uuid4()
    reply = streamed_reply("ok") if stream else text_reply("ok")
    for body in reply.chunks or [reply.body]:
        body["model"] = "served-version"
        body.pop("usage", None)
    provider.script(reply)
    with opened(provider, tmp_path, conversation_id, stream=stream) as conversation:
        conversation.send_message("Hi.")
        conversation.run()

    captured = rows(journals(spool, conversation_id)[0])
    (end,) = [row["data"] for row in captured if row["kind"] == "attempt_end"]
    assert end["provider_model"] == "served-version"
    assert end["provider_response_id"] == ("chatcmpl-s" if stream else "chatcmpl-0")
    assert end["reported_usage"] is None
    assert captured[0]["data"]["configured_model"] == "openai/gpt-4o-mini"


def test_inconsistent_stream_models_leave_model_unbound(provider, tmp_path, spool):
    conversation_id = uuid4()
    reply = streamed_reply("ok")
    assert reply.chunks is not None
    reply.chunks[1]["model"] = "another-model"
    provider.script(reply)
    with opened(provider, tmp_path, conversation_id, stream=True) as conversation:
        conversation.send_message("Hi.")
        conversation.run()

    captured = rows(journals(spool, conversation_id)[0])
    (end,) = [row["data"] for row in captured if row["kind"] == "attempt_end"]
    assert end["status"] == "completed"
    assert end["stream_model_conflict"] is True
    assert end["provider_model"] is None
    assert end["provider_response_id"] == "chatcmpl-s"


def test_zero_header_and_usage_charge_remain_separate(provider, tmp_path, spool):
    conversation_id = uuid4()
    reply = text_reply("ok", cost="0")
    reply.body["usage"]["cost"] = 0.003
    provider.script(reply)
    with opened(provider, tmp_path, conversation_id) as conversation:
        conversation.send_message("Hi.")
        conversation.run()

    captured = rows(journals(spool, conversation_id)[0])
    (end,) = [r["data"] for r in captured if r["kind"] == "attempt_end"]
    assert end["cost"] == 0.0
    assert end["cost_basis"] == "provider_header"
    assert end["reported_usage_cost"] == 0.003


@pytest.mark.parametrize("conflict", ["other_response", "counter_decreased"])
def test_unbound_stream_usage_stays_unknown(provider, tmp_path, spool, conflict):
    conversation_id = uuid4()
    reply = streamed_reply("ok")
    assert reply.chunks is not None
    usage = {"prompt_tokens": 7, "completion_tokens": 1, "total_tokens": 8}
    chunk = {**reply.chunks[0], "choices": [], "usage": usage}
    if conflict == "other_response":
        reply.chunks.append({**chunk, "id": "different-id"})
    else:
        reply.chunks.extend(
            [chunk, {**chunk, "usage": {**usage, "completion_tokens": 0}}]
        )
    provider.script(reply)
    with opened(provider, tmp_path, conversation_id, stream=True) as conversation:
        conversation.send_message("Hi.")
        conversation.run()

    captured = rows(journals(spool, conversation_id)[0])
    (end,) = [r["data"] for r in captured if r["kind"] == "attempt_end"]
    assert end["status"] == "completed"
    assert end["reported_usage"] is None
    assert end["stream_id_conflict"] is (conflict == "other_response")
    assert end["stream_usage_conflict"] is (conflict == "counter_decreased")
    if conflict == "other_response":
        assert end["provider_response_id"] is None
        assert end["provider_model"] is None


@pytest.mark.parametrize("blank_id", ["", " "])
def test_stream_accepts_blank_initial_id_and_cumulative_usage(
    provider, tmp_path, spool, blank_id
):
    conversation_id = uuid4()
    reply = streamed_reply("ok")
    assert reply.chunks is not None
    reply.chunks.insert(0, {**reply.chunks[0], "id": blank_id, "choices": []})
    for completion in (1, 2, 3):
        reply.chunks.append(
            {
                **reply.chunks[-1],
                "choices": [],
                "usage": {
                    "prompt_tokens": 7,
                    "completion_tokens": completion,
                    "total_tokens": 7 + completion,
                    "cost": completion / 1000,
                },
            }
        )
    provider.script(reply)
    with opened(provider, tmp_path, conversation_id, stream=True) as conversation:
        conversation.send_message("Hi.")
        conversation.run()

    (end,) = [
        r["data"]
        for r in rows(journals(spool, conversation_id)[0])
        if r["kind"] == "attempt_end"
    ]
    assert end["provider_response_id"] == "chatcmpl-s"
    assert end["reported_usage"] == {"prompt_tokens": 7, "completion_tokens": 3}
    assert end["reported_usage_cost"] == 0.003
    assert not end["stream_id_conflict"]
    assert not end["stream_usage_conflict"]


def test_configured_rates_do_not_replace_reported_evidence(provider, tmp_path, spool):
    conversation_id = uuid4()
    reply = text_reply("ok", cost=None)
    reply.body["usage"]["cost"] = 0.02
    provider.script(reply)
    with opened(
        provider,
        tmp_path,
        conversation_id,
        input_cost_per_token=0.1,
        output_cost_per_token=0.2,
    ) as conversation:
        conversation.send_message("Hi.")
        conversation.run()

    captured = rows(journals(spool, conversation_id)[0])
    (end,) = [r["data"] for r in captured if r["kind"] == "attempt_end"]
    assert end["cost_basis"] == "configured_token_rates"
    assert end["reported_usage_cost"] == 0.02


def test_unencodable_row_becomes_a_gap_and_capture_goes_on(
    provider, tmp_path, spool, monkeypatch
):
    encode = trajectory_journal.canonical

    def failing(value):
        if isinstance(value, dict) and value.get("role") == "user":
            raise RuntimeError("encoder broke")
        return encode(value)

    monkeypatch.setattr(trajectory_journal, "canonical", failing)
    conversation_id = uuid4()
    provider.script(tool_reply("hello"), text_reply("done"))
    with opened(provider, tmp_path, conversation_id) as conversation:
        conversation.send_message("Say hello.")
        conversation.run()

    assert len(provider.requests) == 2
    journal_rows = rows(journals(spool, conversation_id)[0])
    kind_list = kinds(journal_rows)
    assert "attempt_start" not in kind_list
    replaced = [
        row["data"]
        for row in journal_rows
        if row["kind"] == "capture_gap" and row["data"]["kind"] == "row_unencodable"
    ]
    assert [gap["row_kind"] for gap in replaced] == ["attempt_start"] * 2
    assert {gap["error_type"] for gap in replaced} == {"RuntimeError"}
    assert kind_list.count("attempt_end") == 2
    assert "tool_result" in kind_list
    assert kind_list[-1] == "capture_end"


def test_lone_surrogate_is_recorded_as_its_escape(spool):
    conversation_id = uuid4()
    capture = TrajectoryCapture.for_conversation(str(conversation_id), resumed=False)
    assert capture is not None
    capture.event(message_event("half \ud800 pair"))
    capture.close()

    journal_rows = rows(journals(spool, conversation_id)[0])
    assert kinds(journal_rows) == ["capture_start", "event", "capture_end"]
    body = payload(journal_rows, journal_rows[1]["data"]["body"])
    assert body["llm_message"]["content"][0]["text"] == "half \ud800 pair"


def test_hook_failure_leaves_the_agent_alone(provider, tmp_path, spool, monkeypatch):
    def failing(source):
        raise RuntimeError("hook broke")

    monkeypatch.setattr(trajectory_capture, "_cost_header", failing)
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
    assert kind_list.count("capture_gap:hook_failed") == 1
    assert kind_list.index("capture_gap:hook_failed") == len(kind_list) - 2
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
        from openhands.sdk.trajectory.capture import TrajectoryCapture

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
        journal = started_journal(spool, conversation_id)
        wait_for(lambda: last_row(journal)[0] == 4, timeout=30)
    finally:
        child.send_signal(signal.SIGKILL)
        child.wait()

    capture = TrajectoryCapture.for_conversation(str(conversation_id), resumed=True)
    assert capture is not None
    capture.close()

    assert journals(spool, conversation_id) == [journal]
    journal_rows = rows(journal)
    assert kinds(journal_rows) == [
        "capture_start",
        "event",
        "event",
        "event",
        "capture_gap:unclean_reopen",
        "capture_end",
    ]
    assert (
        journal_rows[4]["data"]["sdk_version"]
        == (journal_rows[0]["data"]["sdk_version"])
    )


async def test_stalled_writer_does_not_block_the_loop(provider, tmp_path, spool):
    conversation_id = uuid4()
    provider.script(tool_reply("hello"), text_reply("done"))
    with opened(provider, tmp_path, conversation_id) as conversation:
        journal = started_journal(spool, conversation_id)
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


def test_second_writer_does_not_capture(spool, caplog):
    conversation_id = uuid4()
    first = TrajectoryCapture.for_conversation(str(conversation_id), resumed=False)
    assert first is not None
    journal = started_journal(spool, conversation_id)
    second = TrajectoryCapture.for_conversation(str(conversation_id), resumed=False)
    assert second is not None
    wait_for(lambda: not second.enabled)
    second.event(message_event("lost"))
    second.close()
    first.close()

    assert journals(spool, conversation_id) == [journal]
    assert kinds(rows(journal)) == ["capture_start", "capture_end"]
    assert f"{conversation_id.hex} is not captured" in caplog.text
    reopened = TrajectoryCapture.for_conversation(str(conversation_id), resumed=True)
    assert reopened is not None
    reopened.close()
    (new,) = [path for path in journals(spool, conversation_id) if path != journal]
    assert kinds(rows(new)) == [
        "capture_start",
        "capture_gap:load_not_captured",
        "capture_end",
    ]
    again = TrajectoryCapture.for_conversation(str(conversation_id), resumed=True)
    assert again is not None
    again.close()
    (last,) = set(journals(spool, conversation_id)) - {journal, new}
    assert kinds(rows(last)) == ["capture_start", "capture_end"]


def test_starting_a_capture_does_not_wait_for_the_disk(spool, monkeypatch):
    journal_init = trajectory_journal.Journal.__init__

    def slow_disk(self, *args, **kwargs):
        time.sleep(1.0)
        journal_init(self, *args, **kwargs)

    monkeypatch.setattr(trajectory_journal.Journal, "__init__", slow_disk)
    conversation_id = uuid4()
    capture_event = message_event("queued while opening")
    started = time.monotonic()
    capture = TrajectoryCapture.for_conversation(str(conversation_id), resumed=False)
    assert capture is not None
    capture.event(capture_event)
    assert time.monotonic() - started < 0.5
    capture.close()

    journal_rows = rows(journals(spool, conversation_id)[0])
    assert kinds(journal_rows) == ["capture_start", "event", "capture_end"]
    assert journal_rows[1]["data"]["event_id"] == capture_event.id


def test_reload_waits_for_the_closing_writer(spool):
    conversation_id = uuid4()
    first = TrajectoryCapture.for_conversation(str(conversation_id), resumed=False)
    assert first is not None
    journal = started_journal(spool, conversation_id)
    blocker = sqlite3.connect(journal, isolation_level=None)
    blocker.execute("BEGIN EXCLUSIVE")
    first.event(message_event("one"))
    closing = threading.Thread(target=first.close)
    closing.start()
    time.sleep(0.2)
    second = TrajectoryCapture.for_conversation(str(conversation_id), resumed=True)
    assert second is not None
    time.sleep(0.3)
    blocker.execute("COMMIT")
    blocker.close()
    closing.join(10)
    second.event(message_event("two"))
    second.close()

    (new,) = [path for path in journals(spool, conversation_id) if path != journal]
    assert kinds(rows(journal)) == ["capture_start", "event", "capture_end"]
    assert kinds(rows(new)) == ["capture_start", "event", "capture_end"]


@pytest.mark.parametrize("lose", ["folder", "journal", "nothing"])
def test_resume_starts_a_new_capture(provider, tmp_path, spool, lose):
    conversation_id = uuid4()
    provider.script(text_reply("first"), text_reply("second"))
    with opened(provider, tmp_path, conversation_id) as conversation:
        conversation.send_message("One.")
        conversation.run()
    (old,) = journals(spool, conversation_id)
    previous = rows(old)[-1]["data"]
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
    start = journal_rows[0]["data"]
    assert start["initial_sdk_metrics"] == previous["sdk_metrics"]
    assert start["initial_leaf_event_id"] == previous["leaf_event_id"]
    assert start["initial_last_event_seq"] == previous["last_event_seq"]
    assert start["initial_sdk_metrics"]["cost_entries"] == 1
    assert journal_rows[-1]["data"]["sdk_metrics"]["cost_entries"] == 2
    assert ("capture_gap:spool_lost" in kinds(journal_rows)) == (lose == "folder")


def test_durable_sequence_survives_a_missing_event_file(provider, tmp_path, spool):
    conversation_id = uuid4()
    provider.script(text_reply("first"))
    with opened(provider, tmp_path, conversation_id) as conversation:
        conversation.send_message("One.")
        conversation.run()
        original_count = len(conversation.state.events)
    (old,) = journals(spool, conversation_id)
    (lost,) = (tmp_path / "conversations").rglob("event-00001-*")
    lost.unlink()
    with opened(provider, tmp_path, conversation_id) as conversation:
        conversation.send_message("Two.")

    (new,) = set(journals(spool, conversation_id)) - {old}
    captured = rows(new)
    start = captured[0]["data"]
    assert start["initial_event_count"] == original_count - 1
    assert start["initial_last_event_seq"] == original_count - 1
    event = next(r["data"] for r in captured if r["kind"] == "event")
    assert event["event_index"] == original_count - 1
    assert event["event_seq"] == original_count
    assert captured[-1]["data"]["last_event_seq"] == original_count


def test_metrics_differentiate_missing_from_explicit_zero(provider, tmp_path, spool):
    conversation_id = uuid4()
    provider.script(text_reply("first", cost="0"))
    with opened(provider, tmp_path, conversation_id) as conversation:
        conversation.send_message("One.")
        conversation.run()
    captured = rows(journals(spool, conversation_id)[0])
    start = captured[0]["data"]["initial_sdk_metrics"]
    end = captured[-1]["data"]["sdk_metrics"]
    assert start["cost_entries"] == 0
    assert start["cost"] is start["usage"] is None
    assert end["cost_entries"] == 1
    assert end["cost"] == 0.0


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

    journal_rows = rows(journals(spool, conversation_id)[0])
    kind_list = kinds(journal_rows)
    assert kind_list.index("tool_start") < kind_list.index("tool_batch_interrupted")
    assert kind_list.index("run_end") < kind_list.index("tool_result")
    assert kind_list.index("tool_result") < kind_list.index("tool_late_result")
    (run_id,) = {row["run_id"] for row in journal_rows if row["kind"] == "run_start"}
    assert run_id is not None
    tool_rows = [row for row in journal_rows if row["kind"].startswith("tool_")]
    assert {row["run_id"] for row in tool_rows} == {run_id}


def test_unset_spool_opens_nothing(tmp_path, monkeypatch):
    monkeypatch.delenv(SPOOL_ENV, raising=False)
    assert TrajectoryCapture.for_conversation(str(uuid4()), resumed=False) is None
    assert list(Path(tmp_path).iterdir()) == []


def open_capture(conversation_id: UUID) -> TrajectoryCapture:
    capture = TrajectoryCapture.for_conversation(str(conversation_id), resumed=False)
    assert capture is not None
    return capture


@pytest.mark.parametrize("reason", ["row_too_large", "row_queue_limit"])
def test_oversized_reply_keeps_accounting_and_next_turn(
    provider, tmp_path, spool, monkeypatch, reason
):
    monkeypatch.setattr(trajectory_journal, "MAX_ROW_BYTES", 64 * 1024)
    if reason == "row_queue_limit":
        monkeypatch.setattr(trajectory_journal, "_QUEUE_BYTES", 128 * 1024)
    conversation_id = uuid4()
    provider.script(text_reply("big " * 65536), text_reply("done"))
    with opened(provider, tmp_path, conversation_id) as conversation:
        for message in ("Hi.", "Continue."):
            conversation.send_message(message)
            conversation.run()

    captured = rows(journals(spool, conversation_id)[0])
    assert "capture_gap:queue_overflow" not in kinds(captured)
    first, second = [r["data"] for r in captured if r["kind"] == "attempt_end"]
    assert first["status"] == second["status"] == "completed"
    assert first["reported_usage"] == {"prompt_tokens": 11, "completion_tokens": 3}
    assert first["cost"] == 0.0005
    assert first["raw_response"] is None
    assert first["raw_response_omitted"] == reason
    assert "done" in payload(captured, second["raw_response"])
    gaps = [r["data"] for r in captured if r["kind"] == "capture_gap"]
    assert any(
        g["row_kind"] == "attempt_response"
        and g["attempt_id"] == first["attempt_id"]
        and g["kind"] == reason
        for g in gaps
    )
    assert kinds(captured)[-2:] == ["run_end", "capture_end"]


def test_oversized_rows_in_flight_do_not_disable_smaller_rows(spool, monkeypatch):
    monkeypatch.setattr(trajectory_journal, "MAX_ROW_BYTES", 64 * 1024)
    monkeypatch.setattr(trajectory_journal, "_QUEUE_BYTES", 128 * 1024)
    conversation_id = uuid4()
    capture = open_capture(conversation_id)
    path = started_journal(spool, conversation_id)
    blocker = sqlite3.connect(path)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        for value in ("a" * 80000, "b" * 80000, "after"):
            capture.event(message_event(value))
    finally:
        blocker.close()
        capture.close()
    assert kinds(rows(path)) == [
        "capture_start",
        "capture_gap:row_too_large",
        "capture_gap:row_queue_limit",
        "event",
        "capture_end",
    ]


@pytest.mark.parametrize(
    ("kind", "ids"),
    [
        ("tool_start", {"action_id": "a", "tool_call_id": "call"}),
        ("tool_result", {"action_id": "a", "tool_call_id": "call"}),
        ("child_operation", {"action_id": "a", "child_conversation_id": "child"}),
    ],
)
def test_gap_preserves_tool_and_child_links(spool, kind, ids):
    conversation_id = uuid4()
    capture = open_capture(conversation_id)
    capture._writer.submit(Row(kind, {**ids, "payload": object()}))
    capture.close()

    (gap,) = [
        r["data"]
        for r in rows(journals(spool, conversation_id)[0])
        if r["kind"] == "capture_gap"
    ]
    assert gap == {
        "kind": "row_unencodable",
        "row_kind": kind,
        "error_type": "TypeError",
        **ids,
    }


def test_queue_overflow_stops_the_capture(spool, monkeypatch):
    monkeypatch.setattr(trajectory_journal, "_QUEUE_BYTES", 1024 * 1024)
    conversation_id = uuid4()
    capture = open_capture(conversation_id)
    journal = started_journal(spool, conversation_id)
    blocker = sqlite3.connect(journal, isolation_level=None)
    blocker.execute("BEGIN EXCLUSIVE")
    try:
        for index in range(20):
            capture.event(message_event(f"{index}" + "x" * 100_000))
        assert not capture.enabled
    finally:
        blocker.execute("COMMIT")
        blocker.close()
    capture.close()

    kind_list = kinds(rows(journal))
    assert 0 < kind_list.count("event") < 20
    assert kind_list[-2:] == ["capture_gap:queue_overflow", "capture_end"]


def fail_writes(monkeypatch, times: int | None) -> Callable[..., None]:
    """From the first write of an event on, fail ``times`` writes (None: all)."""
    write = trajectory_journal.Journal.write
    state = {"failing": False, "left": times}

    def flaky(self, rows):
        state["failing"] = state["failing"] or any(r.kind == "event" for r in rows)
        if state["failing"] and state["left"] != 0:
            if state["left"] is not None:
                state["left"] -= 1
            raise sqlite3.OperationalError("disk I/O error")
        write(self, rows)

    monkeypatch.setattr(trajectory_journal.Journal, "write", flaky)
    return write


def test_transient_write_fault_retries_the_original_events(spool, monkeypatch):
    conversation_id = uuid4()
    capture = open_capture(conversation_id)
    path = started_journal(spool, conversation_id)
    fail_writes(monkeypatch, 2)
    capture.event(message_event("retry"))
    capture.close()
    assert kinds(rows(path)) == ["capture_start", "event", "capture_end"]


def test_ambiguous_commit_does_not_duplicate_or_skip_the_next_event(spool, monkeypatch):
    conversation_id = uuid4()
    capture = open_capture(conversation_id)
    path = started_journal(spool, conversation_id)
    original = Journal.write
    fail = True

    def ambiguous(self, batch):
        nonlocal fail
        original(self, batch)
        if fail and any(row.kind == "event" for row in batch):
            fail = False
            raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(Journal, "write", ambiguous)
    capture.event(message_event("first"))
    wait_for(lambda: last_row(path)[0] == 2)
    capture.event(message_event("second"))
    capture.close()

    captured = rows(path)
    assert kinds(captured) == ["capture_start", "event", "event", "capture_end"]
    assert [r["seq"] for r in captured] == [1, 2, 3, 4]
    assert len({r["id"] for r in captured}) == 4


def test_exhausted_write_retries_record_the_gap_before_the_end(spool, monkeypatch):
    conversation_id = uuid4()
    capture = open_capture(conversation_id)
    journal = started_journal(spool, conversation_id)
    fail_writes(monkeypatch, 4)
    capture.event(message_event("lost"))
    wait_for(lambda: not capture.enabled)
    capture.close()

    assert kinds(rows(journal)) == [
        "capture_start",
        "capture_gap:writer_failed",
        "capture_end",
    ]


def test_persistent_write_fault_withholds_the_end(spool, monkeypatch):
    conversation_id = uuid4()
    capture = open_capture(conversation_id)
    journal = started_journal(spool, conversation_id)
    write = fail_writes(monkeypatch, None)
    capture.event(message_event("lost"))
    capture.close()

    assert kinds(rows(journal)) == ["capture_start"]
    monkeypatch.setattr(trajectory_journal.Journal, "write", write)
    reopened = TrajectoryCapture.for_conversation(str(conversation_id), resumed=True)
    assert reopened is not None
    reopened.close()
    assert kinds(rows(journal)) == [
        "capture_start",
        "capture_gap:unclean_reopen",
        "capture_end",
    ]


def test_reopening_an_empty_journal_marks_the_lost_load(spool, monkeypatch):
    def failing(self, rows):
        raise sqlite3.OperationalError("disk I/O error")

    write = trajectory_journal.Journal.write
    monkeypatch.setattr(trajectory_journal.Journal, "write", failing)
    conversation_id = uuid4()
    open_capture(conversation_id).close()
    (journal,) = journals(spool, conversation_id)
    assert rows(journal) == []

    monkeypatch.setattr(trajectory_journal.Journal, "write", write)
    reopened = TrajectoryCapture.for_conversation(str(conversation_id), resumed=True)
    assert reopened is not None
    reopened.close()
    journal_rows = rows(journal)
    assert kinds(journal_rows) == [
        "capture_start",
        "capture_gap:unclean_reopen",
        "capture_end",
    ]
    assert journal_rows[0]["data"]["capture_id"] == journal.stem
    assert (
        journal_rows[1]["data"]["sdk_version"]
        == (journal_rows[0]["data"]["sdk_version"])
    )


def test_loss_markers_survive_until_their_gaps_commit(spool, monkeypatch):
    conversation_id = uuid4()
    folder = spool / conversation_id.hex
    folder.mkdir(parents=True)
    missing = folder / f"{uuid4().hex}.lock"
    uncaptured = folder / f"{uuid4().hex}.not_captured"
    for path in (missing, uncaptured):
        path.touch()

    def failing(self, rows):
        raise sqlite3.OperationalError("disk I/O error")

    with monkeypatch.context() as broken:
        broken.setattr(Journal, "write", failing)
        open_capture(conversation_id).close()
    assert missing.exists() and uncaptured.exists()
    open_capture(conversation_id).close()
    assert not missing.exists() and not uncaptured.exists()
    captured = rows(journals(spool, conversation_id)[0])
    assert kinds(captured).count("capture_gap:journal_lost") == 1
    assert kinds(captured).count("capture_gap:load_not_captured") == 1


def test_held_journal_keeps_its_committed_wal(spool):
    conversation_id = uuid4()
    capture = open_capture(conversation_id)
    path = started_journal(spool, conversation_id)
    capture.event(message_event("before"))
    wait_for(lambda: last_row(path)[0] == 2)
    expected = list(iter_rows(path))
    held = path.with_name(f"{path.name}.held")
    try:
        assert trajectory_journal.set_aside(path, "held", held_ok=True)
        assert list(iter_rows(held)) == expected
        capture.event(message_event("after"))
    finally:
        capture.close()
    assert list(iter_rows(held)) == expected


def test_open_failure_releases_the_journal_for_the_next_load(spool, monkeypatch):
    conversation_id = uuid4()

    def failing(self, rows, lost):
        raise PermissionError

    with monkeypatch.context() as broken:
        broken.setattr(trajectory_journal.JournalWriter, "_queue_first", failing)
        open_capture(conversation_id).close()
    reopened = open_capture(conversation_id)
    reopened.event(message_event("retry"))
    reopened.close()
    (path,) = journals(spool, conversation_id)
    assert kinds(rows(path)) == [
        "capture_start",
        "capture_gap:unclean_reopen",
        "capture_gap:load_not_captured",
        "event",
        "capture_end",
    ]


def test_overlapping_closes_only_wait_for_older_writers(spool, monkeypatch):
    conversation_id = uuid4()
    ready = threading.Event()
    open_journal = trajectory_journal.JournalWriter._open

    def gated(self):
        ready.wait(5)
        return open_journal(self)

    monkeypatch.setattr(trajectory_journal.JournalWriter, "_open", gated)
    monkeypatch.setattr(trajectory_journal, "_CLOSE_SECONDS", 2.0)
    first, second = open_capture(conversation_id), open_capture(conversation_id)
    threads = [threading.Thread(target=c.close) for c in (first, second)]
    for thread in threads:
        thread.start()
    try:
        wait_for(lambda: {first._writer, second._writer} <= trajectory_journal._CLOSING)
        ready.set()
        wait_for(lambda: all(not t.is_alive() for t in threads), timeout=1.5)
    finally:
        ready.set()
        for thread in threads:
            thread.join(3)
    assert len(journals(spool, conversation_id)) == 2


@pytest.mark.parametrize("retire", ["close", "delete"])
def test_reopen_checks_the_journal_under_lock(spool, monkeypatch, retire):
    conversation_id = uuid4()
    capture = open_capture(conversation_id)
    path = started_journal(spool, conversation_id)
    original = trajectory_journal.lock
    released = False

    def retire_before_lock(candidate, *, create=True):
        nonlocal released
        if candidate == path.with_suffix(".lock") and not released:
            released = True
            capture.close()
            if retire == "delete":
                path.unlink()
                candidate.unlink()
        return original(candidate, create=create)

    monkeypatch.setattr(trajectory_journal, "lock", retire_before_lock)
    reopened = open_capture(conversation_id)
    reopened.event(message_event("next"))
    reopened.close()
    assert released
    if retire == "close":
        assert kinds(rows(path)) == ["capture_start", "capture_end"]
    else:
        assert not path.exists()
    (new,) = [p for p in journals(spool, conversation_id) if p != path]
    assert kinds(rows(new)) == ["capture_start", "event", "capture_end"]


def test_unserializable_response_is_a_gap_not_a_stop(spool):
    class Broken(BaseModel):
        def model_dump(self, *args, **kwargs):
            raise RuntimeError("cannot dump")

    conversation_id = uuid4()
    capture = open_capture(conversation_id)
    with bind_capture(capture):

        @capture_attempt("agent")
        def call() -> None:
            record_request({"messages": [], "stream": True}, "chat")
            record_fragment(Broken())
            record_response(Broken())

        call()
    assert capture.enabled
    capture.event(message_event("after"))
    capture.close()

    journal_rows = rows(journals(spool, conversation_id)[0])
    replaced = [
        (row["data"]["kind"], row["data"]["row_kind"])
        for row in journal_rows
        if row["kind"] == "capture_gap"
    ]
    assert replaced == [
        ("row_unencodable", "attempt_response"),
        ("row_unencodable", "stream_fragment"),
    ]
    assert kinds(journal_rows)[-3:] == ["attempt_end", "event", "capture_end"]
    path = journals(spool, conversation_id)[0]
    db = sqlite3.connect(path)
    column = [kind for (kind,) in db.execute("SELECT kind FROM rows ORDER BY seq")]
    db.close()
    assert column == [row["kind"] for row in journal_rows]


def test_sub_agent_rows_carry_the_parent_run_id(spool):
    parent_id, child_id = uuid4(), uuid4()
    parent = open_capture(parent_id)
    with capture_run(parent, lambda: "finished"):
        child = TrajectoryCapture.for_conversation(
            str(child_id), resumed=False, delegated=True
        )
        assert child is not None
        child.event(message_event("task"))
    parent.close()

    journal_rows = rows(journals(spool, parent_id)[0])
    (run_id,) = [row["run_id"] for row in journal_rows if row["kind"] == "run_start"]
    (event,) = [row for row in journal_rows if row["kind"] == "event"]
    assert event["data"]["conversation_id"] == child_id.hex
    assert event["run_id"] == run_id


def test_parent_and_child_event_ids_have_independent_scopes(spool):
    parent_id, child_id = uuid4(), uuid4()
    parent = open_capture(parent_id)
    with capture_run(parent, lambda: "finished"):
        event = message_event("parent")
        parent.event(event)
        child = TrajectoryCapture.for_conversation(
            str(child_id), resumed=False, delegated=True
        )
        assert child is not None
        repeated = message_event("child").model_copy(update={"id": event.id})
        child.event(repeated)
        child.event(repeated)
    parent.close()
    captured = rows(journals(spool, parent_id)[0])
    outer, inner = [row for row in captured if row["kind"] == "event"]
    assert outer["id"] != inner["id"]
    assert outer["data"]["event_id"] == inner["data"]["event_id"] == event.id
    assert inner["data"]["conversation_id"] == child_id.hex
    assert payload(captured, inner["data"]["body"]) == json.loads(
        repeated.model_dump_json(exclude_none=True)
    )


def test_a_model_encodes_the_same_borrowed_or_owned():
    event = message_event("same")
    borrowed = Payload(event).encode()
    assert borrowed == Payload(event, owned=True).encode()
    assert "null" not in borrowed.decode()


def test_spool_budget_is_shared_by_concurrent_journals(spool, monkeypatch):
    monkeypatch.setenv(SPOOL_MAX_BYTES_ENV, str(2 * 1024 * 1024))
    monkeypatch.setattr(trajectory_journal, "_CHECK_BYTES", 64 * 1024)
    conversation_ids = [uuid4() for _ in range(3)]
    captures = [open_capture(conversation_id) for conversation_id in conversation_ids]
    for index in range(8):
        for capture in captures:
            capture.event(message_event(f"{index}" + "x" * 128 * 1024))
        time.sleep(0.05)
    for capture in captures:
        capture.close()

    kind_lists = [kinds(rows(journals(spool, id_)[0])) for id_ in conversation_ids]
    assert any("capture_gap:spool_full" in kind_list for kind_list in kind_lists)
    assert all(kind_list[-1] == "capture_end" for kind_list in kind_lists)
    assert sum(kind_list.count("event") for kind_list in kind_lists) < 24
    assert spool_bytes(spool) < 4 * 1024 * 1024


def test_low_free_space_stops_the_capture(spool, monkeypatch):
    disk_usage = shutil.disk_usage
    monkeypatch.setattr(
        shutil, "disk_usage", lambda path: disk_usage(path)._replace(free=1024**2)
    )
    conversation_id = uuid4()
    capture = open_capture(conversation_id)
    capture.event(message_event("lost"))
    capture.close()

    assert kinds(rows(journals(spool, conversation_id)[0])) == [
        "capture_start",
        "capture_gap:spool_full",
        "capture_end",
    ]


def low_disk(monkeypatch) -> dict[str, bool]:
    """Report 1 MiB free on the spool's filesystem while ``low["on"]``."""
    disk_usage = shutil.disk_usage
    low = {"on": True}

    def usage(path):
        found = disk_usage(path)
        return found._replace(free=1024**2) if low["on"] else found

    monkeypatch.setattr(shutil, "disk_usage", usage)
    return low


def captures(spool: Path, conversation_id: UUID) -> list[list[dict]]:
    found = [rows(path) for path in journals(spool, conversation_id)]
    return sorted(found, key=lambda capture: capture[0]["time"])


def test_capture_restarts_once_space_is_back(spool, monkeypatch):
    monkeypatch.setattr(trajectory_journal, "_RESTART_SECONDS", 0.0)
    disk = low_disk(monkeypatch)
    conversation_id = uuid4()
    capture = open_capture(conversation_id)
    capture.event(message_event("lost"))
    wait_for(lambda: not capture.enabled)

    disk["on"] = False
    capture.restart(None)
    kept = message_event("kept")
    capture.event(kept)
    capture.close()

    first, second = captures(spool, conversation_id)
    assert kinds(first) == ["capture_start", "capture_gap:spool_full", "capture_end"]
    assert kinds(second) == ["capture_start", "event", "capture_end"]
    start = second[0]["data"]
    assert start["reason"] == "restart"
    assert start["conversation_id"] == conversation_id.hex
    assert start["capture_id"] != first[0]["data"]["capture_id"]
    assert second[1]["data"]["event_id"] == kept.id


def test_restart_waits_longer_while_the_spool_stays_full(spool, monkeypatch):
    monkeypatch.setattr(trajectory_journal, "_RESTART_SECONDS", 0.5)
    low_disk(monkeypatch)
    conversation_id = uuid4()
    capture = open_capture(conversation_id)
    writer = capture._writer
    capture.event(message_event("lost"))
    wait_for(lambda: not capture.enabled)
    assert not writer.restartable

    wait_for(lambda: writer.restartable)
    capture.restart(None)
    assert capture.enabled
    capture.event(message_event("also lost"))
    wait_for(lambda: not capture.enabled)
    assert not writer.restartable
    capture.close()

    (journal,) = journals(spool, conversation_id)
    assert kinds(rows(journal)) == [
        "capture_start",
        "capture_gap:spool_full",
        "capture_end",
    ]


def test_failed_hook_is_never_restarted(spool, monkeypatch):
    monkeypatch.setattr(trajectory_journal, "_RESTART_SECONDS", 0.0)
    conversation_id = uuid4()
    capture = open_capture(conversation_id)
    capture._writer.fail("hook_failed", RuntimeError("boom"))
    assert not capture._writer.restartable

    capture.restart(None)
    capture.event(message_event("lost"))
    capture.close()

    (journal,) = journals(spool, conversation_id)
    assert kinds(rows(journal)) == [
        "capture_start",
        "capture_gap:hook_failed",
        "capture_end",
    ]


def test_capture_restarts_after_a_write_fault(spool, monkeypatch):
    monkeypatch.setattr(trajectory_journal, "_RESTART_SECONDS", 0.0)
    conversation_id = uuid4()
    capture = open_capture(conversation_id)
    started_journal(spool, conversation_id)
    fail_writes(monkeypatch, 4)
    capture.event(message_event("lost"))
    wait_for(lambda: not capture.enabled)

    capture.restart(None)
    capture.event(message_event("kept"))
    capture.close()

    first, second = captures(spool, conversation_id)
    assert kinds(first) == [
        "capture_start",
        "capture_gap:writer_failed",
        "capture_end",
    ]
    assert kinds(second) == ["capture_start", "event", "capture_end"]


def test_capture_restarts_after_a_queue_overflow(spool, monkeypatch):
    monkeypatch.setattr(trajectory_journal, "_QUEUE_BYTES", 1024 * 1024)
    monkeypatch.setattr(trajectory_journal, "_RESTART_SECONDS", 0.0)
    conversation_id = uuid4()
    capture = open_capture(conversation_id)
    journal = started_journal(spool, conversation_id)
    blocker = sqlite3.connect(journal, isolation_level=None)
    blocker.execute("BEGIN EXCLUSIVE")
    try:
        for index in range(20):
            capture.event(message_event(f"{index}" + "x" * 100_000))
        assert not capture.enabled
    finally:
        blocker.execute("COMMIT")
        blocker.close()

    capture.restart(None)
    capture.event(message_event("kept"))
    capture.close()

    first, second = captures(spool, conversation_id)
    assert kinds(first)[-2:] == ["capture_gap:queue_overflow", "capture_end"]
    assert kinds(second) == ["capture_start", "event", "capture_end"]


def test_failed_restart_keeps_the_old_capture_and_no_new_journal(spool, monkeypatch):
    monkeypatch.setattr(trajectory_journal, "_RESTART_SECONDS", 0.0)
    disk = low_disk(monkeypatch)
    conversation_id = uuid4()
    capture = open_capture(conversation_id)
    capture.event(message_event("lost"))
    wait_for(lambda: not capture.enabled)
    disk["on"] = False
    write = Journal.write
    refusing = {"on": True}

    def refuse_end(self, batch):
        if refusing["on"] and any(row.kind == "capture_end" for row in batch):
            raise sqlite3.OperationalError("disk I/O error")
        write(self, batch)

    monkeypatch.setattr(Journal, "write", refuse_end)
    capture.restart(None)
    capture.event(message_event("lost too"))
    wait_for(lambda: not capture.enabled)
    refusing["on"] = False
    capture.close()

    (journal,) = journals(spool, conversation_id)
    assert kinds(rows(journal)) == [
        "capture_start",
        "capture_gap:spool_full",
        "capture_end",
    ]
    assert [path.name for path in journal.parent.glob("*.lock")] == [
        f"{journal.stem}.lock"
    ]


def test_conversation_capture_restarts_on_the_next_turn(
    provider, tmp_path, spool, monkeypatch
):
    monkeypatch.setattr(trajectory_journal, "_RESTART_SECONDS", 0.0)
    disk = low_disk(monkeypatch)
    conversation_id = uuid4()
    provider.script(text_reply("first"), text_reply("second"))
    with opened(provider, tmp_path, conversation_id) as conversation:
        conversation.send_message("One.")
        conversation.run()
        trajectory = conversation._trajectory
        assert trajectory is not None
        wait_for(lambda: not trajectory.enabled)
        disk["on"] = False
        before = len(conversation.state.events)
        conversation.send_message("Two.")
        conversation.run()
        later = [event.id for event in list(conversation.state.events)[before:]]

    first, second = captures(spool, conversation_id)
    assert kinds(first) == ["capture_start", "capture_gap:spool_full", "capture_end"]
    start = second[0]["data"]
    assert start["reason"] == "restart"
    assert start["initial_event_count"] == before
    assert start["configured_model"] == "openai/gpt-4o-mini"
    assert [row["data"]["event_id"] for row in second if row["kind"] == "event"] == (
        later
    )
    assert kinds(second).count("run_start") == kinds(second).count("run_end") == 1
    assert kinds(second)[-1] == "capture_end"


def test_unreadable_journal_is_set_aside_and_reported_once(spool):
    conversation_id = uuid4()
    folder = spool / conversation_id.hex
    folder.mkdir(parents=True)
    broken = folder / f"{uuid4().hex}.sqlite3"
    broken.write_bytes(b"not a database" * 100)

    def resume() -> list[str]:
        before = set(journals(spool, conversation_id))
        capture = TrajectoryCapture.for_conversation(str(conversation_id), resumed=True)
        assert capture is not None
        capture.close()
        (new,) = set(journals(spool, conversation_id)) - before
        return kinds(rows(new))

    assert resume() == ["capture_start", "capture_gap:spool_lost", "capture_end"]
    assert not broken.exists()
    assert broken.with_name(f"{broken.name}.corrupt").exists()
    assert resume() == ["capture_start", "capture_end"]


@pytest.mark.parametrize("lose", ["spool", "files", "replaced"])
def test_writer_goes_on_in_a_new_capture_when_its_journal_is_removed(spool, lose):
    conversation_id = uuid4()
    capture = open_capture(conversation_id)
    capture.event(message_event("before"))
    old = started_journal(spool, conversation_id)
    wait_for(lambda: last_row(old)[0] == 2)
    if lose == "spool":
        shutil.rmtree(spool)
    elif lose == "files":
        for path in old.parent.glob(f"{old.name}*"):
            path.unlink()
    else:
        shutil.copyfile(old, old.with_name("copy"))
        old.with_name("copy").replace(old)
    capture.event(message_event("after"))
    capture.close()

    (new,) = set(journals(spool, conversation_id)) - {old}
    journal_rows = rows(new)
    assert kinds(journal_rows) == [
        "capture_start",
        "capture_gap:journal_lost",
        "event",
        "capture_end",
    ]
    assert journal_rows[0]["data"]["capture_id"] == new.stem
    assert journal_rows[1]["data"]["lost_capture_id"] == old.stem
    assert not old.with_suffix(".lock").exists()


def test_journal_removed_between_loads_is_reported_once(spool):
    conversation_id = uuid4()
    first = open_capture(conversation_id)
    first.event(message_event("lost"))
    first.close()
    (old,) = journals(spool, conversation_id)
    for path in old.parent.glob(f"{old.name}*"):
        path.unlink()

    def resume() -> list[dict]:
        before = set(journals(spool, conversation_id))
        capture = TrajectoryCapture.for_conversation(str(conversation_id), resumed=True)
        assert capture is not None
        capture.close()
        (new,) = set(journals(spool, conversation_id)) - before
        return rows(new)

    journal_rows = resume()
    assert kinds(journal_rows) == [
        "capture_start",
        "capture_gap:journal_lost",
        "capture_end",
    ]
    assert journal_rows[1]["data"]["lost_capture_id"] == old.stem
    assert kinds(resume()) == ["capture_start", "capture_end"]


def test_row_and_its_newline_fit_the_row_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(trajectory_journal, "MAX_ROW_BYTES", 4096)
    path = tmp_path / "journal.sqlite3"
    fd = lock(path.with_suffix(".lock"))
    assert fd is not None
    journal = Journal(path, fd)
    try:
        journal.write([Row("event", {"body": Payload("a")})])
        (small,) = iter_rows(path)
        filler = "b" * (4096 - len(small) + 1)
        journal.write([Row("event", {"body": Payload(filler)})])
    finally:
        journal.close()

    written = list(iter_rows(path))
    assert all(len(row) + len(b"\n") <= 4096 for row in written)
    assert json.loads(written[1])["data"]["kind"] == "row_too_large"


@pytest.mark.parametrize("branch", [False, True])
def test_fork_records_only_a_fork_row(provider, tmp_path, spool, branch):
    conversation_id = uuid4()
    provider.script(text_reply("first"))
    with opened(provider, tmp_path, conversation_id) as conversation:
        conversation.send_message("One.")
        conversation.run()
        from_event_id = conversation.state.events[0].id if branch else None
        fork = conversation.fork(from_event_id=from_event_id)
        fork.close()
    (source,) = journals(spool, conversation_id)

    (journal,) = journals(spool, fork.id)
    journal_rows = rows(journal)
    assert kinds(journal_rows) == ["capture_start", "fork", "capture_end"]
    assert journal_rows[0]["data"]["reason"] == "new"
    assert journal_rows[1]["data"] == {
        "source_conversation_id": conversation_id.hex,
        "from_event_id": from_event_id,
    }
    assert "fork" not in kinds(rows(source))
