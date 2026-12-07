import asyncio
import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from threading import Event as ThreadEvent
from time import monotonic, sleep
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openhands.agent_server import (
    conversation_service as conversation_service_module,
    event_service as event_service_module,
)
from openhands.agent_server.api import create_app
from openhands.agent_server.config import Config
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.event_service import EventService
from openhands.agent_server.exceptions import ConversationRunLimitExceeded
from openhands.agent_server.persistence import trajectory_ingress, trajectory_webhook
from openhands.agent_server.persistence.trajectory_archive import DirectoryStore
from openhands.agent_server.persistence.trajectory_batches import (
    archive_through,
    commit_batch,
)
from openhands.agent_server.server_context import server_context_of
from openhands.sdk import LLM, Agent, LocalWorkspace, Message
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.errors import Conflict, Unavailable
from openhands.sdk.event.llm_convertible import MessageEvent
from openhands.sdk.observability.trajectory_journal import Journal
from tests.sdk.conversation.test_interrupt import _make_response


_REAL_ARUN = LocalConversation._arun


@dataclass
class Receiver:
    root: Path
    receipts: dict[str, list[dict]] = field(default_factory=dict)
    admissions: Counter = field(default_factory=Counter)
    admission_started: ThreadEvent = field(default_factory=ThreadEvent)
    ingress_refused: ThreadEvent = field(default_factory=ThreadEvent)
    ingress_status: int | None = None
    reject_forwarded_completion: bool = False
    ingress_disabled: bool = False
    ingress_attempts: int = 0
    stall_ingress: bool = False
    upload_status: int | None = None
    upload_refused: ThreadEvent = field(default_factory=ThreadEvent)
    run_finished: ThreadEvent = field(default_factory=ThreadEvent)

    async def route(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")
        _, _, conversation, capture, stream, *reference = parts
        if stream in {"ingress", "admissions"}:
            self.ingress_attempts += 1
            while self.stall_ingress:
                await asyncio.sleep(0.01)
            if self.ingress_status is not None:
                self.ingress_refused.set()
                headers = (
                    {"X-OpenHands-Trajectory-Error": "capture-disabled"}
                    if self.ingress_disabled
                    else {}
                )
                return httpx.Response(self.ingress_status, headers=headers)
        if stream == "ingress":
            body = json.loads(request.content)
            if (
                self.reject_forwarded_completion
                and body["phase"] == "completed"
                and body["forwarded"]
            ):
                return httpx.Response(422)
            self.receipts.setdefault(reference[0], []).append(body)
            return httpx.Response(204)
        if stream == "admissions":
            self.admission_started.set()
            self.admissions[reference[0]] += 1
            return httpx.Response(204)
        if self.upload_status is not None:
            self.upload_refused.set()
            return httpx.Response(self.upload_status)
        store = DirectoryStore(self.root / capture / stream)
        if request.method == "GET":
            through = archive_through(store, conversation)
        else:
            through = commit_batch(
                store, conversation, int(request.url.params["first"]), request.content
            )
        return httpx.Response(200, json={"acked_through": through})


@pytest.fixture
def pilot(tmp_path, monkeypatch):
    identifier = uuid4()
    receiver = Receiver(tmp_path / "archive")
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_IDS", str(identifier))
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_SPOOL", str(tmp_path / "spool"))
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_WITNESS_SPOOL", str(tmp_path / "witness"))
    monkeypatch.setenv("LITELLM_LOCAL_MODEL_COST_MAP", "True")

    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        trajectory_webhook.httpx,
        "AsyncClient",
        partial(client_type, transport=httpx.MockTransport(receiver.route)),
    )

    async def finish(conversation):
        with conversation._state:
            conversation._state.transition(ConversationExecutionStatus.RUNNING, "test")
            conversation._state.transition(ConversationExecutionStatus.FINISHED, "test")
        receiver.run_finished.set()

    monkeypatch.setattr(
        ConversationService,
        "_trajectory_webhook_configuration",
        lambda _service: ("https://cloud.example/webhooks", {}),
    )
    monkeypatch.setattr(LocalConversation, "_arun", finish)
    app = create_app(
        Config(
            conversations_path=tmp_path / "conversations",
            bash_events_dir=tmp_path / "bash",
            enable_vscode=False,
            preload_tools=False,
            session_api_keys=[],
        )
    )
    with TestClient(app) as client:
        response = client.post(
            "/api/conversations",
            json={
                "conversation_id": str(identifier),
                "agent": Agent(llm=LLM(model="gpt-4o")).model_dump(mode="json"),
                "workspace": LocalWorkspace(working_dir=str(tmp_path)).model_dump(),
                "autotitle": False,
            },
        )
        assert response.status_code == 201
        service = server_context_of(app).conversation_service
        assert service is not None
        assert client.portal is not None
        events = client.portal.call(service.get_event_service, identifier)
        assert events is not None
        yield client, receiver, events


def user_message(reference: UUID, *, run: bool) -> dict:
    return {
        "role": "user",
        "content": [{"type": "text", "text": "test input"}],
        "request_id": str(reference),
        "run": run,
    }


def wait_for(predicate, timeout: float = 5) -> None:
    deadline = monotonic() + timeout
    while not predicate():
        assert monotonic() < deadline
        sleep(0.01)


def receipts_on_disk(service: EventService, reference: UUID) -> dict[str, dict]:
    return {
        data["receipt"]["phase"]: data
        for path in service.conversation_dir.glob(
            f".trajectory-ingress-{reference.hex}-*.json"
        )
        if (data := json.loads(path.read_text()))
    }


def test_enrolled_service_run_returns_none_and_dispatches(pilot):
    client, receiver, service = pilot
    assert client.portal is not None
    assert client.portal.call(service.run) is None
    assert receiver.run_finished.wait(5)
    wait_for(lambda: sum(receiver.admissions.values()) == 1)


@pytest.mark.timeout(10)
@pytest.mark.parametrize("route", ["events", "session"])
def test_enrolled_websocket_input_runs_by_default(pilot, route):
    client, receiver, service = pilot
    with client.websocket_connect(f"/sockets/{route}/{service.stored.id}") as socket:
        socket.send_json(
            {"role": "user", "content": [{"type": "text", "text": "test input"}]}
        )
        while True:
            frame = socket.receive_json()
            assert frame.get("type") not in {
                "input_receipts",
                "input_accepted",
                "error",
            }
            event = frame.get("event", frame)
            assert event.get("kind") != "ServerErrorEvent"
            if event.get("kind") == "MessageEvent":
                break

        assert receiver.run_finished.wait(5)
    reference = UUID(event["id"])
    accepted = receipts_on_disk(service, reference)["accepted"]["receipt"]["body"]
    assert accepted["run_requested"] is True


@pytest.mark.parametrize("route", ["events", "session"])
def test_failed_checkpoint_does_not_echo_and_socket_retry_preserves_input(
    pilot, monkeypatch, route
):
    client, receiver, service = pilot
    reference = uuid4()
    identifier = service.stored.id
    original_backup = Journal.backup

    def fail(_journal, _path):
        raise OSError("checkpoint unavailable")

    with client.websocket_connect(
        f"/sockets/{route}/{identifier}?input_receipts=true"
    ) as socket:
        if route == "session":
            assert socket.receive_json()["type"] == "sync"
        assert socket.receive_json() == {"type": "input_receipts"}
        monkeypatch.setattr(Journal, "backup", fail)
        message = user_message(reference, run=False)
        socket.send_json(message)
        while True:
            frame = socket.receive_json()
            event = frame.get("event", frame)
            assert event.get("kind") != "MessageEvent"
            assert frame.get("type") != "input_accepted"
            if event.get("kind") == "ServerErrorEvent" or frame.get("type") == "error":
                assert "checkpoint" in frame["detail"]
                break
        assert set(receipts_on_disk(service, reference)) == {"requested"}

        receiver.stall_ingress = True
        monkeypatch.setattr(Journal, "backup", original_backup)
        socket.send_json(message)
        echoed = acknowledged = False
        while not (echoed and acknowledged):
            frame = socket.receive_json()
            event = frame.get("event", frame)
            if event.get("kind") == "MessageEvent":
                assert event["id"] == str(reference)
                echoed = True
            if frame.get("type") == "input_accepted":
                assert frame["request_id"] == frame["event_id"] == str(reference)
                acknowledged = True
        accepted = receipts_on_disk(service, reference)["accepted"]["receipt"]["body"]
        assert accepted["event_id"] == str(reference)
        assert accepted["run_requested"] is False
        receiver.stall_ingress = False
        wait_for(lambda: len(receiver.receipts.get(reference.hex, [])) == 2)
        assert [item["phase"] for item in receiver.receipts[reference.hex]] == [
            "requested",
            "accepted",
        ]
        assert service._run_task is None
        state = client.portal.call(service.get_state)
        assert [e.id for e in state.events if isinstance(e, MessageEvent)] == [
            str(reference)
        ]


