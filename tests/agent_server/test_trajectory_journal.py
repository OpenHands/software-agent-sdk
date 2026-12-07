import asyncio
import gzip
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
from contextlib import closing
from pathlib import Path
from select import select as wait_for_readable
from time import monotonic
from uuid import uuid4
from zipfile import ZipFile

import httpx
import pytest
from filelock import Timeout
from litellm import ModelResponse
from litellm.exceptions import RateLimitError
from litellm.types.utils import Delta, ModelResponseStream, StreamingChoices, Usage
from pydantic import SecretStr

from openhands.agent_server.conversation_lease import (
    ConversationLease,
    ConversationLeaseHeldError,
)
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.persistence import trajectory_webhook
from openhands.agent_server.persistence.trajectory_archive import (
    ArchiveGap,
    DirectoryStore,
    ObjectRef,
    coverage,
    read_seal,
    read_segments,
    seal_journal,
)
from openhands.agent_server.persistence.trajectory_gcs import GCSStore, _MissingObject
from openhands.agent_server.persistence.trajectory_validation import (
    Admission,
    Candidate,
    CandidateSource,
    LegacyInventory,
    compare,
    read_witness,
    select,
    verify_candidate,
)
from openhands.sdk import Agent, LocalConversation
from openhands.sdk.agent.parallel_executor import ParallelToolExecutor
from openhands.sdk.conversation.request import StartConversationRequest
from openhands.sdk.conversation.resource_lock_manager import ResourceLockManager
from openhands.sdk.event import (
    ActionEvent,
    Event,
    MessageEvent,
    ObservationEvent,
    UserRejectObservation,
)
from openhands.sdk.event.tool_outcomes import (
    bind_tool_result_execution,
    committed_tool_outcome,
)
from openhands.sdk.llm import LLM, Message, MessageToolCall, TextContent
from openhands.sdk.observability import trajectory_writer
from openhands.sdk.observability.trajectory_capture import (
    ShadowCapture,
    ShadowCheckpointError,
    capture_operation,
    capture_run,
    use_admission,
    use_ingress,
)
from openhands.sdk.observability.trajectory_journal import (
    Journal,
    JournalEntry,
    boundary_evidence,
    encode,
)
from openhands.sdk.tool.builtins.think import ThinkObservation, ThinkTool
from openhands.sdk.workspace import LocalWorkspace


def _records(journal: Journal, root: Path):
    store = DirectoryStore(root)
    ref = seal_journal(journal, store, records_per_segment=2)
    return list(read_segments(store, read_seal(store, ref)))


@pytest.mark.parametrize("spelling", ["canonical", "upper", "hex", "padded"])
def test_conversation_shadow_preserves_legacy_and_model_input(
    tmp_path, monkeypatch, spelling
):
    ids = [uuid4(), uuid4()]
    root = tmp_path / "spool"
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_SPOOL", str(root))
    enrolled = {
        "canonical": str(ids[1]),
        "upper": str(ids[1]).upper(),
        "hex": ids[1].hex,
        "padded": f" {ids[1]} ",
    }[spelling]
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_IDS", f"invalid,,{enrolled}")
    wire = []

    def provider(**kwargs):
        wire.append(kwargs)
        result = ModelResponse(
            id="same-provider-id",
            model="gpt-4o",
            usage=Usage(prompt_tokens=5, completion_tokens=2, total_tokens=7),
            choices=[{"index": 0, "message": {"role": "assistant", "content": "done"}}],
        )
        if "logger_fn" in kwargs:
            kwargs["logger_fn"](
                {
                    "log_event_type": "post_api_call",
                    "original_response": result.model_dump(),
                }
            )
        return result

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", provider)
    agent = Agent(llm=LLM(model="gpt-4o", api_key=SecretStr("never-archive-this-key")))
    for cid in ids:
        conversation = LocalConversation(
            agent,
            workspace=str(tmp_path),
            conversation_id=cid,
            visualizer=None,
        )
        with use_ingress("input-1"):
            conversation.send_message("same question")
        conversation.run()
        assert any(
            isinstance(event, MessageEvent) and event.source == "agent"
            for event in conversation.state.events
        )
        conversation.close()
        if cid == ids[1]:
            assert conversation._trajectory is not None
            assert not conversation._trajectory.enabled

    assert sorted(path.stem for path in root.glob("*.sqlite3")) == [str(ids[1])]
    records = _records(Journal(root, str(ids[1])), tmp_path / "archive")
    (request,) = (item for item in records if item.record.kind == "attempt_start")
    assert request.model_input()["messages"] == wire[-1]["messages"]
    assert request.model_input()["tools"] == wire[-1]["tools"]
    assert "never-archive-this-key" not in str(records)
    report = coverage(iter(records))
    (usage,) = (
        item.record.data for item in records if item.record.kind == "attempt_usage"
    )
    assert usage["tokens"]["prompt_tokens"] == 5
    assert usage["requested_model"] == usage["served_model"] == "gpt-4o"
    assert list(report.inputs) == ["input-1"]
    assert list(report.runs.values()) == ["finished"]
    assert set(report.model_responses.values()) == {"unavailable"}
    assert not report.missing_links


@pytest.mark.parametrize(
    ("raw_usage", "expected_tokens"),
    [
        (None, None),
        ({"prompt_tokens": 5}, {"prompt_tokens": 5}),
        (
            {
                "prompt_tokens": 5,
                "completion_tokens": 0,
                "prompt_tokens_details": {"cached_tokens": 0},
            },
            {"prompt_tokens": 5, "completion_tokens": 0, "cache_read_tokens": 0},
        ),
    ],
)
def test_chat_usage_retains_only_observed_counters(
    tmp_path, monkeypatch, raw_usage, expected_tokens
):
    journal = Journal(tmp_path / "spool", "conversation")
    logged = []

    def provider(**kwargs):
        kwargs["logger_fn"](
            {
                "log_event_type": "post_api_call",
                "original_response": encode(
                    {"object": "chat.completion", "id": "usage", "usage": raw_usage}
                ).decode(),
            }
        )
        result = ModelResponse(
            id="usage",
            model="response-alias",
            usage=Usage(**(raw_usage or {})),
            choices=[{"index": 0, "message": {"role": "assistant", "content": "done"}}],
        )
        result._response_headers = {"X-LiteLLM-Response-Cost": "0"}
        return result

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", provider)
    llm = LLM(model="openai/gpt-4o", api_key=SecretStr("local"))
    with capture_run(ShadowCapture(journal), lambda: None, lambda: "finished"):
        llm.completion(
            [Message(role="user", content=[TextContent(text="test")])],
            logger_fn=logged.append,
        )

    (usage,) = (
        row.record.data
        for row in _records(journal, tmp_path / "archive")
        if row.record.kind == "attempt_usage"
    )
    assert len(logged) == 1
    assert usage["tokens"] == expected_tokens
    assert usage["evidence_version"] == 1
    assert usage["requested_model"] == "openai/gpt-4o"
    assert usage["served_model"] == "response-alias"
    assert usage["cost_source"] == "provider_header"
    assert usage["cost_usd"] == 0


