import asyncio
import json
from datetime import UTC, datetime
from shutil import rmtree
from uuid import uuid4
from zipfile import ZipFile

import httpx
import pytest

from openhands.agent_server.event_service import EventService, StoredConversation
from openhands.agent_server.persistence import trajectory_batches, trajectory_webhook
from openhands.agent_server.persistence.trajectory_archive import (
    ArchiveGap,
    DirectoryStore,
    ObjectRef,
    coverage,
    read_seal,
    read_segments,
)
from openhands.agent_server.persistence.trajectory_batches import (
    FragmentManifest,
    archive_prefix,
    archive_through,
    batch_after,
    commit_batch,
    commit_fragmented,
    store_fragment,
)
from openhands.agent_server.persistence.trajectory_validation import Admission, compare
from openhands.sdk import LLM, Agent, LocalWorkspace, Message, TextContent
from openhands.sdk.event import HookExecutionEvent
from openhands.sdk.hooks.config import HookConfig
from openhands.sdk.observability.trajectory_capture import (
    Run,
    ShadowCapture,
)
from openhands.sdk.observability.trajectory_journal import Journal, digest
from openhands.sdk.security.confirmation_policy import NeverConfirm


def test_acknowledged_batches_replay_through_the_existing_seal_reader(tmp_path):
    conversation, run = str(uuid4()), uuid4().hex
    journal = Journal(tmp_path / "spool", conversation)
    instance = journal.instance_id
    store = DirectoryStore(tmp_path / "archive")
    journal.append("run_start", {}, run_id=run, payloads=("shared",))
    first, through = batch_after(journal, 0)
    assert through == 1
    missing = json.loads(first)
    missing["payloads"] = {}
    with pytest.raises(ValueError, match="Missing referenced trajectory payload"):
        commit_batch(store, conversation, 1, (json.dumps(missing) + "\n").encode())
    assert archive_through(store, conversation) == 0
    assert commit_batch(store, conversation, 1, first) == 1
    assert commit_batch(store, conversation, 1, first) == 1
    assert archive_through(store, conversation) == 1

    restarted = Journal(tmp_path / "spool", conversation)
    assert restarted.instance_id == instance
    assert Journal(tmp_path / "replacement", conversation).instance_id != instance
    journal.append("run_end", {"status": "finished"}, run_id=run, payloads=("shared",))
    second, through = batch_after(restarted, 1)
    assert through == 2
    with pytest.raises(ArchiveGap, match="sequence gap"):
        commit_batch(store, conversation, 3, second)
    overlapping, through = batch_after(restarted, 0)
    assert through == 2
    assert commit_batch(store, conversation, 1, overlapping) == 2
    assert commit_batch(store, conversation, 2, second) == 2
    with pytest.raises(ArchiveGap, match="conflicts"):
        commit_batch(store, conversation, 1, first.replace(b"shared", b"forged"))

    lost_run = uuid4().hex
    journal.append("run_start", {}, run_id=lost_run)
    rmtree(tmp_path / "spool")
    head = store.head(f"{archive_prefix(conversation)}/head.json")
    assert head is not None
    seal = read_seal(store, ObjectRef.model_validate_json(head.data))
    assert seal.runs == {run: "finished"}
    records = list(read_segments(store, seal))
    assert [record.payloads for record in records] == [("shared",), ("shared",)]
    evidence = coverage(iter(records))
    admission = Admission(
        conversation_id=conversation,
        origin="evaluation",
        run_ids={run, lost_run},
        externally_enumerated=True,
        evidence=evidence.evidence,
    )
    comparison = compare(admission, evidence, None)
    assert comparison["missing_runs"] == [lost_run]
    assert not comparison["shadow_eligible"]


@pytest.mark.parametrize("corrupt", [False, True])
def test_acknowledgment_requires_all_published_segments(tmp_path, corrupt):
    conversation = str(uuid4())
    journal = Journal(tmp_path / "spool", conversation)
    store = DirectoryStore(tmp_path / "archive")
    for sequence in (1, 2):
        journal.append("test_record", {"sequence": sequence})
        data, _ = batch_after(journal, sequence - 1)
        assert commit_batch(store, conversation, sequence, data) == sequence
    head_key = f"{archive_prefix(conversation)}/head.json"
    head = store.head(head_key)
    assert head is not None
    seal = read_seal(store, ObjectRef.model_validate_json(head.data))
    path = store.root / seal.segments[0].object.key
    content = path.read_bytes()
    if corrupt:
        path.write_bytes(bytes(len(content)))
    else:
        path.unlink()
    with pytest.raises(ArchiveGap):
        archive_through(store, conversation)
    duplicate, _ = batch_after(journal, 1)
    with pytest.raises(ArchiveGap):
        commit_batch(store, conversation, 2, duplicate)
    journal.append("test_record", {"sequence": 3})
    data, _ = batch_after(journal, 2)
    with pytest.raises(ArchiveGap):
        commit_batch(store, conversation, 3, data)
    assert store.head(head_key) == head
    path.write_bytes(content)
    assert archive_through(store, conversation) == 2
    assert commit_batch(store, conversation, 3, data) == 3


