import asyncio
import json
from collections import Counter
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from threading import Event as ThreadEvent
from time import monotonic, sleep
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from openhands.agent_server.api import create_app
from openhands.agent_server.config import Config
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.event_service import EventService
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
from openhands.sdk.errors import Unavailable
from openhands.sdk.event.llm_convertible import MessageEvent
from openhands.sdk.observability.trajectory_journal import Journal


@dataclass
class Receiver:
    root: Path
    receipts: dict[str, list[dict]] = field(default_factory=dict)
    admissions: Counter = field(default_factory=Counter)
    admission_started: ThreadEvent = field(default_factory=ThreadEvent)
    ingress_refused: ThreadEvent = field(default_factory=ThreadEvent)
    ingress_status: int | None = None
    stall_ingress: bool = False
    run_finished: ThreadEvent = field(default_factory=ThreadEvent)

    async def route(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")
        _, _, conversation, capture, stream, *reference = parts
        if stream in {"ingress", "admissions"}:
            while self.stall_ingress:
                await asyncio.sleep(0.01)
            if self.ingress_status is not None:
                self.ingress_refused.set()
                return httpx.Response(self.ingress_status)
        if stream == "ingress":
            body = json.loads(request.content)
            self.receipts.setdefault(reference[0], []).append(body)
            return httpx.Response(204)
        if stream == "admissions":
            self.admission_started.set()
            self.admissions[reference[0]] += 1
            return httpx.Response(204)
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
    assert response.json()["detail"] == "Conversation trajectory ingress is unavailable"
    assert not receiver.receipts
    assert not receiver.admissions
    if route == "create":
        assert client.get(f"/api/conversations/{identifier}").status_code == 404
    else:
        state = client.portal.call(service.get_state)
        assert not any(isinstance(event, MessageEvent) for event in state.events)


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

    with monkeypatch.context() as fault:
        fault.setattr(Journal, "backup", fail)
        assert (
            client.post("/api/conversations", json=request, headers=headers).status_code
            == 503
        )
    receiver.stall_ingress = True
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


def test_ambiguous_dispatch_keeps_accepted_input_visible_without_rearming(
    pilot, monkeypatch
):
    client, receiver, service = pilot
    reference = uuid4()
    headers = {"Idempotency-Key": str(reference)}
    route = f"/api/conversations/{service.stored.id}/events"
    original_run = EventService._run_message

    async def lose_disposition(event_service, generation, slot, **kwargs):
        await original_run(event_service, generation, slot, **kwargs)
        raise Unavailable("simulated failure before recording run disposition")

    monkeypatch.setattr(EventService, "_run_message", lose_disposition)
    message = user_message(reference, run=True)
    assert client.post(route, json=message, headers=headers).status_code == 503
    assert receiver.admission_started.wait(5)
    client.portal.call(service.wait_for_run_completion)

    monkeypatch.setattr(EventService, "_run_message", original_run)
    response = client.post(route, json=message, headers=headers)
    assert response.status_code == 503
    assert "run disposition is unresolved" in response.text
    wait_for(lambda: len(receiver.receipts.get(reference.hex, [])) == 2)
    assert {r["phase"] for r in receiver.receipts[reference.hex]} == {
        "requested",
        "accepted",
    }
    assert sum(receiver.admissions.values()) == 1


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

    async def lose_request(*args):
        raise Unavailable("simulated disconnect after acceptance")

    with monkeypatch.context() as fault:
        fault.setattr(service, "_dispatch_trajectory_input", lose_request)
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