@pytest.mark.parametrize("stream", [False, True])
def test_chat_usage_does_not_promote_unsupported_adapter_values(
    tmp_path, monkeypatch, stream
):
    journal = Journal(tmp_path / "spool", "conversation")

    def provider(**_kwargs):
        usage = Usage(prompt_tokens=5, completion_tokens=1, cost=0.25)
        if not stream:
            return ModelResponse(
                id="usage",
                model="gpt-4o",
                usage=usage,
                choices=[
                    {"index": 0, "message": {"role": "assistant", "content": "done"}}
                ],
            )
        return iter(
            [
                ModelResponseStream(
                    id="usage",
                    model="gpt-4o",
                    choices=[StreamingChoices(delta=Delta(content="done"), index=0)],
                ),
                ModelResponseStream(
                    id="usage",
                    model="gpt-4o",
                    choices=[],
                    usage=usage,
                ),
            ]
        )

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", provider)
    llm = LLM(model="gpt-4o", api_key=SecretStr("local"), stream=stream)
    with capture_run(ShadowCapture(journal), lambda: None, lambda: "finished"):
        llm.completion(
            [Message(role="user", content=[TextContent(text="test")])],
            on_token=lambda _: None,
        )
    assert llm.metrics.accumulated_cost == 0.25
    (usage,) = (
        row.record.data
        for row in _records(journal, tmp_path / "archive")
        if row.record.kind == "attempt_usage"
    )
    assert usage["tokens"] is None
    assert usage["cost_usd"] is usage["cost_source"] is None


_CHECKPOINT_CONVERSATION_ID = "12345678-9abc-4def-8123-456789abcdef"
_CHECKPOINT_FILE = f".trajectory-{_CHECKPOINT_CONVERSATION_ID}.zip"


def _checkpoint_capture(root, persistent, monkeypatch):
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_IDS", _CHECKPOINT_CONVERSATION_ID)
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_SPOOL", str(root / "shadow"))
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_WITNESS_SPOOL", str(root / "witness"))
    capture = ShadowCapture.from_environment(
        _CHECKPOINT_CONVERSATION_ID, str(persistent)
    )
    assert capture is not None
    return capture


@pytest.mark.parametrize("detached", [False, True])
def test_capture_replays_only_committed_immutable_records(
    tmp_path, monkeypatch, detached
):
    journal = Journal(tmp_path / "shadow", "conversation")
    witness = Journal(tmp_path / "witness", "conversation")
    capture = ShadowCapture(journal, witness)
    writing = threading.Event()
    release = threading.Event()
    original = journal._insert_batch

    def pause_shadow(db, entries):
        assert db.execute("PRAGMA synchronous").fetchone()[0] == 2
        result = original(db, entries)
        if any(entry.kind == "stream_fragment" for entry in entries):
            writing.set()
            assert release.wait(5)
        return result

    monkeypatch.setattr(journal, "_insert_batch", pause_shadow)
    if detached:
        scope = capture_operation("test", "detached stream", capture=capture)
        start, end = "operation_start", "operation_end"
    else:
        scope = capture_run(capture, lambda: None, lambda: "finished")
        start, end = "run_start", "run_end"
    try:
        with scope:
            chunk = {"delta": ["first"]}
            capture.append(
                "stream_fragment", {"attempt_id": "id", "index": 0}, payloads=(chunk,)
            )
            chunk["delta"].append("mutated")
            try:
                assert writing.wait(5)
                with journal.read() as (head, rows):
                    assert head == 1
                    assert [record.kind for record, _ in rows] == [start]
                with witness.read() as (head, rows):
                    assert head == 3
                    assert list(rows)[-1][0].data["key"] == "stream_fragment:id:0"
            finally:
                release.set()
        with journal.read() as (head, rows):
            records = list(rows)
            assert head == 3
            assert [record.kind for record, _ in records] == [
                start,
                "stream_fragment",
                end,
            ]
            assert list(records[1][1].values()) == [{"delta": ["first"]}]
    finally:
        capture.close()


def test_writer_rejects_replaced_spool_with_connection_open(tmp_path):
    journal = Journal(tmp_path / "spool", "conversation")
    replacement = Journal(tmp_path / "replacement", "conversation")
    replacement.append("replacement", {})
    with journal.batch_writer() as write:
        assert write([JournalEntry.prepare("original", {})]) == [1]
        with pytest.raises(Timeout), Journal.writer_lock(journal.path):
            pytest.fail("A replacement acquired the active writer's lock")
        replacement.path.replace(journal.path)
        with pytest.raises(ValueError, match="file was replaced"):
            write([JournalEntry.prepare("unexpected", {})])
        with pytest.raises(ValueError, match="file was replaced"), journal.read():
            pytest.fail("A reader opened a replacement under the old identity")


def test_checkpoint_flushes_queued_capture_records(tmp_path, monkeypatch):
    directory = tmp_path / "persistence"
    directory.mkdir()
    capture = _checkpoint_capture(tmp_path / "capture", directory, monkeypatch)
    try:
        with capture_run(capture, lambda: None, lambda: "finished"):
            capture.append("capture_gap", {"gap_id": "pending"})
            capture.checkpoint(None, require_durable=True)
            with ZipFile(directory / _CHECKPOINT_FILE) as archive:
                manifest = json.loads(archive.read("watermarks.json"))
            assert manifest["shadow"] == 2
            assert manifest["witness"] == 3
            assert not manifest["final"]
    finally:
        capture.close()