def test_fragment_checksum_mismatch_is_a_hard_failure(tmp_path, monkeypatch):
    conversation = str(uuid4())
    store = DirectoryStore(tmp_path / "archive")
    monkeypatch.setattr(trajectory_batches, "MAX_BATCH_BYTES", 4)
    first, second = b"abcd", b"e\n"
    refs = [
        store_fragment(store, conversation, digest(data), data)
        for data in (first, second)
    ]
    (store.root / refs[0].key).write_bytes(b"dcba")
    manifest = FragmentManifest(sha256=digest(first + second), fragments=refs)

    with pytest.raises(ArchiveGap, match="Checksum mismatch"):
        commit_fragmented(store, conversation, 1, manifest.model_dump_json().encode())
    assert archive_through(store, conversation) == 0


@pytest.mark.asyncio
async def test_deferred_inputs_publish_and_checkpoint_without_a_run(
    tmp_path, monkeypatch
):
    conversation = uuid4()
    spool = tmp_path / "spool"
    persistent = tmp_path / "conversations"
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_IDS", str(conversation))
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_SPOOL", str(spool))
    monkeypatch.setenv(
        "OPENHANDS_TRAJECTORY_WITNESS_SPOOL", str(tmp_path / "witness-spool")
    )
    stores = {name: DirectoryStore(tmp_path / name) for name in ("journal", "witness")}
    store = stores["journal"]
    client_type = httpx.AsyncClient

    def handle(request):
        stream_store = stores[request.url.path.rsplit("/", 1)[-1]]
        through = (
            archive_through(stream_store, str(conversation))
            if request.method == "GET"
            else commit_batch(
                stream_store,
                str(conversation),
                int(request.url.params["first"]),
                request.content,
            )
        )
        return httpx.Response(200, json={"acked_through": through})

    monkeypatch.setattr(
        trajectory_webhook.httpx,
        "AsyncClient",
        lambda **kw: client_type(transport=httpx.MockTransport(handle), **kw),
    )
    service = EventService(
        stored=StoredConversation(
            id=conversation,
            workspace=LocalWorkspace(working_dir=str(tmp_path / "workspace")),
            confirmation_policy=NeverConfirm(),
            hook_config=HookConfig.model_validate(
                {
                    "session_end": [
                        {"hooks": [{"command": "printf synthetic-session-end"}]}
                    ]
                }
            ),
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        ),
        conversations_dir=persistent,
        agent=Agent(llm=LLM(model="gpt-4o")),
        trajectory_webhook=("https://cloud.test", {}),
    )
    async with service:
        assert service._conversation is not None
        native_events = service._conversation._state.events
        for expected, text in enumerate(("initial input", "deferred follow-up"), 1):
            await service.send_message(
                Message(role="user", content=[TextContent(text=text)]), run=False
            )
            assert service._run_task is None
            assert service._trajectory_upload is not None
            await asyncio.wait_for(service._trajectory_upload, 5)
            head = store.head(f"{archive_prefix(str(conversation))}/head.json")
            assert head is not None
            seal = read_seal(store, ObjectRef.model_validate_json(head.data))
            messages = [
                row.payloads[0]["llm_message"]["content"][0]["text"]
                for row in read_segments(store, seal)
                if row.record.data.get("event_kind") == "MessageEvent"
                and row.payloads[0]["source"] == "user"
            ]
            assert len(messages) == expected
            assert messages[-1] == text

        checkpoint = service.conversation_dir / f".trajectory-{conversation}.zip"
        acknowledged = archive_through(store, str(conversation))
        with ZipFile(checkpoint) as snapshot, snapshot.open("shadow") as database:
            assert (
                json.loads(snapshot.read("watermarks.json"))["shadow"] == acknowledged
            )
            recovered = Journal(
                tmp_path / "after-kill", str(conversation), checkpoint=database
            )
            with recovered.read() as (through, rows):
                assert through == acknowledged
                assert (
                    sum(row.data.get("event_kind") == "MessageEvent" for row, _ in rows)
                    == 2
                )

    with ZipFile(checkpoint) as snapshot:
        final = json.loads(snapshot.read("watermarks.json"))
    assert final["final"]
    assert (
        final["shadow"] == archive_through(store, str(conversation)) == acknowledged + 1
    )
    assert final["witness"] == archive_through(stores["witness"], str(conversation))
    (hook,) = (
        event for event in native_events if isinstance(event, HookExecutionEvent)
    )
    head = store.head(f"{archive_prefix(str(conversation))}/head.json")
    assert head is not None
    seal = read_seal(store, ObjectRef.model_validate_json(head.data))
    assert any(
        row.record.data.get("event_id") == hook.id for row in read_segments(store, seal)
    )