@pytest.mark.parametrize("route", ["create", "events"])
def test_invalid_forwarded_reference_returns_412_before_saving(pilot, route, tmp_path):
    client, receiver, service = pilot
    headers = {"X-OpenHands-Trajectory-Ingress": "invalid-reference"}
    identifier = uuid4()
    message = user_message(identifier, run=False)
    if route == "create":
        path = "/api/conversations"
        request = {
            "conversation_id": str(identifier),
            "agent": Agent(llm=LLM(model="gpt-4o")).model_dump(mode="json"),
            "workspace": LocalWorkspace(working_dir=str(tmp_path)).model_dump(),
            "initial_message": message,
            "autotitle": False,
        }
    else:
        path = f"/api/conversations/{service.stored.id}/events"
        request = message

    response = client.post(path, json=request, headers=headers)
    assert response.status_code == 412
    assert "X-OpenHands-Trajectory-Error" not in response.headers
    assert response.json()["detail"] == "Conversation trajectory ingress is unavailable"
    assert not receiver.receipts
    assert not receiver.admissions
    if route == "create":
        assert client.get(f"/api/conversations/{identifier}").status_code == 404
    else:
        state = client.portal.call(service.get_state)
        assert not any(isinstance(event, MessageEvent) for event in state.events)


@pytest.mark.parametrize("route", ["create", "events"])
def test_forwarded_unenrolled_conversation_names_agent_server(pilot, route, tmp_path):
    client, receiver, _ = pilot
    identifier = uuid4()
    message = user_message(uuid4(), run=False)
    headers = {"X-OpenHands-Trajectory-Ingress": str(uuid4())}
    launch = {
        "conversation_id": str(identifier),
        "agent": Agent(llm=LLM(model="gpt-4o")).model_dump(mode="json"),
        "workspace": LocalWorkspace(working_dir=str(tmp_path)).model_dump(),
        "autotitle": False,
    }
    if route == "create":
        response = client.post(
            "/api/conversations",
            json={**launch, "initial_message": message},
            headers=headers,
        )
    else:
        assert client.post("/api/conversations", json=launch).status_code == 201
        response = client.post(
            f"/api/conversations/{identifier}/events", json=message, headers=headers
        )
    assert response.status_code == 412
    assert response.headers["X-OpenHands-Trajectory-Error"] == "capture-disabled"
    assert response.json()["detail"] == "Trajectory capture is disabled in Agent Server"
    assert not receiver.receipts


@pytest.mark.parametrize("disabled", [False, True])
def test_cloud_404_receipt_outcomes(pilot, monkeypatch, disabled):
    client, receiver, service = pilot
    receiver.ingress_status = 404
    receiver.ingress_disabled = disabled
    monkeypatch.setattr(trajectory_ingress, "_retry_delay", lambda *_: 0.1)
    route = f"/api/conversations/{service.stored.id}/events"

    def submit(reference):
        return client.post(
            route,
            json=user_message(reference, run=False),
            headers={"Idempotency-Key": str(reference)},
        )

    reference = uuid4()
    assert submit(reference).status_code == 200
    assert receiver.ingress_refused.wait(5)
    if disabled:

        def locally_settled():
            receipts = receipts_on_disk(service, reference)
            return len(receipts) == 2 and all(
                r["delivery"] == "local" and r.get("reason") == "capture-disabled"
                for r in receipts.values()
            )

        wait_for(locally_settled)
        assert submit(reference).status_code == 200
        assert submit(uuid4()).status_code == 200
        assert receiver.ingress_attempts == 1
        assert not receiver.receipts
    else:
        second = uuid4()
        assert submit(second).status_code == 200
        wait_for(lambda: receiver.ingress_attempts >= 3)
        pending = {}
        for key in (reference, second):
            entries = receipts_on_disk(service, key)
            assert len(entries) == 2
            assert all(entry["delivery"] == "pending" for entry in entries.values())
            pending[key] = [
                entries[phase]["receipt"]["body"] for phase in ("requested", "accepted")
            ]
        assert not receiver.receipts
        receiver.ingress_status = None
        wait_for(lambda: len(receiver.receipts.get(second.hex, [])) == 2)
        for key in (reference, second):
            assert receiver.receipts[key.hex] == pending[key]


@pytest.mark.asyncio
@pytest.mark.parametrize("fallback", ["405", "html", "unlabeled_html"])
async def test_legacy_admission_response_keeps_later_receipts_pending(
    tmp_path, monkeypatch, caplog, fallback
):
    outbox = trajectory_ingress.IngressOutbox(tmp_path, nullcontext)
    capture = uuid4().hex
    run = uuid4().hex
    receipt = trajectory_webhook.IngressReceipt(
        uuid4().hex, "agent_server_api", "input", False, "checksum"
    )
    outbox.admit(capture, run, "interactive")
    outbox.record(capture, receipt, "requested")
    outbox.record(capture, receipt, "accepted", event_id=str(UUID(receipt.reference)))
    pending = {
        path: path.read_bytes() for path in tmp_path.glob(".trajectory-ingress-*.json")
    }
    requests = []

    def handle(request):
        phase = json.loads(request.content).get("phase", "admitted")
        requests.append(phase)
        if len(requests) <= 4:
            assert phase == "admitted"
            assert all(path.read_bytes() == data for path, data in pending.items())
            headers = {"Retry-After": "75"} if len(requests) == 1 else {}
            if fallback == "405":
                return httpx.Response(405, headers=headers)
            if fallback == "html":
                headers["Content-Type"] = "Text/HTML; charset=utf-8"
                body = b" " * 256 + b"<title>old receiver</title>"
            else:
                body = b"\xef\xbb\xbf <!doctype html><html>old receiver</html>"
            return httpx.Response(200, content=body, headers=headers)
        if phase == "admitted":
            return httpx.Response(204, headers={"Content-Type": "text/html"})
        if phase == "requested":
            return httpx.Response(200, text="OK")
        return httpx.Response(200, json={"ok": True})

    delays = []
    retry_delay = trajectory_ingress._retry_delay

    def expedite(error, attempts):
        delays.append(retry_delay(error, attempts))
        return 0

    monkeypatch.setattr(
        trajectory_ingress.httpx,
        "AsyncClient",
        partial(httpx.AsyncClient, transport=httpx.MockTransport(handle)),
    )
    monkeypatch.setattr(trajectory_ingress, "_retry_delay", expedite)
    await asyncio.wait_for(
        outbox.publish(
            str(uuid4()), ("https://cloud.example/webhooks", {}), asyncio.Event()
        ),
        2,
    )
    assert requests == ["admitted"] * 5 + ["requested", "accepted"]
    assert delays[0] == 75
    assert 30 <= delays[1] <= 60
    assert all(60 <= delay <= 120 for delay in delays[2:])
    assert all(json.loads(path.read_bytes())["delivery"] == "sent" for path in pending)
    assert (
        sum("Cloud trajectory receipts pending" in item for item in caplog.messages)
        == 2
    )
    assert "old receiver" not in caplog.text