def test_failed_batch_never_advances_checkpoint(tmp_path, monkeypatch):
    directory = tmp_path / "persistence"
    directory.mkdir()
    capture = _checkpoint_capture(tmp_path / "capture", directory, monkeypatch)
    journal, witness = capture.journal, capture.witness
    assert journal is not None and witness is not None
    insert = journal._insert_batch

    def fail_before_commit(db, entries):
        sequences = insert(db, entries)
        if any(entry.kind == "stream_fragment" for entry in entries):
            raise OSError("synthetic commit failure")
        return sequences

    monkeypatch.setattr(journal, "_insert_batch", fail_before_commit)
    try:
        with capture_run(capture, lambda: None, lambda: "finished"):
            capture.append(
                "stream_fragment", {"attempt_id": "id", "index": 0}, payloads=("token",)
            )
            with pytest.raises(ShadowCheckpointError, match="failed stream"):
                capture.checkpoint(None, require_durable=True)
            assert not (directory / _CHECKPOINT_FILE).exists()
            with journal.read() as (head, rows):
                assert head == 1
                assert [record.kind for record, _ in rows] == ["run_start"]
            with witness.read() as (head, _):
                assert head == 3
    finally:
        capture.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("blocked", ["batch", "checkpoint"])
async def test_stalled_writer_defers_sender_lease_release(
    tmp_path, monkeypatch, blocked
):
    conversation_id = uuid4()
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_IDS", str(conversation_id))
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_SPOOL", str(tmp_path / "shadow"))
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_WITNESS_SPOOL", str(tmp_path / "witness"))
    service = ConversationService(conversations_dir=tmp_path / "conversations")
    publish_started, publish_stopped = asyncio.Event(), asyncio.Event()

    async def publish(*args):
        publish_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            publish_stopped.set()

    monkeypatch.setattr(trajectory_webhook, "publish", publish)
    async with service:
        await service.start_conversation(
            StartConversationRequest(
                conversation_id=conversation_id,
                agent=Agent(llm=LLM(model="gpt-4o")),
                workspace=LocalWorkspace(working_dir=str(tmp_path)),
                autotitle=False,
            )
        )
        owner = await service.get_event_service(conversation_id)
        assert owner is not None
        capture = owner.get_conversation()._trajectory
        assert capture is not None
        journal, witness = capture.journal, capture.witness
        assert journal is not None and witness is not None
        checkpoint = owner.conversation_dir / f".trajectory-{conversation_id}.zip"
        await asyncio.to_thread(
            capture.checkpoint, owner._write_guard, require_durable=True
        )
        baseline = checkpoint.read_bytes()
        contender = ConversationLease(
            conversation_dir=owner.conversation_dir,
            owner_instance_id="replacement",
        )
        same_instance = ConversationLease(
            conversation_dir=owner.conversation_dir,
            owner_instance_id=owner.owner_instance_id,
        )
        with pytest.raises(ConversationLeaseHeldError):
            await asyncio.to_thread(contender.claim)

        writing, release = threading.Event(), threading.Event()
        deadlines = []
        save_checkpoint = capture.checkpoint

        def checkpoint_with_deadline(*args, **kwargs):
            if owner._closing:
                deadlines.append(capture._writer.shutdown_deadline)
            save_checkpoint(*args, **kwargs)

        monkeypatch.setattr(trajectory_writer, "_CLOSE_WAIT_SECONDS", 0.15)
        monkeypatch.setattr(capture, "checkpoint", checkpoint_with_deadline)
        owner.trajectory_webhook = ("http://unused", {})
        owner._start_trajectory_upload(capture)
        await asyncio.wait_for(publish_started.wait(), 2)
        if blocked == "batch":
            insert = journal._insert_batch

            def stall_before_commit(db, entries):
                result = insert(db, entries)
                writing.set()
                assert release.wait(5)
                return result

            monkeypatch.setattr(journal, "_insert_batch", stall_before_commit)
            write = asyncio.to_thread(capture.append, "fork", {"marker": "stalled"})
        else:
            backup = journal.backup

            def stall_before_backup(destination, *, deadline):
                writing.set()
                assert release.wait(5)
                return backup(destination, deadline=deadline)

            monkeypatch.setattr(journal, "backup", stall_before_backup)
            write = asyncio.to_thread(capture.checkpoint, owner._write_guard)
        pending_write = asyncio.create_task(write)
        closing = None
        try:
            assert await asyncio.to_thread(writing.wait, 2)
            closing = asyncio.create_task(owner.close())
            await asyncio.wait_for(asyncio.shield(closing), 2)
            assert len(deadlines) == 2
            assert deadlines[0] == deadlines[1] < float("inf")
            assert publish_stopped.is_set()
            assert checkpoint.read_bytes() == baseline
            assert not capture.checkpoint_available
            for candidate in (same_instance, contender):
                with pytest.raises(ConversationLeaseHeldError):
                    await asyncio.to_thread(candidate.claim)
            for spool in (journal, witness):
                with pytest.raises(Timeout), Journal.writer_lock(spool.path):
                    pytest.fail("A replacement acquired an active spool")
        finally:
            release.set()
            await pending_write
            if closing is not None:
                await closing

        async with asyncio.timeout(2):
            while True:
                try:
                    claim = await asyncio.to_thread(contender.claim)
                    break
                except ConversationLeaseHeldError:
                    await asyncio.sleep(0.01)
        try:
            for spool in (journal, witness):
                with Journal.writer_lock(spool.path):
                    pass
            assert checkpoint.read_bytes() == baseline
            with journal.read() as (_, rows):
                (gap,) = (record for record, _ in rows if record.kind == "capture_gap")
            assert gap.data["kind"] == "checkpoint"
            assert gap.data["error_type"] == "TimeoutError"
            evidence = boundary_evidence(gap.kind, gap.run_id, gap.data, ())
            assert evidence is not None
            key, checksum = evidence
            receipt = witness.get_record(key)
            assert receipt is not None
            assert receipt.data == {"key": key, "sha256": checksum}
        finally:
            await asyncio.to_thread(contender.release, claim.generation)