@pytest.mark.asyncio
async def test_replacement_sandbox_uploads_unacknowledged_tail_from_checkpoint(
    tmp_path, monkeypatch
):
    conversation_id = uuid4()
    workspace = tmp_path / "workspace"
    ephemeral = tmp_path / "local"
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_IDS", str(conversation_id))
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_SPOOL", str(ephemeral / "journal"))
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_WITNESS_SPOOL", str(ephemeral / "witness"))
    stored = StoredConversation(
        id=conversation_id,
        workspace=LocalWorkspace(working_dir=str(workspace / "project")),
        confirmation_policy=NeverConfirm(),
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    conversation_dir = workspace / "conversations"
    service = EventService(
        stored=stored,
        conversations_dir=conversation_dir,
        agent=Agent(llm=LLM(model="gpt-4o")),
    )
    stores = {name: DirectoryStore(tmp_path / name) for name in ("journal", "witness")}
    async with service:
        assert service._conversation is not None
        capture = service._conversation._trajectory
        assert capture is not None
        assert capture.journal is not None and capture.witness is not None
        instance = capture.journal.instance_id
        witness_instance = capture.witness.instance_id
        for name, journal in (
            ("journal", capture.journal),
            ("witness", capture.witness),
        ):
            journal.append("test_record", {}, payloads=("shared",))
            data, _ = batch_after(journal, 0)
            assert commit_batch(stores[name], str(conversation_id), 1, data) == 1
            for index in range(179):
                journal.append("test_record", {"index": index}, payloads=("shared",))

    rmtree(ephemeral)
    real_client = httpx.AsyncClient
    starts = {"journal": [], "witness": []}

    def handle(request):
        assert request.headers["X-Session-API-Key"] == "rotated-key"
        assert request.url.path.split("/")[-2] == instance
        stream = request.url.path.split("/")[-1]
        store = stores[stream]
        if request.method == "POST":
            first = int(request.url.params["first"])
            starts[stream].append(first)
            result = commit_batch(store, str(conversation_id), first, request.content)
        else:
            result = archive_through(store, str(conversation_id))
        return httpx.Response(200, json={"acked_through": result})

    monkeypatch.setattr(
        trajectory_webhook.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    replacement = EventService(stored=stored, conversations_dir=conversation_dir)
    replacement.trajectory_webhook = (
        "https://cloud.test",
        {"X-Session-API-Key": "rotated-key"},
    )
    async with replacement:
        assert replacement._conversation is not None
        resumed = replacement._conversation._trajectory
        assert resumed is not None
        assert resumed.journal is not None and resumed.witness is not None
        assert resumed.journal.instance_id == instance
        assert resumed.witness.instance_id == witness_instance
        assert replacement._trajectory_upload is not None
        await asyncio.wait_for(replacement._trajectory_upload, 10)
        assert starts == {"journal": [2, 130], "witness": [2, 130]}
        for store in stores.values():
            head = store.head(f"{archive_prefix(str(conversation_id))}/head.json")
            assert head is not None
            seal = read_seal(store, ObjectRef.model_validate_json(head.data))
            records = list(read_segments(store, seal))
            assert [item.record.sequence for item in records] == list(range(1, 181))
            assert all(item.payloads == ("shared",) for item in records)


@pytest.mark.asyncio
async def test_retries_after_the_run_finishes(tmp_path, monkeypatch):
    journal = Journal(tmp_path / "spool", str(uuid4()))
    ticket = Run(ShadowCapture(journal), uuid4().hex)
    journal.append("run_end", {"status": "finished"}, run_id=ticket.run_id)
    done = asyncio.Event()
    done.set()
    replies = iter([429, 503, 200])
    delays = []
    uploads = []

    def handler(request):
        if request.method == "GET":
            return httpx.Response(200, json={"acked_through": 0})
        uploads.append(request.content)
        status = next(replies)
        return httpx.Response(
            status,
            headers={"Retry-After": "3"},
            json={"acked_through": 1} if status == 200 else {},
        )

    retry_delay = trajectory_webhook._retry_delay

    def observe_delay(error, attempt):
        delays.append(retry_delay(error, attempt))
        return 0

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(
        trajectory_webhook.httpx, "AsyncClient", lambda **_kwargs: client
    )
    monkeypatch.setattr(trajectory_webhook, "_retry_delay", observe_delay)
    monkeypatch.setattr(trajectory_webhook, "_INTERVAL", 0)

    await asyncio.wait_for(
        trajectory_webhook.publish(ticket.capture, "https://cloud.test", {}, done), 2
    )
    assert delays[0] == 3
    assert delays[1] >= 3
    assert len(uploads) == 3 and len(set(uploads)) == 1


@pytest.mark.asyncio
async def test_caught_up_upload_uses_only_local_reads(tmp_path):
    journal = Journal(tmp_path / "spool", str(uuid4()))
    journal.append("run_start", {}, run_id=uuid4().hex)
    requests = []

    def handler(request):
        requests.append(request.method)
        return httpx.Response(
            200, json={"acked_through": int(request.method == "POST")}
        )

    stream = trajectory_webhook._Stream("https://cloud.test/journal", journal)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await stream.flush(client, now=0)
        await stream.flush(client, now=1)
        await stream.flush(client, now=2)
    assert stream.caught_up
    assert requests == ["GET", "POST"]