@pytest.mark.asyncio
async def test_compacted_acknowledgments_preserve_replay_and_pending_entries(
    tmp_path, monkeypatch
):
    outbox = trajectory_ingress.IngressOutbox(tmp_path, nullcontext)
    receipt = trajectory_webhook.IngressReceipt(
        uuid4().hex, "agent_server_api", "input", True, "checksum"
    )
    conflicting = replace(receipt, reference=uuid4().hex)
    capture = uuid4().hex
    event_id = str(UUID(receipt.reference))
    outbox.record(capture, receipt, "requested")
    outbox.record(capture, receipt, "accepted", event_id=event_id)
    outbox.record(capture, receipt, "completed", event_id=event_id)
    outbox.admit(capture, uuid4().hex, "interactive")
    outbox.admit(capture, uuid4().hex, "interactive")
    outbox.record(capture, conflicting, "requested")
    monkeypatch.setattr(trajectory_ingress, "_COMPACT_AFTER", 2)
    requests = []

    def handle(request):
        requests.append(json.loads(request.content))
        return httpx.Response(
            409 if request.url.path.endswith(conflicting.reference) else 204
        )

    transport = httpx.MockTransport(handle)
    monkeypatch.setattr(
        trajectory_ingress.httpx,
        "AsyncClient",
        partial(httpx.AsyncClient, transport=transport),
    )
    webhook = ("https://cloud.example/webhooks", {})
    identifier = str(uuid4())
    atomic_write = trajectory_ingress.atomic_write_text

    def fail_compaction(path, contents):
        if path.name.startswith(trajectory_ingress.SETTLED_INGRESS_PREFIX):
            raise OSError("compact checkpoint unavailable")
        atomic_write(path, contents)

    with monkeypatch.context() as patch:
        patch.setattr(trajectory_ingress, "atomic_write_text", fail_compaction)
        await outbox.publish(identifier, webhook, asyncio.Event())
    assert len(list(tmp_path.glob(".trajectory-ingress-*.json"))) == 6
    assert not list(tmp_path.glob(".trajectory-checkpoint-settled-ingress-*.json"))
    assert not trajectory_ingress.has_pending(tmp_path)
    (loose,) = tmp_path.glob(".trajectory-ingress-*-completed.json")
    loose_contents = loose.read_bytes()

    run = uuid4().hex
    outbox.admit(capture, run, "interactive")
    outbox._compact()
    assert len(list(tmp_path.glob(".trajectory-ingress-*.json"))) == 5
    assert not loose.exists()
    assert trajectory_ingress.has_pending(tmp_path)
    (first_pack,) = tmp_path.glob(".trajectory-checkpoint-settled-ingress-*.json")
    content = first_pack.read_bytes()
    loose.write_bytes(loose_contents)
    restored = trajectory_ingress.IngressOutbox(tmp_path, nullcontext)
    assert not restored.record(capture, receipt, "requested")
    with pytest.raises(Conflict):
        restored.record(capture, replace(receipt, run_requested=False), "requested")
    with pytest.raises(Conflict):
        restored.record(capture, conflicting, "requested")
    await restored.publish(identifier, webhook, asyncio.Event())
    restored.admit(capture, uuid4().hex, "interactive")
    await restored.publish(identifier, webhook, asyncio.Event())
    assert (
        len(list(tmp_path.glob(".trajectory-checkpoint-settled-ingress-*.json"))) == 2
    )
    assert first_pack.read_bytes() == content
    remaining = [
        json.loads(path.read_bytes())
        for path in tmp_path.glob(".trajectory-ingress-*.json")
    ]
    assert Counter(entry["receipt"]["phase"] for entry in remaining) == {
        "requested": 2,
        "accepted": 1,
        "admitted": 1,
    }
    high = max(entry["sequence"] for entry in remaining)
    for pack in tmp_path.glob(".trajectory-checkpoint-settled-ingress-*.json"):
        assert all(entry["sequence"] < high for entry in json.loads(pack.read_bytes()))

    replay = {**json.loads(loose_contents), "sequence": high + 1, "delivery": "pending"}
    loose.write_text(json.dumps(replay))
    restarted = trajectory_ingress.IngressOutbox(tmp_path, nullcontext)
    await restarted.publish(identifier, webhook, asyncio.Event())
    assert [request.get("phase") for request in requests] == [
        "requested",
        "accepted",
        "completed",
        None,
        None,
        "requested",
        None,
        None,
        "completed",
    ]
    assert requests[-1] == requests[2]
    assert not trajectory_ingress.has_pending(tmp_path)


@pytest.mark.parametrize("stream", ["ingress", "journal"])
@pytest.mark.parametrize("catalog_access", [False, True])
@pytest.mark.parametrize("status", [404, 503])
def test_recovers_interrupted_delivery_after_idle_eviction(
    pilot, stream, catalog_access, status, monkeypatch
):
    if not catalog_access:
        monkeypatch.setattr(
            conversation_service_module, "_CATALOG_TRAJECTORY_RETRY_SECONDS", 0.2
        )
    prolonged = ThreadEvent()
    if status == 404:

        def speed_up_retry(_error, failures):
            if failures >= 3:
                prolonged.set()
            return 0.05

        monkeypatch.setattr(trajectory_ingress, "_retry_delay", speed_up_retry)
        monkeypatch.setattr(trajectory_webhook, "_retry_delay", speed_up_retry)
        monkeypatch.setattr(trajectory_webhook, "_INTERVAL", 0.05)
    client, receiver, service = pilot
    identifier = service.stored.id
    assert isinstance(client.app, FastAPI)
    conversations = server_context_of(client.app).conversation_service
    assert conversations is not None
    assert client.portal is not None
    reference = uuid4()
    path = f"/api/conversations/{identifier}"
    if stream == "ingress":
        receiver.ingress_status = status
        refused = receiver.ingress_refused
    else:
        receiver.upload_status = status
        refused = receiver.upload_refused
    response = client.post(
        f"{path}/events",
        json=user_message(reference, run=False),
        headers={"Idempotency-Key": str(reference)},
    )
    assert response.status_code == 200
    assert refused.wait(5)
    if status == 404:
        assert prolonged.wait(5)
    assert not client.portal.call(service.is_idle_evictable)
    if stream == "journal":
        wait_for(lambda: len(receiver.receipts.get(reference.hex, [])) == 2)

    service._trajectory_keepalive_until = -1
    assert client.portal.call(service.is_idle_evictable)
    client.portal.call(conversations._evict_idle_conversations, 0)
    assert conversations._event_services == {}
    attempts_before = receiver.ingress_attempts
    if stream == "ingress":
        assert trajectory_ingress.has_pending(service.conversation_dir)
        receiver.stall_ingress = True
        receiver.ingress_status = None
    else:
        receiver.upload_status = None

    if catalog_access:
        for _ in range(3):
            assert client.get(path).status_code == 200
    if stream == "ingress":
        wait_for(lambda: receiver.ingress_attempts > attempts_before)
        assert not receiver.receipts
        receiver.stall_ingress = False
    wait_for(lambda: len(receiver.receipts.get(reference.hex, [])) == 2)
    capture = receipts_on_disk(service, reference)["requested"]["receipt"]["capture_id"]
    store = DirectoryStore(receiver.root / capture / "journal")
    wait_for(lambda: archive_through(store, str(identifier)) > 0)
    assert [receipt["phase"] for receipt in receiver.receipts[reference.hex]] == [
        "requested",
        "accepted",
    ]
    assert not receiver.run_finished.is_set()


