import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from shutil import rmtree
from threading import Event
from uuid import uuid4
from zipfile import ZipFile

import httpx
import pytest

from openhands.agent_server.config import load_config
from openhands.agent_server.conversation_lease import (
    ConversationLease,
    ConversationLeaseHeldError,
)
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.event_service import EventService, StoredConversation
from openhands.agent_server.persistence import (
    ServerStores,
    trajectory_batches,
    trajectory_webhook,
)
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
    archive_checkpoint,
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


@pytest.mark.parametrize(
    "phase", ["watermark", "read", "staged", "cas", "lost_head", "lost_staged_head"]
)
def test_concurrent_publish_during_archive_initialization(tmp_path, phase):
    conversation = str(uuid4())
    journal = Journal(tmp_path / "spool", conversation)
    for sequence in range(1, 5):
        journal.append("test_record", {"sequence": sequence})
    prefix, _ = batch_after(journal, 0)
    for sequence in range(5, 9):
        journal.append("test_record", {"sequence": sequence})
    complete, _ = batch_after(journal, 0)

    prefix_key = archive_prefix(conversation)
    head_key = f"{prefix_key}/head.json"
    archive = tmp_path / "archive"
    winner = DirectoryStore(archive)
    paused = Event()
    published = Event()

    def wait_for_winner():
        paused.set()
        assert published.wait(5)

    class DelayedStore(DirectoryStore):
        def head(self, key):
            current = super().head(key)
            if (
                phase in ("watermark", "read", "lost_head")
                and key == head_key
                and not paused.is_set()
            ):
                wait_for_winner()
            return current

        def put(self, key, data):
            ref = super().put(key, data)
            if (
                phase in ("staged", "lost_staged_head")
                and key.startswith(f"{prefix_key}/seals/")
                and not paused.is_set()
            ):
                wait_for_winner()
            return ref

        def advance(self, key, previous, data):
            if phase == "cas" and not paused.is_set():
                wait_for_winner()
            super().advance(key, previous, data)

    delayed = DelayedStore(archive)
    with ThreadPoolExecutor(max_workers=1) as pool:
        if phase == "watermark":
            attempt = pool.submit(archive_through, delayed, conversation)
        else:
            attempt = pool.submit(commit_batch, delayed, conversation, 1, complete)
        try:
            assert paused.wait(5)
            assert commit_batch(winner, conversation, 1, prefix) == 4
            if phase in ("lost_head", "lost_staged_head"):
                (archive / head_key).unlink()
        finally:
            published.set()
        if phase in ("lost_head", "lost_staged_head"):
            with pytest.raises(
                ArchiveGap, match="acknowledged archive head is missing"
            ):
                attempt.result()
            assert winner.head(head_key) is None
            return
        if phase in ("staged", "cas"):
            with pytest.raises(OSError, match="head changed during publish"):
                attempt.result()
        else:
            assert attempt.result() == (4 if phase == "watermark" else 8)

    assert commit_batch(delayed, conversation, 1, complete) == 8
    head = delayed.head(head_key)
    assert head is not None
    seal = read_seal(delayed, ObjectRef.model_validate_json(head.data))
    assert [(segment.first, segment.last) for segment in seal.segments] == [
        (1, 4),
        (5, 8),
    ]
    assert [
        decoded.record.sequence for decoded in read_segments(delayed, seal)
    ] == list(range(1, 9))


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
        if request.method == "GET":
            through, checksum = archive_checkpoint(stream_store, str(conversation))
            return httpx.Response(
                200, json={"acked_through": through, "prefix_sha256": checksum}
            )
        through = commit_batch(
            stream_store,
            str(conversation),
            int(request.url.params["first"]),
            request.content,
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
@pytest.mark.parametrize("lease_held", [False, True])
async def test_replacement_sandbox_uploads_unacknowledged_tail_from_checkpoint(
    tmp_path, monkeypatch, lease_held
):
    conversation_id = uuid4()
    workspace = tmp_path / "workspace"
    ephemeral = tmp_path / "local"
    cloud_url = "https://cloud.test"
    monkeypatch.setenv(
        "OPENHANDS_TRAJECTORY_SHADOW_IDS", f"invalid, {conversation_id.hex.upper()} "
    )
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_SPOOL", str(ephemeral / "journal"))
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_WITNESS_SPOOL", str(ephemeral / "witness"))
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_CLOUD_URL", cloud_url)
    monkeypatch.setenv("OH_WEBHOOKS_0_BASE_URL", cloud_url)
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(workspace / ".openhands"))
    stored = StoredConversation(
        id=conversation_id,
        workspace=LocalWorkspace(working_dir=str(workspace / "project")),
        confirmation_policy=NeverConfirm(),
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    conversation_dir = workspace / "conversations"
    monkeypatch.setenv("OH_CONVERSATIONS_PATH", str(conversation_dir))
    monkeypatch.setenv("OH_SECRET_KEY", "old-key")
    service = EventService(
        stored=stored,
        conversations_dir=conversation_dir,
        agent=Agent(llm=LLM(model="gpt-4o")),
    )
    stores = {name: DirectoryStore(tmp_path / name) for name in ("journal", "witness")}
    starts = {"journal": [], "witness": []}
    expected_prefix = {"journal": 1, "witness": 2}
    expected_through = {
        name: through + 179 for name, through in expected_prefix.items()
    }
    async with service:
        await service.save_meta()
        assert service._conversation is not None
        capture = service._conversation._trajectory
        assert capture is not None
        assert capture.journal is not None and capture.witness is not None
        instance = capture.journal.instance_id
        for name, journal in (
            ("journal", capture.journal),
            ("witness", capture.witness),
        ):
            journal.append("test_record", {}, payloads=("shared",))
            data, _ = batch_after(journal, 0)
            assert (
                commit_batch(stores[name], str(conversation_id), 1, data)
                == expected_prefix[name]
            )
            for index in range(179):
                journal.append("test_record", {"index": index}, payloads=("shared",))

    rmtree(ephemeral)
    real_client = httpx.AsyncClient
    caught_up = set()
    uploaded = asyncio.Event()

    def handle(request):
        if request.headers.get("X-Session-API-Key") != "rotated-key":
            return httpx.Response(401)
        if not request.url.path.startswith("/trajectories/"):
            return httpx.Response(200)
        assert request.url.path.split("/")[-2] == instance
        stream = request.url.path.split("/")[-1]
        store = stores[stream]
        if request.method == "POST":
            first = int(request.url.params["first"])
            starts[stream].append(first)
            result = commit_batch(store, str(conversation_id), first, request.content)
            if result == expected_through[stream]:
                caught_up.add(stream)
                if caught_up == stores.keys():
                    uploaded.set()
        else:
            result, checksum = archive_checkpoint(store, str(conversation_id))
            return httpx.Response(
                200, json={"acked_through": result, "prefix_sha256": checksum}
            )
        return httpx.Response(200, json={"acked_through": result})

    monkeypatch.setattr(
        trajectory_webhook.httpx,
        "AsyncClient",
        lambda **kwargs: real_client(transport=httpx.MockTransport(handle), **kwargs),
    )
    monkeypatch.setenv("SESSION_API_KEY", "rotated-key")
    config = load_config(tmp_path / "no-config.json")
    replacement = ConversationService.get_instance(
        config, ServerStores.from_config(config)
    )
    held_attempts = []
    if lease_held:
        prior_owner = ConversationLease(
            conversation_dir=conversation_dir / conversation_id.hex,
            owner_instance_id="prior-owner",
            ttl_seconds=1,
        )
        claim = ConversationLease.claim

        def claim_after_prior_owner(lease):
            if not held_attempts:
                claim(prior_owner)
            try:
                return claim(lease)
            except ConversationLeaseHeldError as exc:
                held_attempts.append(exc)
                raise

        monkeypatch.setattr(ConversationLease, "claim", claim_after_prior_owner)
    async with replacement:
        await asyncio.wait_for(uploaded.wait(), 10)
        assert bool(held_attempts) == lease_held
        assert starts == {"journal": [2, 130], "witness": [3, 131]}
        for name, store in stores.items():
            head = store.head(f"{archive_prefix(str(conversation_id))}/head.json")
            assert head is not None
            seal = read_seal(store, ObjectRef.model_validate_json(head.data))
            records = list(read_segments(store, seal))
            assert [item.record.sequence for item in records] == list(
                range(1, expected_through[name] + 1)
            )
            if name == "witness":
                contract, *records = records
                assert contract.record.kind == "capture_contract"
            assert all(item.payloads == ("shared",) for item in records)


@pytest.mark.asyncio
async def test_resume_without_spool_or_checkpoint_disables_capture(
    tmp_path, monkeypatch
):
    conversation_id = uuid4()
    spool = tmp_path / "spool"
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_IDS", str(conversation_id))
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_SPOOL", str(spool))
    stored = StoredConversation(
        id=conversation_id,
        workspace=LocalWorkspace(working_dir=str(tmp_path / "workspace")),
        confirmation_policy=NeverConfirm(),
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    conversations_dir = tmp_path / "conversations"
    service = EventService(
        stored=stored,
        conversations_dir=conversations_dir,
        agent=Agent(llm=LLM(model="gpt-4o")),
    )
    async with service:
        assert service._conversation is not None
        capture = service._conversation._trajectory
        assert capture is not None and capture.enabled
    rmtree(spool)
    checkpoint = service.conversation_dir / f".trajectory-{conversation_id}.zip"
    checkpoint.unlink(missing_ok=True)

    async with EventService(
        stored=stored, conversations_dir=conversations_dir
    ) as resumed:
        assert resumed._conversation is not None
        capture = resumed._conversation._trajectory
        assert capture is not None and not capture.enabled
        assert capture.journal is None
        assert not list(spool.glob("*.sqlite3"))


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
@pytest.mark.parametrize(
    ("method", "fallback"),
    [("GET", "404"), ("POST", "405"), ("GET", "html"), ("POST", "invalid_ack")],
)
async def test_idle_upload_retries_an_incompatible_receiver(
    tmp_path, monkeypatch, caplog, method, fallback
):
    identifier = str(uuid4())
    journal = Journal(tmp_path / "spool", identifier)
    witness = Journal(tmp_path / "witness", identifier)
    journal.append("run_end", {"status": "finished"}, run_id=uuid4().hex)
    witness.append("run_end", {"status": "finished"}, run_id=uuid4().hex)
    capture = ShadowCapture(journal, witness=witness)
    idle = asyncio.Event()
    idle.set()
    denied = []
    accepted = {"journal": [], "witness": []}
    stores = {name: DirectoryStore(tmp_path / name / "archive") for name in accepted}

    def handle(request):
        stream = request.url.path.rsplit("/", 1)[-1]
        if stream == "witness" and request.method == method and len(denied) < 4:
            denied.append(request)
            headers = {"Retry-After": "75"} if len(denied) == 1 else {}
            if fallback == "html":
                return httpx.Response(
                    200, text="<html>old receiver</html>", headers=headers
                )
            if fallback == "invalid_ack":
                return httpx.Response(200, json={"acked_through": "1"}, headers=headers)
            return httpx.Response(int(fallback), headers=headers)
        if request.method == "POST":
            commit_batch(
                stores[stream],
                identifier,
                int(request.url.params["first"]),
                request.content,
                expected_prefix=request.url.params["prefix_sha256"],
                require_prefix=True,
            )
            accepted[stream].append(request.content)
        through, prefix = archive_checkpoint(stores[stream], identifier)
        return httpx.Response(
            200, json={"acked_through": through, "prefix_sha256": prefix}
        )

    client = httpx.AsyncClient
    monkeypatch.setattr(
        trajectory_webhook.httpx,
        "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(handle), **kwargs),
    )
    delays = []
    retry_delay = trajectory_webhook._retry_delay

    def observe_delay(error, attempt):
        delays.append(retry_delay(error, attempt))
        return 0

    monkeypatch.setattr(trajectory_webhook, "_retry_delay", observe_delay)
    monkeypatch.setattr(trajectory_webhook, "_INTERVAL", 0)
    await asyncio.wait_for(
        trajectory_webhook.publish(capture, "https://cloud.test", {}, idle), 2
    )
    assert len(denied) == 4
    assert delays[0] == 75
    assert 30 <= delays[1] <= 60
    assert all(60 <= delay <= 120 for delay in delays[2:])
    assert [len(sent) for sent in accepted.values()] == [1, 1]
    for source, store in ((journal, stores["journal"]), (witness, stores["witness"])):
        with source.read() as (head, _):
            assert archive_through(store, identifier) == head
    if method == "POST":
        assert all(request.content == accepted["witness"][0] for request in denied)
    failures = [
        message
        for message in caplog.messages
        if "Cloud trajectory upload failed" in message
    ]
    assert len(failures) == 2
    assert all("retry=True" in failure for failure in failures)
    assert "old receiver" not in caplog.text


@pytest.mark.asyncio
async def test_malformed_fragment_acknowledgment_retries_upload(tmp_path, monkeypatch):
    journal = Journal(tmp_path / "spool", str(uuid4()))
    journal.append("run_end", {"status": "finished"}, run_id=uuid4().hex)
    monkeypatch.setattr(trajectory_webhook, "MAX_BATCH_BYTES", 64)
    fragments = []

    def handle(request):
        if request.method == "GET":
            return httpx.Response(200, json={"acked_through": 0})
        if request.method == "PUT":
            fragments.append(request.content)
            if len(fragments) == 1:
                return httpx.Response(200, json={"key": "missing-fragment-metadata"})
            return httpx.Response(
                200,
                json={
                    "key": "fragment",
                    "sha256": digest(request.content),
                    "size": len(request.content),
                },
            )
        return httpx.Response(200, json={"acked_through": 1})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        stream = trajectory_webhook._Stream("https://cloud.test/journal", journal)
        now = asyncio.get_running_loop().time()
        await stream.flush(client, now)
        assert not stream.stopped
        assert not stream.caught_up
        assert stream.after == 0
        assert 15 <= stream.retry_at - now < 31
        await stream.flush(client, stream.retry_at)
    assert stream.caught_up
    assert stream.after == 1
    assert fragments[0] == fragments[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", ["lineage", "prefix", "range", "fragment"])
async def test_upload_stops_on_conflicting_receiver_evidence(
    tmp_path, monkeypatch, caplog, conflict
):
    journal = Journal(tmp_path / "spool", str(uuid4()))
    journal.append("run_end", {"status": "finished"}, run_id=uuid4().hex)

    def handle(request):
        requests.append(request.method)
        if conflict == "lineage":
            return httpx.Response(
                409, json={"detail": "Trajectory capture identity conflicts"}
            )
        if request.method == "GET":
            payload = (
                {"acked_through": 1, "prefix_sha256": "0" * 64}
                if conflict == "prefix"
                else {"acked_through": 0}
            )
            return httpx.Response(200, json=payload)
        if request.method == "PUT":
            return httpx.Response(
                200,
                json={
                    "key": "fragment",
                    "sha256": "0" * 64,
                    "size": len(request.content),
                },
            )
        return httpx.Response(200, json={"acked_through": 2})

    requests = []
    if conflict == "fragment":
        monkeypatch.setattr(trajectory_webhook, "MAX_BATCH_BYTES", 64)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
        loop = asyncio.get_running_loop()
        stream = trajectory_webhook._Stream("https://cloud.test/journal", journal)
        await stream.flush(client, loop.time())
        assert stream.stopped
        assert not stream.caught_up
        assert stream.after in (None, 0)
        await stream.flush(client, loop.time() + 120)
    assert (
        requests
        == {
            "lineage": ["GET"],
            "prefix": ["GET"],
            "range": ["GET", "POST"],
            "fragment": ["GET", "PUT"],
        }[conflict]
    )
    assert "retry=False" in caplog.text
    with journal.read() as (head, _):
        assert head == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(("denied_method", "status"), [("GET", 401), ("POST", 403)])
async def test_auth_failure_retries_a_backlog_after_writes_stop(
    tmp_path, monkeypatch, denied_method, status
):
    identifier = str(uuid4())
    journal = Journal(tmp_path / "spool", identifier)
    witness = Journal(tmp_path / "witness", identifier)
    journal.append("run_end", {"status": "finished"}, run_id=uuid4().hex)
    idle = asyncio.Event()
    idle.set()
    dirty = asyncio.Event()
    requests = []
    delays = []
    store = DirectoryStore(tmp_path / "archive")
    witness_store = DirectoryStore(tmp_path / "witness-archive")

    def handle(request):
        assert request.headers.get("X-Session-API-Key") == "session-key"
        if request.url.path.endswith("/witness"):
            through = (
                commit_batch(witness_store, identifier, 1, request.content)
                if request.method == "POST"
                else archive_through(witness_store, identifier)
            )
            return httpx.Response(200, json={"acked_through": through})
        assert request.url.path.endswith("/journal")
        requests.append(request.method)
        if request.method == denied_method and requests.count(denied_method) <= 3:
            assert archive_through(store, identifier) == 0
            return httpx.Response(status)
        if request.method == "POST":
            through = commit_batch(store, identifier, 1, request.content)
        else:
            through = archive_through(store, identifier)
        return httpx.Response(200, json={"acked_through": through})

    retry_delay = trajectory_webhook._retry_delay

    def expedite(error, failures):
        delays.append(retry_delay(error, failures))
        return 0

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        trajectory_webhook.httpx,
        "AsyncClient",
        lambda **kwargs: client_type(transport=httpx.MockTransport(handle), **kwargs),
    )
    monkeypatch.setattr(trajectory_webhook, "_retry_delay", expedite)
    monkeypatch.setattr(trajectory_webhook, "_INTERVAL", 0)
    await asyncio.wait_for(
        trajectory_webhook.publish(
            ShadowCapture(journal, witness),
            "https://cloud.test",
            {"X-Session-API-Key": "session-key"},
            idle,
            dirty,
        ),
        2,
    )
    assert archive_through(store, identifier) == 1
    assert archive_through(witness_store, identifier) == 1
    assert requests == ["GET"] * (4 if denied_method == "GET" else 1) + ["POST"] * (
        4 if denied_method == "POST" else 1
    )
    assert len(delays) == 3
    assert 15 <= delays[0] <= 30
    assert all(30 <= delay <= 60 for delay in delays[1:])


@pytest.mark.asyncio
async def test_marked_capture_disabled_stops_upload_with_spool_retained(
    tmp_path, monkeypatch
):
    journal = Journal(tmp_path / "spool", str(uuid4()))
    journal.append("run_start", {}, run_id=uuid4().hex)
    requests = []

    def handle(request):
        requests.append(request.method)
        return httpx.Response(
            404, headers={"X-OpenHands-Trajectory-Error": "capture-disabled"}
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(trajectory_webhook.httpx, "AsyncClient", lambda **_: client)
    disabled = asyncio.Event()
    idle = asyncio.Event()
    idle.set()
    await asyncio.wait_for(
        trajectory_webhook.publish(
            ShadowCapture(journal),
            "https://cloud.test",
            {},
            idle,
            cloud_disabled=disabled,
        ),
        2,
    )
    assert disabled.is_set()
    assert requests == ["GET"]
    with journal.read() as (head, _):
        assert head == 1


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


@pytest.mark.asyncio
@pytest.mark.parametrize("ack", ["dropped", "different"])
async def test_publish_reuses_stream_prefixes_across_tasks(
    tmp_path, monkeypatch, request, ack
):
    identifier = str(uuid4())
    journal = Journal(tmp_path / "spool", identifier)
    witness = Journal(tmp_path / "witness", identifier)
    capture = ShadowCapture(journal, witness)
    request.addfinalizer(capture.close)
    stores = {
        "journal": DirectoryStore(tmp_path / "archive"),
        "witness": DirectoryStore(tmp_path / "witness-archive"),
    }
    consumed = {journal: [], witness: []}
    uploads = []
    bad_ack = asyncio.Event()
    bad_ack_at = None
    corrupt_watermark = False
    idle = asyncio.Event()
    idle.set()
    read = Journal.read

    @contextmanager
    def count_reads(self, *, after=0):
        with read(self, after=after) as (head, records):

            def counted():
                for record, payloads in records:
                    consumed[self].append(record.sequence)
                    yield record, payloads

            yield head, counted()

    def handler(request):
        stream = request.url.path.rsplit("/", 1)[-1]
        store = stores[stream]
        if request.method == "GET":
            through, checksum = archive_checkpoint(store, identifier)
            if stream == "journal" and corrupt_watermark:
                checksum = digest(b"wrong prefix")
            return httpx.Response(
                200, json={"acked_through": through, "prefix_sha256": checksum}
            )
        first = int(request.url.params["first"])
        through = commit_batch(
            store,
            identifier,
            first,
            request.content,
            expected_prefix=request.url.params["prefix_sha256"],
            require_prefix=True,
        )
        uploads.append((stream, first, through))
        if stream == "journal" and through == bad_ack_at:
            bad_ack.set()
            if ack == "dropped":
                raise httpx.ReadError("Dropped acknowledgment", request=request)
            return httpx.Response(200, json={"acked_through": through - 1})
        return httpx.Response(200, json={"acked_through": through})

    client_type = httpx.AsyncClient
    monkeypatch.setattr(Journal, "read", count_reads)
    monkeypatch.setattr(
        trajectory_webhook.httpx,
        "AsyncClient",
        lambda **kwargs: client_type(transport=httpx.MockTransport(handler), **kwargs),
    )
    monkeypatch.setattr(trajectory_batches, "MAX_BATCH_RECORDS", 3)
    monkeypatch.setattr(trajectory_webhook, "_INTERVAL", 0)

    def start_publish():
        return asyncio.create_task(
            trajectory_webhook.publish(capture, "https://cloud.test", {}, idle)
        )

    async def publish():
        await asyncio.wait_for(start_publish(), 2)

    for sequence in range(1, 6):
        journal.append("probe", {"index": sequence}, payloads=(str(sequence),))
    for sequence in range(2, 4):
        capture._append_witness("probe", {"index": sequence}, uuid4().hex)
    await publish()
    assert consumed == {journal: list(range(1, 6)), witness: [1, 2, 3]}
    head_key = f"{archive_prefix(identifier)}/head.json"
    original_head = stores["journal"].head(head_key)
    assert original_head is not None
    consumed[journal].clear()
    consumed[witness].clear()

    journal.append("probe", {})
    capture._append_witness("probe", {}, uuid4().hex)
    capture._append_witness("probe", {}, uuid4().hex)
    await publish()
    assert consumed == {journal: [6], witness: [4, 5]}
    consumed[journal].clear()
    consumed[witness].clear()

    bad_ack_at = journal.append("probe", {})
    interrupted = start_publish()
    await asyncio.wait_for(bad_ack.wait(), 2)
    if ack == "dropped":
        interrupted.cancel()
        with pytest.raises(asyncio.CancelledError):
            await interrupted
    else:
        await asyncio.wait_for(interrupted, 2)
    bad_ack_at = None
    assert consumed == {journal: [7], witness: []}
    consumed[journal].clear()
    journal.append("probe", {})
    await publish()
    assert consumed == {journal: [7, 8], witness: []}

    consumed[journal].clear()
    uploads.clear()
    journal_store = stores["journal"]
    journal_store.advance(head_key, journal_store.head(head_key), original_head.data)
    monkeypatch.setattr(trajectory_batches, "MAX_BATCH_RECORDS", 2)
    await publish()
    assert consumed == {journal: list(range(1, 9)), witness: []}
    assert uploads == [("journal", 6, 7), ("journal", 8, 8)]

    uploads.clear()
    corrupt_watermark = True
    journal.append("probe", {})
    capture._append_witness("probe", {}, uuid4().hex)
    await publish()
    assert uploads == [("witness", 6, 6)]
    assert archive_through(journal_store, identifier) == 8
    corrupt_watermark = False

    with closing(sqlite3.connect(journal.path)) as db, db:
        body = db.execute("SELECT body FROM records WHERE sequence = 1").fetchone()[0]
        row = json.loads(body)
        row["data"]["index"] = "corrupt"
        db.execute(
            "UPDATE records SET body = ? WHERE sequence = 1",
            (json.dumps(row).encode(),),
        )
    capture.close()
    consumed[journal].clear()
    consumed[witness].clear()
    uploads.clear()
    await publish()
    assert consumed == {journal: list(range(1, 9)), witness: list(range(1, 7))}
    assert uploads == []

    reopened = Journal(tmp_path / "spool", identifier)
    consumed[reopened] = []
    capture = ShadowCapture(reopened)
    request.addfinalizer(capture.close)
    await publish()
    assert consumed[reopened] == list(range(1, 9))
    assert uploads == []
    assert archive_through(journal_store, identifier) == 8


def _fenced_backoff_receiver(tmp_path, identifier, healthy_after_fence):
    store = DirectoryStore(tmp_path / "archive")
    posts = []
    first_failure = asyncio.Event()

    def handle(request):
        if request.method == "POST":
            posts.append(request)
            if len(posts) == 1 or not healthy_after_fence:
                first_failure.set()
                return httpx.Response(503, headers={"Retry-After": "60"})
            through = commit_batch(
                store, identifier, int(request.url.params["first"]), request.content
            )
            return httpx.Response(200, json={"acked_through": through})
        return httpx.Response(
            200, json={"acked_through": archive_through(store, identifier)}
        )

    return store, posts, first_failure, handle


@pytest.mark.asyncio
@pytest.mark.parametrize("healthy_after_fence", [True, False])
async def test_fence_wakes_the_retry_backoff_for_one_bounded_attempt(
    tmp_path, monkeypatch, healthy_after_fence
):
    identifier = str(uuid4())
    journal = Journal(tmp_path / "spool", identifier)
    journal.append("run_end", {"status": "finished"}, run_id=uuid4().hex)
    capture = ShadowCapture(journal)
    store, posts, first_failure, handle = _fenced_backoff_receiver(
        tmp_path, identifier, healthy_after_fence
    )
    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        trajectory_webhook.httpx,
        "AsyncClient",
        lambda **kwargs: client_type(transport=httpx.MockTransport(handle), **kwargs),
    )
    idle, dirty = asyncio.Event(), asyncio.Event()
    idle.set()
    upload = asyncio.create_task(
        trajectory_webhook.publish(capture, "https://cloud.test", {}, idle, dirty)
    )
    await asyncio.wait_for(first_failure.wait(), 2)
    capture.close()
    dirty.set()
    started = asyncio.get_running_loop().time()

    unsent = await asyncio.wait_for(upload, 4)

    assert asyncio.get_running_loop().time() - started < 1
    assert len(posts) == 2
    assert unsent is not healthy_after_fence
    assert archive_through(store, identifier) == (1 if healthy_after_fence else 0)


@pytest.mark.asyncio
@pytest.mark.parametrize("recovers", [True, False])
async def test_close_during_upload_backoff_is_bounded(tmp_path, monkeypatch, recovers):
    conversation = uuid4()
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_IDS", str(conversation))
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_SPOOL", str(tmp_path / "spool"))
    monkeypatch.setenv(
        "OPENHANDS_TRAJECTORY_WITNESS_SPOOL", str(tmp_path / "witness-spool")
    )
    stores = {name: DirectoryStore(tmp_path / name) for name in ("journal", "witness")}
    failing = False
    failed = asyncio.Event()
    client_type = httpx.AsyncClient

    def handle(request):
        stream_store = stores[request.url.path.rsplit("/", 1)[-1]]
        if request.method == "POST" and failing:
            failed.set()
            return httpx.Response(503, headers={"Retry-After": "60"})
        if request.method == "GET":
            through, checksum = archive_checkpoint(stream_store, str(conversation))
            return httpx.Response(
                200, json={"acked_through": through, "prefix_sha256": checksum}
            )
        through = commit_batch(
            stream_store,
            str(conversation),
            int(request.url.params["first"]),
            request.content,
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
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        ),
        conversations_dir=tmp_path / "conversations",
        agent=Agent(llm=LLM(model="gpt-4o")),
        trajectory_webhook=("https://cloud.test", {}),
    )
    async with service:
        await service.send_message(
            Message(role="user", content=[TextContent(text="first")]), run=False
        )
        assert service._trajectory_upload is not None
        await asyncio.wait_for(service._trajectory_upload, 5)
        first_acked = archive_through(stores["journal"], str(conversation))
        failing = True
        await service.send_message(
            Message(role="user", content=[TextContent(text="second")]), run=False
        )
        await asyncio.wait_for(failed.wait(), 5)
        failing = not recovers
        loop = asyncio.get_running_loop()
        closing_at = loop.time()
    closed_in = loop.time() - closing_at

    spool = Journal(tmp_path / "spool", str(conversation))
    with spool.read() as (head, _):
        pass
    acked = archive_through(stores["journal"], str(conversation))
    assert head > first_acked > 0
    assert closed_in < 4
    assert service.trajectory_delivery_interrupted is not recovers
    assert (acked == head) is recovers