def test_checkpoint_advances_stale_spools_and_fences_overlapping_writers(
    tmp_path, monkeypatch
):
    persistent = tmp_path / "persistent"
    persistent.mkdir()
    active = _checkpoint_capture(tmp_path / "active", persistent, monkeypatch)
    assert active.journal is not None
    active.append("capture_gap", {"gap_id": "first"})
    active.checkpoint(None, require_durable=True)
    standby = _checkpoint_capture(tmp_path / "standby", persistent, monkeypatch)
    standby.close()
    active.append("capture_gap", {"gap_id": "second"})
    active.checkpoint(None, fence=True, require_durable=True)

    overlapping = _checkpoint_capture(tmp_path / "active", persistent, monkeypatch)
    assert not overlapping.enabled
    overlapping.append("capture_gap", {"gap_id": "overlap"})
    competing_journal = Journal(
        tmp_path / "active" / "shadow", _CHECKPOINT_CONVERSATION_ID
    )
    with pytest.raises(Timeout):
        competing_journal.append("capture_gap", {"gap_id": "raw overlap"})
    with pytest.raises(RuntimeError, match="fenced"):
        active.journal.append("capture_gap", {"gap_id": "late"})

    with ZipFile(persistent / _CHECKPOINT_FILE) as archive:
        manifest = json.loads(archive.read("watermarks.json"))
    assert manifest["final"]
    assert (manifest["shadow"], manifest["witness"]) == (2, 3)
    for location in ("standby", "fresh"):
        replacement = _checkpoint_capture(tmp_path / location, persistent, monkeypatch)
        assert replacement.capture_id == active.capture_id
        assert replacement.journal is not None and replacement.witness is not None
        with replacement.journal.read() as (head, rows):
            assert head == 2
            assert [record.data["gap_id"] for record, _ in rows] == ["first", "second"]
        with replacement.witness.read() as (head, rows):
            assert head == 3
            assert [record.kind for record, _ in rows] == [
                "capture_contract",
                "receipt",
                "receipt",
            ]
        replacement.close()

    active.close()
    with pytest.raises(RuntimeError, match="fenced"):
        competing_journal.append("capture_gap", {"gap_id": "after close"})
    resumed = _checkpoint_capture(tmp_path / "active", persistent, monkeypatch)
    resumed.append("capture_gap", {"gap_id": "resumed"})
    resumed.checkpoint(None, fence=True, require_durable=True)
    resumed.close()
    with ZipFile(persistent / _CHECKPOINT_FILE) as archive:
        manifest = json.loads(archive.read("watermarks.json"))
    assert manifest["capture_id"] == active.capture_id
    assert (manifest["shadow"], manifest["witness"]) == (3, 4)


@pytest.mark.parametrize("conflict", ["identity", "shadow", "witness", None])
def test_checkpoint_rejects_spool_divergence_and_keeps_compatible_tail(
    tmp_path, monkeypatch, conflict
):
    persistent = tmp_path / "persistent"
    persistent.mkdir()
    active = _checkpoint_capture(tmp_path / "active", persistent, monkeypatch)
    active.append("capture_gap", {"gap_id": "first"})
    active.checkpoint(None, require_durable=True)
    other_persistent = tmp_path / "unused" if conflict == "identity" else persistent
    standby = _checkpoint_capture(tmp_path / "standby", other_persistent, monkeypatch)
    assert standby.journal is not None and standby.witness is not None
    if conflict == "witness":
        standby.witness.append("receipt", {"key": "different"})
    else:
        standby.append("capture_gap", {"gap_id": "local"})
    standby.close()
    if conflict in {"shadow", "witness"}:
        active.append("capture_gap", {"gap_id": "remote"})
    active.checkpoint(None, fence=True, require_durable=True)
    active.close()

    restored = _checkpoint_capture(tmp_path / "standby", persistent, monkeypatch)
    if conflict is not None:
        assert not restored.enabled
        with pytest.raises(ShadowCheckpointError):
            restored.checkpoint(None, require_durable=True)
        with standby.journal.read() as (head, _):
            assert head == (2 if conflict == "shadow" else 1)
    else:
        assert restored.journal is not None and restored.witness is not None
        with restored.journal.read() as (head, _):
            assert head == 2
        with restored.witness.read() as (head, _):
            assert head == 3
    restored.close()


def test_durable_checkpoint_propagates_backup_failure_and_refuses_stale_replacement(
    tmp_path, monkeypatch
):
    persistent = tmp_path / "persistent"
    persistent.mkdir()
    active = _checkpoint_capture(tmp_path / "active", persistent, monkeypatch)
    active.append("capture_gap", {"gap_id": "first"})

    def fail_backup(self, path, *, deadline):
        raise OSError("synthetic backup failure")

    with monkeypatch.context() as patch:
        patch.setattr(Journal, "backup", fail_backup)
        with pytest.raises(ShadowCheckpointError) as error:
            active.checkpoint(None, require_durable=True)
        assert isinstance(error.value.__cause__, OSError)
        active.checkpoint(None)
    assert not (persistent / _CHECKPOINT_FILE).exists()

    active.checkpoint(None, require_durable=True)
    standby = _checkpoint_capture(tmp_path / "standby", persistent, monkeypatch)
    active.append("capture_gap", {"gap_id": "second"})
    active.checkpoint(None, fence=True, require_durable=True)
    with pytest.raises(ShadowCheckpointError, match="ownership changed"):
        standby.checkpoint(None, fence=True, require_durable=True)
    with ZipFile(persistent / _CHECKPOINT_FILE) as archive:
        manifest = json.loads(archive.read("watermarks.json"))
    assert manifest["final"]
    assert (manifest["shadow"], manifest["witness"]) == (2, 3)
    standby.close()
    active.close()


def test_backup_checks_deadline_while_sqlite_destination_is_busy(tmp_path):
    source = Journal(tmp_path / "source", "conversation")
    source.append("fork", {"example": "kept"})
    target = tmp_path / "checkpoint.sqlite3"
    locked, release = threading.Event(), threading.Event()

    def hold_destination():
        with closing(sqlite3.connect(target)) as db:
            db.execute("BEGIN EXCLUSIVE")
            locked.set()
            release.wait(3)

    holder = threading.Thread(target=hold_destination)
    holder.start()
    try:
        assert locked.wait(2)
        deadline = monotonic() + 0.15
        with pytest.raises(TimeoutError, match="backup deadline expired"):
            source.backup(target, deadline=lambda: deadline)
    finally:
        release.set()
        holder.join()

    assert source.backup(target) == 1