@pytest.mark.parametrize("status", [401, 503])
@pytest.mark.parametrize("forwarded", [False, True])
def test_rest_accepts_and_runs_during_receipt_outage(
    pilot, status, forwarded, monkeypatch
):
    client, receiver, service = pilot
    reference = uuid4()
    key = "X-OpenHands-Trajectory-Ingress" if forwarded else "Idempotency-Key"
    headers = {key: str(reference)}
    route = f"/api/conversations/{service.stored.id}/events"
    message = user_message(reference, run=True)
    receiver.ingress_status = status
    monkeypatch.setattr(trajectory_ingress, "_retry_delay", lambda *_: 0.01)

    response = client.post(route, json=message, headers=headers)
    assert response.status_code == 200
    assert response.headers["X-OpenHands-Trajectory-Event-ID"] == str(reference)
    assert receiver.run_finished.wait(5)
    assert receiver.ingress_refused.wait(5)
    assert not receiver.receipts
    assert not receiver.admissions
    assert set(receipts_on_disk(service, reference)) == {
        "requested",
        "accepted",
        "completed",
    }

    assert client.post(route, json=message, headers=headers).status_code == 200
    assert (
        client.post(route, json={**message, "run": False}, headers=headers).status_code
        == 409
    )
    receiver.ingress_status = None
    phases = ["accepted"] if forwarded else ["requested", "accepted", "completed"]
    wait_for(lambda: len(receiver.receipts.get(reference.hex, [])) == len(phases))
    wait_for(lambda: sum(receiver.admissions.values()) == 1)
    assert [r["phase"] for r in receiver.receipts[reference.hex]] == phases
    assert all(r["forwarded"] is forwarded for r in receiver.receipts[reference.hex])
    state = client.portal.call(service.get_state)
    assert [e.id for e in state.events if isinstance(e, MessageEvent)] == [
        str(reference)
    ]


@pytest.mark.parametrize("forwarded", [False, True])
def test_launch_retries_initial_checkpoint_and_deduplicates(
    pilot, monkeypatch, tmp_path, forwarded
):
    client, receiver, _ = pilot
    identifier = uuid4()
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_IDS", str(identifier))
    headers = {"X-OpenHands-Trajectory-Ingress": str(identifier)} if forwarded else {}
    request = {
        "conversation_id": str(identifier),
        "agent": Agent(llm=LLM(model="gpt-4o")).model_dump(mode="json"),
        "workspace": LocalWorkspace(working_dir=str(tmp_path)).model_dump(),
        "initial_message": user_message(identifier, run=True),
        "autotitle": False,
    }

    def fail(_journal, _path):
        raise OSError("checkpoint unavailable")

    receiver.stall_ingress = True
    with monkeypatch.context() as fault:
        fault.setattr(Journal, "backup", fail)
        assert (
            client.post("/api/conversations", json=request, headers=headers).status_code
            == 503
        )
    response = client.post("/api/conversations", json=request, headers=headers)
    assert response.status_code == 200
    if forwarded:
        assert response.headers["X-OpenHands-Trajectory-Event-ID"] == str(identifier)
    assert receiver.run_finished.wait(5)
    assert not receiver.admissions
    service = server_context_of(client.app).conversation_service
    assert service is not None
    events = client.portal.call(service.get_event_service, identifier)
    assert events is not None
    client.portal.call(events.wait_for_run_completion)

    response = client.post("/api/conversations", json=request, headers=headers)
    assert response.status_code == 200
    if forwarded:
        assert response.headers["X-OpenHands-Trajectory-Event-ID"] == str(identifier)
    assert not receiver.receipts
    receiver.stall_ingress = False
    wait_for(lambda: sum(receiver.admissions.values()) == 1)
    if forwarded:
        assert not receiver.receipts
    else:
        wait_for(lambda: len(receiver.receipts.get(identifier.hex, [])) == 3)
    state = client.portal.call(events.get_state)
    assert [e.id for e in state.events if isinstance(e, MessageEvent)] == [
        str(identifier)
    ]


def test_direct_run_does_not_wait_for_receipts_or_admission(pilot):
    client, receiver, service = pilot
    receiver.stall_ingress = True
    response = client.post(f"/api/conversations/{service.stored.id}/run")
    assert response.status_code == 200
    assert receiver.run_finished.wait(5)
    assert not receiver.receipts
    assert not receiver.admissions
    receiver.stall_ingress = False
    assert receiver.admission_started.wait(5)
    [(reference, receipts)] = receiver.receipts.items()
    assert [r["phase"] for r in receipts] == ["requested", "accepted"]
    assert {r["run_id"] for r in receipts} == {reference}
    assert receiver.admissions[reference] == 1


async def reload_events(client: TestClient, events: EventService) -> EventService:
    app = client.app
    assert isinstance(app, FastAPI)
    service = server_context_of(app).conversation_service
    assert service is not None
    assert service._event_services is not None
    identifier = events.stored.id
    await service._event_services.pop(identifier).close()
    reloaded = await service.get_event_service(identifier)
    assert reloaded is not None
    return reloaded


@pytest.mark.parametrize(
    ("ended", "reload", "expected_status"),
    [(False, False, 200), (False, True, 409), (True, True, 200)],
)
def test_retry_after_dispatch_before_completed(
    pilot, monkeypatch, ended, reload, expected_status
):
    client, receiver, service = pilot
    reference = uuid4()
    headers = {"Idempotency-Key": str(reference)}
    route = f"/api/conversations/{service.stored.id}/events"
    original_record = trajectory_ingress.IngressOutbox.record
    original_run = LocalConversation._arun
    calls = []

    async def run(conversation):
        calls.append(conversation)
        if ended:
            await original_run(conversation)
        else:
            await asyncio.Event().wait()

    def lose_completed(outbox, capture_id, receipt, phase, **kwargs):
        if receipt.reference == reference.hex and phase == "completed":
            raise Unavailable("simulated failure before recording completed")
        return original_record(outbox, capture_id, receipt, phase, **kwargs)

    monkeypatch.setattr(LocalConversation, "_arun", run)
    message = user_message(reference, run=True)
    with monkeypatch.context() as fault:
        fault.setattr(trajectory_ingress.IngressOutbox, "record", lose_completed)
        assert client.post(route, json=message, headers=headers).status_code == 503
    assert service._input_run_path(str(reference)).read_text().startswith("attempt:")
    assert receiver.admission_started.wait(5)
    assert set(receipts_on_disk(service, reference)) == {"requested", "accepted"}
    if ended:
        client.portal.call(service.wait_for_run_completion)
    if reload:
        service = client.portal.call(reload_events, client, service)

    response = client.post(route, json=message, headers=headers)
    assert response.status_code == expected_status
    if expected_status == 200:
        assert response.headers["X-OpenHands-Trajectory-Event-ID"] == str(reference)
        wait_for(lambda: len(receiver.receipts.get(reference.hex, [])) == 3)
    else:
        assert response.json()["trajectory_run_unresolved"] is True
        assert f"POST /api/conversations/{service.stored.id}/run" in response.text
        assert set(receipts_on_disk(service, reference)) == {"requested", "accepted"}
    state = client.portal.call(service.get_state)
    assert sum(event.id == str(reference) for event in state.events) == 1
    assert len(calls) == sum(receiver.admissions.values()) == 1


@pytest.mark.parametrize(
    "mode",
    [
        "ready",
        "legacy_pending",
        "newer_input",
        "head_changed_before_start",
        "run_first",
        "run_first_unaccepted",
        "run_first_unaccepted_legacy_forwarded",
        "run_first_unaccepted_newer_input",
        "retry_first_unaccepted",
    ],
)
def test_same_key_retries_saved_input_before_admission(pilot, monkeypatch, mode):
    client, receiver, service = pilot
    reference = uuid4()
    route = f"/api/conversations/{service.stored.id}/events"
    run_route = f"/api/conversations/{service.stored.id}/run"
    message = user_message(reference, run=True)
    unaccepted = "unaccepted" in mode
    forwarded = mode.endswith("forwarded")
    newer_input = mode.endswith("newer_input")
    headers = {
        "X-OpenHands-Trajectory-Ingress" if forwarded else "Idempotency-Key": str(
            reference
        )
    }
    original_record = trajectory_ingress.IngressOutbox.record
    if unaccepted:
        prior = uuid4()
        assert (
            client.post(
                route,
                json=user_message(prior, run=True),
                headers={"Idempotency-Key": str(prior)},
            ).status_code
            == 200
        )
        client.portal.call(service.wait_for_run_completion)
        wait_for(lambda: sum(receiver.admissions.values()) == 1)
        receiver.run_finished.clear()

    async def lose_dispatch(*args):
        raise Unavailable("simulated failure before admission")

    def lose_acceptance(outbox, capture_id, receipt, phase, **kwargs):
        if receipt.reference == reference.hex and phase == "accepted":
            raise Unavailable("simulated failure before acceptance")
        return original_record(outbox, capture_id, receipt, phase, **kwargs)

    with monkeypatch.context() as fault:
        if unaccepted:
            fault.setattr(trajectory_ingress.IngressOutbox, "record", lose_acceptance)
        else:
            fault.setattr(service, "_dispatch_trajectory_input", lose_dispatch)
        assert client.post(route, json=message, headers=headers).status_code == 503
    assert service._input_run_path(str(reference)).read_text() == "ready"
    if unaccepted:
        assert set(receipts_on_disk(service, reference)) == {"requested"}
    if forwarded:
        service._input_run_path(str(reference)).unlink()
        requested_path = (
            service.conversation_dir
            / f".trajectory-ingress-{reference.hex}-requested.json"
        )
        requested = json.loads(requested_path.read_text())
        assert requested.pop("acceptance_local") is False
        requested_path.write_text(json.dumps(requested))
    if mode == "legacy_pending":
        service._input_run_path(str(reference)).write_text("pending")
    service = client.portal.call(reload_events, client, service)
    if newer_input:
        other = uuid4()
        assert (
            client.post(
                route,
                json=user_message(other, run=False),
                headers={"Idempotency-Key": str(other)},
            ).status_code
            == 200
        )
    if mode.startswith("run_first"):
        assert sum(receiver.admissions.values()) == int(unaccepted)
        assert client.post(run_route).status_code == 200
        client.portal.call(service.wait_for_run_completion)
        if forwarded or newer_input:
            assert set(receipts_on_disk(service, reference)) == {"requested"}
        else:
            wait_for(lambda: len(receiver.receipts.get(reference.hex, [])) == 3)
    if mode == "head_changed_before_start":
        conversation = service.get_conversation()
        capture = conversation._trajectory
        assert capture is not None
        admit = capture.admit

        def append_before_start(run_id=None):
            conversation.send_message("a different input")
            return admit(run_id)

        monkeypatch.setattr(capture, "admit", append_before_start)
    conflicts = newer_input or mode == "head_changed_before_start"
    with ThreadPoolExecutor(max_workers=4) as executor:
        responses = [
            executor.submit(client.post, route, json=message, headers=headers)
            for _ in range(4)
        ]
    assert {response.result().status_code for response in responses} == (
        {409} if conflicts else {200}
    )
    state = client.portal.call(service.get_state)
    assert sum(event.id == str(reference) for event in state.events) == 1
    if conflicts:
        assert receiver.run_finished.is_set() is unaccepted
        if mode == "newer_input":
            assert not receiver.admissions
        elif unaccepted:
            assert sum(receiver.admissions.values()) == 2
        assert set(receipts_on_disk(service, reference)) == {"requested", "accepted"}
    else:
        assert receiver.run_finished.wait(5)
        wait_for(
            lambda: (
                len(receiver.receipts.get(reference.hex, [])) == (2 if forwarded else 3)
            )
        )
        assert [receipt["phase"] for receipt in receiver.receipts[reference.hex]] == (
            ["accepted", "completed"]
            if forwarded
            else ["requested", "accepted", "completed"]
        )
        assert sum(receiver.admissions.values()) == 1 + int(unaccepted)