@pytest.mark.parametrize("options", [{}, {"unexpected_provider_option": True}])
def test_retry_preserves_attempts_and_repeated_input(tmp_path, monkeypatch, options):
    journal = Journal(tmp_path / "spool", "conversation")
    attempts = []

    def provider(**kwargs):
        attempts.append(kwargs)
        if len(attempts) == 1:
            raise RateLimitError(
                message="try again", llm_provider="openai", model="gpt-4o"
            )
        return ModelResponse(
            id="model-id",
            choices=[
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "done",
                        "reasoning_content": "why",
                    },
                }
            ],
        )

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", provider)
    monkeypatch.setattr(
        "openhands.sdk.llm.utils.model_info.httpx.get",
        lambda *_args, **_kwargs: httpx.Response(200, json={"data": []}),
    )
    question = Message(role="user", content=[TextContent(text="repeated")])
    metadata = {"trace_user_id": "private-tracing-id", "tags": ["app:openhands"]}
    llm = LLM(
        model="openhands/gpt-4o",
        api_key=SecretStr("private-key"),
        litellm_extra_body={
            "metadata": metadata,
            "thinking": {"type": "enabled"},
            **options,
        },
        num_retries=2,
        retry_min_wait=0,
        retry_max_wait=0,
    )
    with capture_run(ShadowCapture(journal), lambda: None, lambda: "finished"):
        llm.completion(
            [question, question], extra_headers={"Authorization": "private-header"}
        )

    records = _records(journal, tmp_path / "archive")
    starts = [item for item in records if item.record.kind == "attempt_start"]
    assert len(starts) == 2
    first, second = starts
    assert first.record.data["request_id"] == second.record.data["request_id"]
    assert first.record.data["attempt_id"] != second.record.data["attempt_id"]
    assert second.model_input()["messages"] == attempts[1]["messages"]
    assert len(second.model_input()["messages"]) == 3
    assert second.model_input()["messages"][-2] == second.model_input()["messages"][-1]
    assert first.record.data["payload_refs"] == second.record.data["payload_refs"]
    assert (
        first.record.data["payload_refs"][-2] == first.record.data["payload_refs"][-1]
    )
    assert attempts[1]["extra_body"]["metadata"] == metadata
    assert second.model_input()["extra_body"] == {"thinking": {"type": "enabled"}}
    assert second.record.data["unsupported_options"] == [
        f"extra_body.{key}" for key in options
    ]
    assert "private-tracing-id" not in str(records)
    assert "private-header" not in str(records)
    assert "private-key" not in str(records)
    report = coverage(iter(records))
    assert list(report.attempts.values()) == ["failed", "completed"]
    assert list(report.model_responses.values()) == ["available"]
    assert report.observed_gaps == (
        [f"unsupported_options:{item.record.data['attempt_id']}" for item in starts]
        if options
        else []
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("adapter", ["completion", "responses"])
async def test_async_interruption_persists_stream_prefix(
    tmp_path, monkeypatch, adapter
):
    from litellm.types.llms.openai import (
        FunctionCallArgumentsDoneEvent,
        ResponsesAPIStreamEvents,
    )

    journal = Journal(tmp_path / "spool", "conversation")
    arrived = asyncio.Event()
    arguments = '{"command":"pwd"}'

    async def stream():
        if adapter == "completion":
            yield ModelResponseStream(
                id="stream",
                choices=[StreamingChoices(delta=Delta(content="prefix"), index=0)],
            )
        else:
            yield FunctionCallArgumentsDoneEvent(
                type=ResponsesAPIStreamEvents.FUNCTION_CALL_ARGUMENTS_DONE,
                item_id="item",
                output_index=0,
                arguments=arguments,
            )
        arrived.set()
        await asyncio.Future()

    async def provider(**_kwargs):
        return stream()

    monkeypatch.setattr(f"openhands.sdk.llm.llm.litellm_a{adapter}", provider)
    llm = LLM(model="gpt-4o", api_key=SecretStr("test"))
    request = llm.acompletion if adapter == "completion" else llm.aresponses
    question = Message(role="user", content=[TextContent(text="stream")])

    with capture_run(ShadowCapture(journal), lambda: None, lambda: "paused"):
        task = asyncio.create_task(
            request([question], on_token=lambda _chunk: None, stream=True)
        )
        await asyncio.wait_for(arrived.wait(), 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    records = _records(journal, tmp_path / "archive")
    (fragment,) = (item for item in records if item.record.kind == "stream_fragment")
    if adapter == "completion":
        assert fragment.payloads[0]["choices"][0]["delta"]["content"] == "prefix"
    else:
        assert fragment.payloads[0]["arguments"] == arguments
    assert coverage(iter(records)).attempts == {
        fragment.record.data["attempt_id"]: "aborted"
    }


def test_unenrolled_run_does_not_inherit_active_attempt(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENHANDS_TRAJECTORY_SHADOW_IDS", raising=False)
    journal = Journal(tmp_path / "shadow", "parent")
    witness = Journal(tmp_path / "witness", "parent")
    capture = ShadowCapture(journal, witness)

    def provider(**kwargs):
        if not kwargs.get("stream"):
            return ModelResponse(
                id="child",
                model="gpt-4o",
                choices=[
                    {"index": 0, "message": {"role": "assistant", "content": "child"}}
                ],
            )
        return iter(
            ModelResponseStream(
                id="parent",
                model="gpt-4o",
                choices=[choice],
            )
            for choice in [
                StreamingChoices(
                    index=0, delta=Delta(content="parent", role="assistant")
                ),
                StreamingChoices(index=0, delta=Delta(), finish_reason="stop"),
            ]
        )

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", provider)
    llm = LLM(model="gpt-4o", api_key=SecretStr("local-test"))
    child = LocalConversation(Agent(llm=llm), workspace=str(tmp_path), visualizer=None)
    child.send_message("Ask the child")
    invoked = False

    def on_token(_chunk):
        nonlocal invoked
        if not invoked:
            invoked = True
            child.run()

    ticket = capture.admit()
    assert ticket is not None
    try:
        with (
            use_admission(ticket),
            capture_run(capture, lambda: None, lambda: "finished"),
        ):
            llm.completion(
                [Message(role="user", content=[TextContent(text="Ask the parent")])],
                stream=True,
                on_token=on_token,
            )
        assert any(
            isinstance(event, MessageEvent) and event.source == "agent"
            for event in child.state.events
        )
    finally:
        child.close()

    records = _records(journal, tmp_path / "archive")
    response_ids = [
        item.payloads[0]["id"]
        for item in records
        if item.record.kind == "attempt_response"
    ]
    assert response_ids == ["parent"]
    assert (
        read_witness(witness, "unknown", None).evidence
        == coverage(iter(records)).evidence
    )


def test_parallel_tool_results_match_native_ids_and_keep_recorded_order(
    tmp_path, monkeypatch
):
    journal = Journal(tmp_path / "spool", "conversation")
    capture = ShadowCapture(journal)
    provider_call_id = "reused-id"
    actions = [
        ActionEvent(
            id=f"custom-{index}",
            thought=[],
            tool_name="example",
            tool_call_id=provider_call_id,
            tool_call=MessageToolCall(
                id=provider_call_id, name="example", arguments="{}", origin="completion"
            ),
            llm_response_id="response",
            action=None,
            timestamp=f"2026-11-22T23:00:0{3 - index}",
        )
        for index in range(3)
    ]
    release = threading.Event()

    def run(action: ActionEvent) -> list[Event]:
        if action.id == "custom-0":
            assert release.wait(5)
        return [
            ObservationEvent(
                action_id=action.id,
                observation=ThinkObservation.from_text(action.id),
                tool_call_id=provider_call_id,
                tool_name="example",
            )
        ]

    with capture_run(capture, lambda: None, lambda: "finished"):
        for action in actions:
            capture.append_event(action)

        def release_first_when_second_is_stored(action_id, status, result, **kwargs):
            append_result(action_id, status, result, **kwargs)
            if action_id == "custom-1":
                release.set()

        append_result = capture.append_tool_result
        monkeypatch.setattr(
            capture, "append_tool_result", release_first_when_second_is_stored
        )
        execution_ids = {}
        results = ParallelToolExecutor(max_workers=2).execute_batch(
            actions[:2], run, on_execution=execution_ids.__setitem__
        )
        for action, (event,) in zip(actions[:2], results, strict=True):
            with bind_tool_result_execution(event.id, execution_ids[action.id]):
                capture.append_event(event, tool_outcome=committed_tool_outcome(event))
        rejection = UserRejectObservation(
            tool_name="example",
            tool_call_id=provider_call_id,
            action_id=actions[2].id,
        )
        capture.append_event(rejection, tool_outcome=committed_tool_outcome(rejection))

    records = _records(journal, tmp_path / "archive")
    assert [
        item.record.data["action_id"]
        for item in records
        if item.record.kind == "tool_result"
    ] == ["custom-1", "custom-0"]
    assert [
        item.record.data["event_id"]
        for item in records
        if item.record.data.get("event_kind") == "ActionEvent"
    ] == ["custom-0", "custom-1", "custom-2"]
    report = coverage(iter(records))
    assert not report.observed_gaps
    assert report.actions == {
        "custom-0": ["success"],
        "custom-1": ["success"],
        "custom-2": ["rejected"],
    }


@pytest.mark.asyncio
async def test_tool_lock_timeout_records_error_without_execution(tmp_path):
    journal = Journal(tmp_path / "spool", "conversation")
    capture = ShadowCapture(journal)
    (tool,) = ThinkTool.create()
    tool_call = MessageToolCall(
        id="tool-call", name=tool.name, arguments="{}", origin="completion"
    )
    action = ActionEvent(
        thought=[],
        tool_name=tool.name,
        tool_call_id=tool_call.id,
        tool_call=tool_call,
        llm_response_id="response",
        action=None,
    )
    locks = ResourceLockManager(timeouts={"tool": 0.0})
    executor = ParallelToolExecutor(lock_manager=locks)

    def run(_action: ActionEvent) -> list[Event]:
        pytest.fail("Tool executed without its lock")

    with capture_run(capture, lambda: None, lambda: "finished"):
        capture.append_event(action)
        with locks.lock(f"tool:{tool.name}"):
            await executor.aexecute_batch([action], run, {tool.name: tool})

    records = _records(journal, tmp_path / "archive")
    report = coverage(iter(records))
    assert report.actions == {action.id: ["error"]}
    assert report.executions == {}


def test_sigkill_recovers_acknowledged_prefix(tmp_path):
    spool = tmp_path / "spool"
    child = subprocess.Popen(
        [
            sys.executable,
            "-c",
            """
import sys
from pathlib import Path
from threading import Event

from openhands.sdk.agent.parallel_executor import ParallelToolExecutor
from openhands.sdk.event import ActionEvent, ObservationEvent
from openhands.sdk.llm import MessageToolCall
from openhands.sdk.observability.trajectory_capture import ShadowCapture, capture_run
from openhands.sdk.observability.trajectory_journal import Journal
from openhands.sdk.tool.builtins.think import ThinkObservation

class SignalCapture(ShadowCapture):
    def append_tool_result(self, action_id, status, result, **kwargs):
        super().append_tool_result(action_id, status, result, **kwargs)
        assert not self.shadow_failed
        print("durable tool result", flush=True)

journal = Journal(Path(sys.argv[1]), "conversation")
capture = SignalCapture(journal)
blocked = Event()
never = Event()
tool_call = MessageToolCall(
    id="same-provider-id", name="example", arguments="{}", origin="completion"
)

def execute(action):
    if action.id == "pending-action":
        blocked.set()
        never.wait()
    else:
        assert blocked.wait(timeout=5)
    return [ObservationEvent(
        action_id=action.id, tool_call_id=tool_call.id, tool_name="example",
        observation=ThinkObservation.from_text(action.id)
    )]

with capture_run(capture, lambda: None, lambda: "finished"):
    actions = [
        ActionEvent(
            id=action_id, thought=[], action=None, tool_call=tool_call,
            tool_call_id=tool_call.id, llm_response_id="response", tool_name="example"
        ) for action_id in ("pending-action", "completed-action")
    ]
    for action in actions:
        capture.append_event(action)
    capture.append("attempt_start", {
        "adapter": "chat", "input_key": "messages", "input_count": 0,
        "parameters": {}, "attempt_id": "attempt", "request_id": "request"
    }, payloads=(None,))
    ParallelToolExecutor(max_workers=2).execute_batch(actions, execute)

""",
            str(spool),
        ],
        env={**os.environ, "OPENHANDS_SUPPRESS_BANNER": "1"},
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert child.stdout is not None
        assert wait_for_readable([child.stdout], [], [], 90)[0]
        assert child.stdout.readline().strip() == "durable tool result"
    finally:
        child.kill()
        assert child.wait(timeout=5) == -signal.SIGKILL
    output = _records(Journal(spool, "conversation"), tmp_path / "archive")
    report = coverage(iter(output))
    assert list(report.runs.values()) == ["unfinished"]
    assert report.attempts == {"attempt": "unfinished"}
    assert report.actions == {"pending-action": [], "completed-action": ["success"]}
    assert sorted(report.executions.values()) == ["success", "unfinished"]


def test_archive_retries_and_missing_objects(tmp_path):
    journal = Journal(tmp_path / "spool", "conversation")
    journal.append("run_start", {}, run_id="run")
    root = tmp_path / "archive"
    store = DirectoryStore(root)

    class LostAcknowledgment(DirectoryStore):
        def put(self, key, data):
            ref = super().put(key, data)
            raise OSError(f"Lost acknowledgment for {ref.key}")

    with pytest.raises(OSError, match="Lost acknowledgment"):
        seal_journal(journal, LostAcknowledgment(root))
    assert not list(root.rglob("*.json"))
    ref = seal_journal(journal, store)
    assert seal_journal(journal, store) == ref
    snapshot = read_seal(store, ref)
    segment = snapshot.segments[0]
    (root / segment.object.key).unlink()
    with pytest.raises(ArchiveGap, match="Unavailable object"):
        list(read_segments(store, snapshot))


def test_gcs_reuses_identical_object_after_lost_ack(tmp_path, monkeypatch):
    writes = {}
    generation = 0
    missing = False

    def gcloud(command, *args, data=None):
        nonlocal generation
        if command == "cp":
            name = args[-1]
            match = int(args[0].removeprefix("--if-generation-match="))
            assert match == writes.get(name, (0, b""))[0]
            generation += 1
            writes[name] = (generation, data)
            raise OSError("lost acknowledgement")
        if command == "objects":
            if args[1] not in writes:
                raise _MissingObject("404")
            return str(writes[args[1]][0]).encode()
        assert command == "cat"
        url, _, pinned = args[0].rpartition("#")
        assert int(pinned) == writes[url][0]
        if missing:
            raise OSError("404")
        return writes[url][1]

    monkeypatch.setattr(GCSStore, "_gcloud", staticmethod(gcloud))
    store = GCSStore("gs://private/test")
    journal = Journal(tmp_path, "conversation")
    journal.append("run_start", {}, run_id="one")
    ref = seal_journal(journal, store)
    snapshot = read_seal(store, ref)
    assert snapshot.segments[0].object.generation == "1"
    journal.append("run_end", {"status": "finished"}, run_id="one")
    current = read_seal(store, seal_journal(journal, store))
    assert current.segments[0] == snapshot.segments[0]
    assert current.runs == {"one": "finished"}
    missing = True
    with pytest.raises(ArchiveGap, match="generation 1"):
        list(read_segments(store, snapshot))


def test_selection_keeps_verified_superset_and_exposes_conflicts(tmp_path):
    journal = Journal(tmp_path / "spool", "conversation")
    journal.append("run_start", {}, run_id="one")
    journal.append("run_end", {"status": "finished"}, run_id="one")
    records = _records(journal, tmp_path / "archive")
    shadow = coverage(iter(records))
    admission = Admission(
        conversation_id="conversation",
        origin="interactive",
        run_ids={"one", "lost"},
        evidence=shadow.evidence,
    )
    legacy = Candidate(
        conversation_id="conversation",
        source="legacy",
        archive=ObjectRef(key="legacy", generation="2", sha256="c" * 64, size=7),
        evidence={**shadow.evidence, "event:legacy": "a" * 64},
        runs={"one": "finished"},
    )
    current = legacy.model_copy(
        update={"source": "shadow", "evidence": shadow.evidence}
    )
    assert compare(admission, shadow, legacy)["missing_runs"] == ["lost"]
    assert select(admission, [current, legacy]) == (None, "missing_admitted_runs")
    admission = admission.model_copy(update={"run_ids": {"one"}})
    assert select(admission, [current, legacy]) == (legacy, "recoverable_prefix")
    conflict = current.model_copy(
        update={"evidence": {**shadow.evidence, "event:legacy": "b" * 64}}
    )
    assert select(admission, [legacy, conflict]) == (
        None,
        "conflicting_or_incomparable_evidence",
    )


def test_witness_reports_admission_and_survives_shadow_failure(tmp_path, monkeypatch):
    journal = Journal(tmp_path / "shadow", "conversation")
    witness = Journal(tmp_path / "witness", "conversation")
    capture = ShadowCapture(journal, witness, origin="interactive")

    abandoned = capture.admit()
    ticket = capture.admit()
    assert abandoned is not None and ticket is not None

    def failed_write(db, entries):
        raise OSError("shadow disk unavailable")

    monkeypatch.setattr(journal, "_insert_batch", failed_write)
    with use_admission(ticket), capture_run(capture, lambda: None, lambda: "finished"):
        pass

    expected = read_witness(witness, "interactive", None)
    records = _records(journal, tmp_path / "archive")
    result = compare(expected, coverage(iter(records)), None)
    assert result["missing_runs"] == sorted([abandoned.run_id, ticket.run_id])
    assert f"run_start:{ticket.run_id}" in result["stores"]["shadow"]["missing"]
    assert f"run_end:{ticket.run_id}" in result["stores"]["shadow"]["missing"]
    assert f"run_start:{abandoned.run_id}" not in expected.evidence


def test_failed_witness_batch_records_gap_and_keeps_captured_payload(
    tmp_path, monkeypatch
):
    journal = Journal(tmp_path / "shadow", "conversation")
    witness = Journal(tmp_path / "witness", "conversation")

    def failed_write(db, entries):
        raise OSError("witness disk unavailable")

    with (
        closing(ShadowCapture(journal, witness)) as capture,
        capture_run(capture, lambda: None, lambda: "finished"),
    ):
        monkeypatch.setattr(witness, "_insert_batch", failed_write)
        payload = {"delta": ["original"]}
        capture.append(
            "stream_fragment", {"attempt_id": "id", "index": 0}, payloads=(payload,)
        )
        payload["delta"].append("mutated")
        capture.flush()
        assert capture.witness is None

    with journal.read() as (_, rows):
        records = list(rows)
    assert [record.kind for record, _ in records] == [
        "run_start",
        "stream_fragment",
        "capture_gap",
        "run_end",
    ]
    assert list(records[1][1].values()) == [{"delta": ["original"]}]
    assert records[2][0].data["kind"] == "witness"
    assert records[2][0].data["error_type"] == "OSError"


def test_stalled_writer_checkpoints_committed_prefix(tmp_path, monkeypatch):
    monkeypatch.setattr(trajectory_writer, "_STALL_SECONDS", 0.1)
    journal = Journal(tmp_path / "shadow", "conversation")
    witness = Journal(tmp_path / "witness", "conversation")
    writing = threading.Event()
    release = threading.Event()
    insert = journal._insert_batch

    def stall(db, entries):
        sequences = insert(db, entries)
        if entries[0].record_id == "in-flight":
            writing.set()
            assert release.wait(5)
        return sequences

    with closing(ShadowCapture(journal, witness, origin="evaluation")) as capture:
        ticket = capture.admit()
        assert ticket is not None
        try:
            with (
                use_admission(ticket),
                capture_run(capture, lambda: None, lambda: "finished"),
            ):
                monkeypatch.setattr(journal, "_insert_batch", stall)
                capture.append("fork", {"marker": "in-flight"}, record_id="in-flight")
                assert writing.wait(2)
                capture.append("fork", {"marker": "queued"})
                capture.flush()
                assert not capture.enabled
                with journal.read() as (head, _):
                    assert head == 1
        finally:
            release.set()
            if (writer := capture._writer._thread) is not None:
                writer.join(timeout=2)
                assert not writer.is_alive()

    records = _records(journal, tmp_path / "archive")
    assert [item.record.kind for item in records] == [
        "run_start",
        "fork",
        "capture_gap",
    ]
    assert records[1].record.data == {"marker": "in-flight"}
    checkpoint = records[2].record.data
    admission = read_witness(witness, "evaluation", {ticket.run_id})
    report = compare(admission, coverage(iter(records)), None)
    assert f"capture_gap:{checkpoint['gap_id']}" in admission.evidence
    assert "checkpoint:TimeoutError" in report["shadow_gaps"]
    assert not report["shadow_eligible"]


def test_seal_rejects_divergent_prefix_and_appends_only_tail(tmp_path):
    first = Journal(tmp_path / "first", "conversation")
    first.append("run_start", {}, run_id="run")
    store = DirectoryStore(tmp_path / "archive")
    old_ref = seal_journal(first, store)
    old = read_seal(store, old_ref)
    divergent = Journal(tmp_path / "other", "conversation")
    divergent.append("run_start", {}, run_id="different")
    divergent.append("run_end", {"status": "finished"}, run_id="different")
    with pytest.raises(ArchiveGap, match="disagrees with acknowledged"):
        seal_journal(divergent, store)
    first.append("run_end", {"status": "finished"}, run_id="run")
    current = read_seal(store, seal_journal(first, store))
    assert current.segments[0] == old.segments[0]
    assert current.segments[1].first == current.segments[1].last == 2
    assert read_seal(store, old_ref) == old


def test_candidate_requires_verified_native_bytes(tmp_path):
    store = DirectoryStore(tmp_path)
    location = str(tmp_path)
    body = {"id": "custom-id", "kind": "SystemPromptEvent", "system_prompt": "example"}
    wrapper = {
        "id": "custom-id",
        "kind": "UnparsedEvent",
        "original_kind": "SystemPromptEvent",
        "raw_payload": body,
    }
    event = store.put(
        "users/person/conversations/conversation/customid.json", encode(wrapper)
    )
    inventory = LegacyInventory(conversation_id="conversation", events=[event])
    ref = store.put("inventory.json", encode(inventory.model_dump()))
    source = CandidateSource(source="legacy", store=location, archive=ref)
    candidate = verify_candidate(store, source, "conversation")
    assert set(candidate.evidence) == {"event:custom-id"}
    assert not candidate.gaps
    admission = Admission(
        conversation_id="conversation",
        origin="unknown",
        run_ids=set(),
        evidence=candidate.evidence,
    )
    assert select(admission, [candidate]) == (candidate, "recoverable_prefix")
    (tmp_path / event.key).unlink()
    missing = verify_candidate(store, source, "conversation")
    assert missing.gaps and not missing.evidence
    assert select(admission, [missing]) == (None, "missing_verified_evidence")


def test_publish_recovers_interrupted_initialization_and_rejects_deleted_head(tmp_path):
    journal = Journal(tmp_path / "spool", "conversation")
    journal.append("run_start", {}, run_id="run")
    root = tmp_path / "archive"

    class InterruptedPublish(DirectoryStore):
        def put(self, key, data):
            if key.endswith("/published.json"):
                raise OSError("publisher stopped before acknowledgment")
            return super().put(key, data)

    with pytest.raises(OSError, match="before acknowledgment"):
        seal_journal(journal, InterruptedPublish(root))
    store = DirectoryStore(root)
    ref = seal_journal(journal, store)
    (root / "shadow/v1/conversation/head.json").unlink()
    with pytest.raises(ArchiveGap, match="acknowledged archive head is missing"):
        seal_journal(journal, store)
    assert read_seal(store, ref).through == 1


def test_recover_deleted_segment_even_when_gzip_output_changes(tmp_path, monkeypatch):
    journal = Journal(tmp_path / "spool", "conversation")
    journal.append("run_start", {}, run_id="run")
    root = tmp_path / "archive"
    store = DirectoryStore(root)
    original = read_seal(store, seal_journal(journal, store))
    (segment,) = original.segments
    expected = list(read_segments(store, original))

    gzip_file = gzip.GzipFile

    def recompress(*args, **kwargs):
        return gzip_file(*args, **kwargs, compresslevel=1)

    monkeypatch.setattr(gzip, "GzipFile", recompress)
    (root / segment.object.key).unlink()
    recovered = read_seal(store, seal_journal(journal, store))
    (replacement,) = recovered.segments
    assert replacement.content_sha256 == segment.content_sha256
    assert replacement.object.sha256 != segment.object.sha256
    assert list(read_segments(store, recovered)) == expected


def test_failed_payload_batch_leaves_no_record_or_partial_payloads(tmp_path):
    journal = Journal(tmp_path / "spool", "conversation")
    with closing(sqlite3.connect(journal.path)) as db:
        db.executescript("""
            CREATE TRIGGER fail_second_payload BEFORE INSERT ON payloads
            WHEN EXISTS (
                SELECT 1 FROM payloads WHERE first_sequence = NEW.first_sequence
            )
            BEGIN
                SELECT RAISE(ABORT, 'test storage failure mid-append');
            END;
        """)
        with pytest.raises(sqlite3.IntegrityError, match="storage failure"):
            journal.append("record", {}, record_id="record", payloads=("one", "two"))
        with journal.read() as (head, records):
            assert head == 0
            assert list(records) == []
        db.execute("DROP TRIGGER fail_second_payload")

    assert (
        journal.append("record", {}, record_id="record", payloads=("one", "two")) == 1
    )
    (item,) = _records(journal, tmp_path / "archive")
    assert item.payloads == ("one", "two")