@pytest.mark.parametrize("launch", [False, True])
def test_forwarded_run_restores_the_original_acceptance_destination(
    pilot, monkeypatch, tmp_path, launch
):
    client, receiver, service = pilot
    reference = uuid4()
    conversation_id = reference if launch else service.stored.id
    route = f"/api/conversations/{conversation_id}"
    headers = {"X-OpenHands-Trajectory-Ingress": str(reference)}
    original_record = trajectory_ingress.IngressOutbox.record

    def lose_acceptance(outbox, capture_id, receipt, phase, **kwargs):
        if receipt.reference == reference.hex and phase == "accepted":
            raise Unavailable("simulated failure before acceptance")
        return original_record(outbox, capture_id, receipt, phase, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(trajectory_ingress.IngressOutbox, "record", lose_acceptance)
        if launch:
            fault.setenv("OPENHANDS_TRAJECTORY_SHADOW_IDS", str(conversation_id))
            response = client.post(
                "/api/conversations",
                headers=headers,
                json={
                    "conversation_id": str(conversation_id),
                    "agent": Agent(llm=LLM(model="gpt-4o")).model_dump(mode="json"),
                    "workspace": LocalWorkspace(working_dir=str(tmp_path)).model_dump(),
                    "initial_message": user_message(reference, run=True),
                    "autotitle": False,
                },
            )
        else:
            response = client.post(
                f"{route}/events",
                json=user_message(reference, run=True),
                headers=headers,
            )
        assert response.status_code == 503

    if launch:
        monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_IDS", str(conversation_id))
        conversations = server_context_of(client.app).conversation_service
        assert conversations is not None
        service = client.portal.call(conversations.get_event_service, conversation_id)
        assert service is not None
    requested = receipts_on_disk(service, reference)
    assert set(requested) == {"requested"}
    assert requested["requested"]["delivery"] == "local"
    assert requested["requested"]["acceptance_local"] is launch
    assert "acceptance_local" not in requested["requested"]["receipt"]["body"]
    service = client.portal.call(reload_events, client, service)
    assert client.post(f"{route}/run").status_code == 200
    client.portal.call(service.wait_for_run_completion)
    wait_for(lambda: sum(receiver.admissions.values()) == 1)

    phases = ["requested", "accepted", "completed"]
    if launch:
        assert not receiver.receipts.get(reference.hex)
    else:
        wait_for(lambda: len(receiver.receipts.get(reference.hex, [])) == 2)
        assert [
            receipt["phase"] for receipt in receiver.receipts[reference.hex]
        ] == phases[1:]
        assert all(
            "acceptance_local" not in receipt
            for receipt in receiver.receipts[reference.hex]
        )
    saved = receipts_on_disk(service, reference)
    assert [saved[phase]["sequence"] for phase in phases] == sorted(
        entry["sequence"] for entry in saved.values()
    )
    for phase in phases[1:]:
        assert saved[phase]["delivery"] in (
            {"local"} if launch else {"pending", "sent"}
        )
        assert "acceptance_local" not in saved[phase]
    state = client.portal.call(service.get_state)
    assert sum(event.id == str(reference) for event in state.events) == 1


def test_forwarded_request_cannot_change_acceptance_destination(pilot):
    _, _, service = pilot
    outbox = service._trajectory_ingress
    capture = service.get_conversation()._trajectory
    assert outbox is not None and capture is not None
    receipt = trajectory_ingress.IngressReceipt(
        reference=uuid4().hex,
        kind="input",
        channel="agent_server_api",
        input_sha256="0" * 64,
        run_requested=True,
        forwarded=True,
    )
    assert outbox.record(capture.capture_id, receipt, "requested", local=True)
    with pytest.raises(Conflict):
        outbox.record(capture.capture_id, receipt, "requested")


def test_explicit_run_does_not_bind_an_unrelated_input_with_the_same_id(
    pilot, monkeypatch
):
    client, receiver, service = pilot
    conversation = service.get_conversation()
    reference = uuid4()
    route = f"/api/conversations/{service.stored.id}"
    message = user_message(reference, run=True)
    headers = {"Idempotency-Key": str(reference)}
    client.portal.call(
        service.run_state_op,
        partial(conversation.send_message, message_event_id=str(reference)),
        Message.model_validate(message),
    )

    def lose_input(*args):
        raise Unavailable("simulated failure before saving the input")

    with monkeypatch.context() as fault:
        fault.setattr(service, "_save_trajectory_input", lose_input)
        assert (
            client.post(f"{route}/events", json=message, headers=headers).status_code
            == 503
        )
    service = client.portal.call(reload_events, client, service)
    assert client.post(f"{route}/run").status_code == 200
    client.portal.call(service.wait_for_run_completion)
    assert receiver.run_finished.is_set()
    assert set(receipts_on_disk(service, reference)) == {"requested"}
    response = client.post(f"{route}/events", json=message, headers=headers)
    assert response.status_code == 409
    assert response.json()["trajectory_run_unresolved"] is True
    assert "completed" not in receipts_on_disk(service, reference)


@pytest.mark.parametrize(
    "mode", ["local", "forwarded", "forwarded_legacy", "different_input", "retry"]
)
def test_explicit_run_reconciles_exact_crashed_input(pilot, monkeypatch, mode):
    client, receiver, service = pilot
    reference = uuid4()
    route = f"/api/conversations/{service.stored.id}"
    message = user_message(reference, run=True)
    headers = {
        (
            "X-OpenHands-Trajectory-Ingress"
            if mode.startswith("forwarded")
            else "Idempotency-Key"
        ): str(reference)
    }
    original_record = trajectory_ingress.IngressOutbox.record
    started = ThreadEvent()
    calls = []

    async def unfinished_run(conversation):
        calls.append(conversation)
        started.set()
        await asyncio.Event().wait()

    async def resolve_metadata(self):
        return None

    async def provider(self, messages, **kwargs):
        calls.append(messages)
        return _make_response()

    def lose_completed(outbox, capture_id, receipt, phase, **kwargs):
        if receipt.reference == reference.hex and phase == "completed":
            raise Unavailable("simulated failure before recording completed")
        return original_record(outbox, capture_id, receipt, phase, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(LocalConversation, "_arun", unfinished_run)
        fault.setattr(trajectory_ingress.IngressOutbox, "record", lose_completed)
        response = client.post(f"{route}/events", json=message, headers=headers)
        assert response.status_code == 503
        assert started.wait(5)
        service = client.portal.call(reload_events, client, service)

    monkeypatch.setattr(LLM, "aresolve_runtime_metadata", resolve_metadata)
    monkeypatch.setattr(LLM, "agenerate", provider)
    monkeypatch.setattr(LocalConversation, "_arun", _REAL_ARUN)
    receiver.reject_forwarded_completion = mode == "forwarded_legacy"
    response = client.post(f"{route}/events", json=message, headers=headers)
    assert response.status_code == 409
    assert response.json()["trajectory_run_unresolved"] is True
    assert "completed" not in receipts_on_disk(service, reference)
    assert len(calls) == 1

    if mode == "different_input":
        other = uuid4()
        assert (
            client.post(
                f"{route}/events",
                json=user_message(other, run=False),
                headers={"Idempotency-Key": str(other)},
            ).status_code
            == 200
        )
    with monkeypatch.context() as fault:
        if mode == "retry":
            fault.setattr(
                trajectory_ingress.IngressOutbox,
                "complete_resumed_input",
                lambda *_: False,
            )
        assert client.post(f"{route}/run").status_code == 200
        client.portal.call(service.wait_for_run_completion)

    if mode == "retry":
        assert "completed" not in receipts_on_disk(service, reference)
        service = client.portal.call(reload_events, client, service)
    elif mode == "forwarded":
        wait_for(lambda: len(receiver.receipts.get(reference.hex, [])) == 2)
        assert [r["phase"] for r in receiver.receipts[reference.hex]] == [
            "accepted",
            "completed",
        ]
        assert all(r["forwarded"] for r in receiver.receipts[reference.hex])
    elif mode == "forwarded_legacy":
        wait_for(
            lambda: (
                receipts_on_disk(service, reference)
                .get("completed", {})
                .get("delivery")
                == "local"
            )
        )
        assert [r["phase"] for r in receiver.receipts[reference.hex]] == ["accepted"]
    elif mode == "local":
        wait_for(lambda: len(receiver.receipts.get(reference.hex, [])) == 3)

    response = client.post(f"{route}/events", json=message, headers=headers)
    if mode == "different_input":
        assert response.status_code == 409
        assert "completed" not in receipts_on_disk(service, reference)
    else:
        assert response.status_code == 200
        assert response.headers["X-OpenHands-Trajectory-Event-ID"] == str(reference)
        assert "completed" in receipts_on_disk(service, reference)
    wait_for(lambda: len(receiver.admissions) == 2)
    state = client.portal.call(service.get_state)
    assert sum(event.id == str(reference) for event in state.events) == 1
    assert len(calls) == sum(receiver.admissions.values()) == 2


def test_same_key_waits_for_explicit_resume_outcome(pilot, monkeypatch):
    client, receiver, service = pilot
    reference = uuid4()
    route = f"/api/conversations/{service.stored.id}"
    message = user_message(reference, run=True)
    headers = {"Idempotency-Key": str(reference)}
    same_key_started = ThreadEvent()
    release_same_key = ThreadEvent()
    provider_started = ThreadEvent()
    release_provider = ThreadEvent()
    run = service._run

    async def lose_dispatch(*args):
        raise Unavailable("simulated failure before admission")

    async def hold_same_key(*args, **kwargs):
        if kwargs.get("recover_saved_input"):
            same_key_started.set()
            while not release_same_key.is_set():
                await asyncio.sleep(0.01)
        return await run(*args, **kwargs)

    async def resolve_metadata(self):
        return None

    async def provider(self, messages, **kwargs):
        provider_started.set()
        while not release_provider.is_set():
            await asyncio.sleep(0.01)
        return _make_response()

    with monkeypatch.context() as fault:
        fault.setattr(service, "_dispatch_trajectory_input", lose_dispatch)
        assert (
            client.post(f"{route}/events", json=message, headers=headers).status_code
            == 503
        )
    monkeypatch.setattr(service, "_run", hold_same_key)
    monkeypatch.setattr(LocalConversation, "_arun", _REAL_ARUN)
    monkeypatch.setattr(LLM, "aresolve_runtime_metadata", resolve_metadata)
    monkeypatch.setattr(LLM, "agenerate", provider)

    with ThreadPoolExecutor(max_workers=1) as executor:
        retry = executor.submit(
            client.post, f"{route}/events", json=message, headers=headers
        )
        try:
            assert same_key_started.wait(5)
            assert client.post(f"{route}/run").status_code == 200
            assert provider_started.wait(5)
            release_same_key.set()
            response = retry.result(timeout=5)
            assert response.status_code == 409
            assert response.json()["trajectory_run_unresolved"] is True
            response = client.post(f"{route}/events", json=message, headers=headers)
            assert response.status_code == 409
            assert response.json()["trajectory_run_unresolved"] is True
            assert "completed" not in receipts_on_disk(service, reference)
        finally:
            release_same_key.set()
            release_provider.set()
    client.portal.call(service.wait_for_run_completion)
    wait_for(lambda: len(receiver.receipts.get(reference.hex, [])) == 3)
    assert (
        client.post(f"{route}/events", json=message, headers=headers).status_code == 200
    )
    assert sum(receiver.admissions.values()) == 1


@pytest.mark.parametrize("marker", ["pending", "resolved"])
def test_legacy_dispatch_without_completed_is_unresolved(pilot, monkeypatch, marker):
    client, receiver, service = pilot
    reference = uuid4()
    headers = {"Idempotency-Key": str(reference)}
    route = f"/api/conversations/{service.stored.id}/events"
    message = user_message(reference, run=True)

    assert client.post(f"/api/conversations/{service.stored.id}/run").status_code == 200
    client.portal.call(service.wait_for_run_completion)
    receiver.run_finished.clear()

    async def lose_dispatch(*args):
        raise Unavailable("simulated failure before dispatch")

    with monkeypatch.context() as fault:
        fault.setattr(service, "_dispatch_trajectory_input", lose_dispatch)
        assert client.post(route, json=message, headers=headers).status_code == 503
    service._input_run_path(str(reference)).write_text(marker)

    response = client.post(route, json=message, headers=headers)
    assert response.status_code == 409
    assert "run disposition is unresolved" in response.text
    assert set(receipts_on_disk(service, reference)) == {"requested", "accepted"}
    assert not receiver.run_finished.is_set()


def test_completed_receipt_is_idempotent_after_reload(pilot):
    client, receiver, service = pilot
    reference = uuid4()
    headers = {"Idempotency-Key": str(reference)}
    route = f"/api/conversations/{service.stored.id}/events"
    message = user_message(reference, run=True)
    assert client.post(route, json=message, headers=headers).status_code == 200
    assert receiver.admission_started.wait(5)
    wait_for(lambda: len(receiver.receipts.get(reference.hex, [])) == 3)
    client.portal.call(service.wait_for_run_completion)
    service._input_run_path(str(reference)).unlink()
    client.portal.call(reload_events, client, service)

    assert client.post(route, json=message, headers=headers).status_code == 200
    assert sum(receiver.admissions.values()) == 1
    assert len(receiver.receipts[reference.hex]) == 3


def test_capacity_refusal_can_retry_saved_input(pilot, monkeypatch):
    client, receiver, service = pilot
    reference = uuid4()
    headers = {"Idempotency-Key": str(reference)}
    route = f"/api/conversations/{service.stored.id}/events"
    message = user_message(reference, run=True)

    async def refuse_capacity(*args, **kwargs):
        raise ConversationRunLimitExceeded()

    with monkeypatch.context() as fault:
        fault.setattr(service, "_run", refuse_capacity)
        assert client.post(route, json=message, headers=headers).status_code == 429
    assert service._input_run_path(str(reference)).read_text() == "capacity_refused"
    assert not receiver.run_finished.is_set()
    assert client.post(route, json=message, headers=headers).status_code == 200
    assert receiver.run_finished.wait(5)
    assert receiver.admission_started.wait(5)
    assert sum(receiver.admissions.values()) == 1


@pytest.mark.parametrize("wait_for_followup", [True, False])
def test_queued_input_waits_for_followup_dispatch(
    pilot, monkeypatch, wait_for_followup
):
    client, receiver, service = pilot
    reference = uuid4()
    route = f"/api/conversations/{service.stored.id}"
    wrapper = service._callback_wrapper
    assert wrapper is not None
    previous_tail = ThreadEvent()
    release_previous = ThreadEvent()
    original_wait = type(wrapper).wait_for_pending

    def wait_for_pending(callback_wrapper, timeout):
        if not previous_tail.is_set():
            previous_tail.set()
            assert release_previous.wait(5)
        return original_wait(callback_wrapper, timeout)

    monkeypatch.setattr(type(wrapper), "wait_for_pending", wait_for_pending)
    monkeypatch.setattr(
        event_service_module,
        "QUEUED_INPUT_DISPATCH_TIMEOUT_SECONDS",
        4 if wait_for_followup else 0.05,
    )
    assert client.post(f"{route}/run").status_code == 200
    assert previous_tail.wait(5)

    with ThreadPoolExecutor(max_workers=1) as executor:
        response = executor.submit(
            client.post,
            f"{route}/events",
            json=user_message(reference, run=True),
            headers={"Idempotency-Key": str(reference)},
        )
        try:
            wait_for(lambda: "accepted" in receipts_on_disk(service, reference))
            assert "completed" not in receipts_on_disk(service, reference)
            if wait_for_followup:
                assert not response.done()
            else:
                assert response.result(timeout=5).status_code == 503
        finally:
            release_previous.set()
        if wait_for_followup:
            assert response.result(timeout=5).status_code == 200
    wait_for(lambda: sum(receiver.admissions.values()) == 2)
    if not wait_for_followup:
        wait_for(
            lambda: (
                service._input_run_path(str(reference)).read_text().startswith("seen:")
            )
        )
        client.portal.call(service.wait_for_run_completion)
        client.portal.call(reload_events, client, service)
        response = client.post(
            f"{route}/events",
            json=user_message(reference, run=True),
            headers={"Idempotency-Key": str(reference)},
        )
        assert response.status_code == 200
        assert sum(receiver.admissions.values()) == 2


@pytest.mark.parametrize(
    "outcome",
    [
        "interrupt",
        "next_step",
        "after_timeout",
        "restart_before_explicit_run",
        "restart_before_new_key",
        "restart_with_legacy_context_marker",
    ],
)
def test_followup_requires_its_own_native_dispatch(pilot, monkeypatch, outcome):
    client, receiver, service = pilot
    route = f"/api/conversations/{service.stored.id}"
    first_provider = ThreadEvent()
    release_first = ThreadEvent()
    followup_provider = ThreadEvent()
    calls = []

    async def resolve_metadata(self):
        return None

    async def provider(self, messages, **kwargs):
        calls.append(
            [
                content.text
                for message in messages
                if message.role == "user"
                for content in message.content
            ]
        )
        if len(calls) == 1:
            first_provider.set()
            while not release_first.is_set():
                await asyncio.sleep(0.01)
        else:
            followup_provider.set()
        return _make_response()

    monkeypatch.setattr(LLM, "aresolve_runtime_metadata", resolve_metadata)
    monkeypatch.setattr(LLM, "agenerate", provider)
    monkeypatch.setattr(LocalConversation, "_arun", _REAL_ARUN)
    restarted = outcome.startswith("restart_")
    legacy_marker = outcome == "restart_with_legacy_context_marker"
    newer_run = outcome == "restart_before_new_key" or legacy_marker
    monkeypatch.setattr(
        event_service_module,
        "QUEUED_INPUT_DISPATCH_TIMEOUT_SECONDS",
        0.05 if outcome == "after_timeout" or restarted else 4,
    )

    first, followup, queued = uuid4(), uuid4(), uuid4()
    b_message = user_message(followup, run=True)
    b_message["content"][0]["text"] = "followup input"
    b_headers = {"Idempotency-Key": str(followup)}

    try:
        assert (
            client.post(
                f"{route}/events",
                json=user_message(first, run=True),
                headers={"Idempotency-Key": str(first)},
            ).status_code
            == 200
        )
        assert first_provider.wait(5)
        wait_for(lambda: receiver.admissions)
        run_id = next(iter(receiver.admissions))
        capture = service.get_conversation()._trajectory
        assert capture is not None
        journal, witness = capture.journal, capture.witness
        assert journal is not None and witness is not None
        marker_key = f"input_dispatch:{run_id}:{followup}"
        with ThreadPoolExecutor(max_workers=1) as executor:
            request = executor.submit(
                client.post, f"{route}/events", json=b_message, headers=b_headers
            )
            wait_for(lambda: "accepted" in receipts_on_disk(service, followup))
            assert "completed" not in receipts_on_disk(service, followup)
            assert calls == [["test input"]]
            if outcome == "interrupt":
                assert client.post(f"{route}/interrupt").status_code == 200
                assert request.result(timeout=5).status_code == 503
                service = client.portal.call(reload_events, client, service)
                response = client.post(
                    f"{route}/events", json=b_message, headers=b_headers
                )
                assert response.status_code == 503
                assert not followup_provider.is_set()
                assert "completed" not in receipts_on_disk(service, followup)
                assert journal.get_record(marker_key) is None
                return
            if outcome == "after_timeout" or restarted:
                assert request.result(timeout=5).status_code == 503
                if restarted:
                    service = client.portal.call(reload_events, client, service)
                if legacy_marker:
                    original_start = service._native_input_at_start

                    def admit_history(*args):
                        _, input_id = original_start(*args)
                        return -1, input_id

                    monkeypatch.setattr(
                        service, "_native_input_at_start", admit_history
                    )
                queued_message = user_message(queued, run=newer_run)
                queued_message["content"][0]["text"] = "newer input"
                response = client.post(
                    f"{route}/events",
                    json=queued_message,
                    headers={"Idempotency-Key": str(queued)},
                )
                assert response.status_code == 200
                phases = {
                    "requested",
                    "accepted",
                }
                if newer_run:
                    phases.add("completed")
                else:
                    assert calls == [["test input"]]
                assert set(receipts_on_disk(service, queued)) == phases
            if outcome == "restart_before_explicit_run":
                assert client.post(f"{route}/run").status_code == 200
            release_first.set()
            assert followup_provider.wait(5)
            if outcome == "next_step":
                assert request.result(timeout=5).status_code == 200

        client.portal.call(service.wait_for_run_completion)
        if restarted:
            assert journal.get_record(marker_key) is None
            wait_for(lambda: len(receiver.admissions) == 2)
            (run_id,) = receiver.admissions.keys() - {run_id}
            marker_key = f"input_dispatch:{run_id}:{followup}"
            assert "followup input" in calls[1] and "newer input" in calls[1]
            assert (journal.get_record(marker_key) is not None) is legacy_marker
            if legacy_marker:
                marker_path = service._input_run_path(str(followup))
                wait_for(lambda: marker_path.read_text() == f"seen:{run_id}")
                service = client.portal.call(reload_events, client, service)
            response = client.post(f"{route}/events", json=b_message, headers=b_headers)
            assert response.status_code == 409
            assert response.json()["trajectory_run_unresolved"] is True
            assert "completed" not in receipts_on_disk(service, followup)
            assert ("completed" in receipts_on_disk(service, queued)) is newer_run
            assert len(calls) == 2
            return
        marker = journal.get_record(marker_key)
        assert marker is not None
        assert marker.run_id == run_id and marker.data == {"event_id": str(followup)}
        assert witness.get_record(marker_key) is not None
        assert "followup input" in calls[1]
        if outcome == "after_timeout":
            assert "newer input" in calls[1]
            assert journal.get_record(f"input_dispatch:{run_id}:{queued}") is None
            wait_for(
                lambda: (
                    service._input_run_path(str(followup))
                    .read_text()
                    .startswith("seen:")
                )
            )
            assert "completed" not in receipts_on_disk(service, followup)
            service = client.portal.call(reload_events, client, service)
            response = client.post(f"{route}/events", json=b_message, headers=b_headers)
            assert response.status_code == 200
        wait_for(lambda: len(receiver.receipts.get(followup.hex, [])) == 3)
        assert len(calls) == 2
        assert sum(receiver.admissions.values()) == 1
    finally:
        release_first.set()


def test_explicit_interrupt_prevents_completed_receipt(pilot, monkeypatch):
    client, receiver, service = pilot
    reference = uuid4()
    identifier = service.stored.id
    route = f"/api/conversations/{identifier}/events"
    message = user_message(reference, run=True)
    headers = {"Idempotency-Key": str(reference)}
    save = service._save_trajectory_input

    def stop_after_saving(*args):
        result = save(*args)
        service._explicit_interrupt_generation += 1
        return result

    monkeypatch.setattr(service, "_save_trajectory_input", stop_after_saving)
    response = client.post(route, json=message, headers=headers)
    assert response.status_code == 503
    assert "run was not dispatched" in response.text
    monkeypatch.setattr(service, "_save_trajectory_input", save)

    response = client.post(route, json=message, headers=headers)
    assert response.status_code == 503
    assert "run was not dispatched" in response.text
    assert set(receipts_on_disk(service, reference)) == {"requested", "accepted"}
    assert not receiver.run_finished.is_set()
    assert not receiver.admissions


@pytest.mark.parametrize("permanent", [False, True])
def test_shadow_write_failure_records_gap_and_keeps_ingress_available(
    pilot, monkeypatch, permanent
):
    client, receiver, service = pilot
    capture = service.get_conversation()._trajectory
    assert capture is not None
    journal = capture.journal
    assert journal is not None
    insert = journal._insert_batch
    failed = False

    def fail_write(db, entries):
        nonlocal failed
        if permanent or not failed:
            failed = True
            raise OSError("shadow write unavailable")
        return insert(db, entries)

    monkeypatch.setattr(journal, "_insert_batch", fail_write)
    client.portal.call(asyncio.to_thread, capture.append, "audit", {"failure": True})
    assert capture.shadow_failed

    reference = uuid4()
    identifier = service.stored.id
    assert (
        client.post(
            f"/api/conversations/{identifier}/events",
            json=user_message(reference, run=False),
            headers={"Idempotency-Key": str(reference)},
        ).status_code
        == 200
    )
    assert set(receipts_on_disk(service, reference)) == {"requested", "accepted"}
    assert not receiver.run_finished.is_set()
    assert capture.shadow_failed is permanent
    gap = receipts_on_disk(service, UUID(capture.capture_id))["gap"]
    assert gap["delivery"] == "local"
    if not permanent:
        assert journal.contains(f"checkpoint_gap:{capture.capture_id}")
        assert journal.contains(f"event:{reference}")

    response = client.post(f"/api/conversations/{identifier}/run")
    assert response.status_code == 200
    assert receiver.run_finished.wait(5)
    wait_for(lambda: sum(receiver.admissions.values()) == 1)


@pytest.mark.parametrize("run", [False, True])
def test_retry_recovers_event_saved_before_conversation_state(pilot, run):
    client, receiver, service = pilot
    assert client.portal is not None
    conversation = service.get_conversation()
    identifier, reference = service.stored.id, uuid4()
    route = f"/api/conversations/{identifier}"
    assert client.post(f"{route}/run").status_code == 200
    assert receiver.run_finished.wait(5)
    client.portal.call(service.wait_for_run_completion)
    receiver.run_finished.clear()
    message = user_message(reference, run=run)

    def save_event_only() -> None:
        with conversation._state as state:
            saved = MessageEvent(
                id=str(reference),
                parent_id=state.leaf_event_id,
                source="user",
                llm_message=Message.model_validate(message),
            )
            state.events.append(saved)
            assert state.execution_status == ConversationExecutionStatus.FINISHED

    client.portal.call(service.run_state_op, save_event_only)
    headers = {"Idempotency-Key": str(reference)}
    for _ in range(2):
        response = client.post(f"{route}/events", json=message, headers=headers)
        assert response.status_code == 200
        assert response.headers["X-OpenHands-Trajectory-Event-ID"] == str(reference)
    if run:
        assert receiver.run_finished.wait(5)
        client.portal.call(service.wait_for_run_completion)
    state = client.portal.call(service.get_state)
    assert state.leaf_event_id == state.last_user_message_id == str(reference)
    assert sum(event.id == str(reference) for event in state.events) == 1
    assert receiver.run_finished.is_set() is run
    phases = (
        {"requested", "accepted", "completed"} if run else {"requested", "accepted"}
    )
    assert set(receipts_on_disk(service, reference)) == phases


def test_reloaded_stop_prevents_later_retry_from_dispatching(pilot, monkeypatch):
    client, receiver, service = pilot
    reference = uuid4()
    route = f"/api/conversations/{service.stored.id}"
    message = user_message(reference, run=True)
    headers = {"Idempotency-Key": str(reference)}

    def lose_request(*args):
        raise Unavailable("simulated disconnect after acceptance")

    with monkeypatch.context() as fault:
        fault.setattr(service, "_claim_input_run", lose_request)
        assert (
            client.post(f"{route}/events", json=message, headers=headers).status_code
            == 503
        )
    assert client.post(f"{route}/pause").status_code == 200
    wait_for(
        lambda: receipts_on_disk(service, reference)["accepted"]["delivery"] == "sent"
    )
    service._trajectory_ingress = trajectory_ingress.IngressOutbox(
        service.conversation_dir, service._write_guard
    )
    service._explicit_interrupt_generation = 0

    response = client.post(f"{route}/events", json=message, headers=headers)
    assert response.status_code == 503
    assert "run was not dispatched" in response.text
    assert set(receipts_on_disk(service, reference)) == {"requested", "accepted"}
    assert not receiver.run_finished.is_set()
