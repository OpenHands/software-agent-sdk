"""Metadata writes remain responsive, ordered and owned until completion."""

import asyncio
import json
import threading
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from pydantic import SecretStr

from openhands.agent_server import (
    conversation_lease as lease_module,
    conversation_service as conversation_module,
    event_service as module,
)
from openhands.agent_server.conversation_lease import (
    ConversationLease,
    ConversationOwnershipLostError,
)
from openhands.agent_server.conversation_service import (
    AutoTitleSubscriber,
    ConversationService,
)
from openhands.agent_server.event_service import EventService
from openhands.agent_server.exceptions import ServiceInactive
from openhands.agent_server.models import (
    StartConversationRequest,
    StoredConversation,
    UpdateConversationRequest,
)
from openhands.agent_server.server_details_router import server_details_router
from openhands.sdk import LLM, Agent, Message, TextContent
from openhands.sdk.credential import HttpVersionedCredentialBinding
from openhands.sdk.event import MessageEvent
from openhands.sdk.secret import StaticSecret
from openhands.sdk.workspace import LocalWorkspace
from tests.agent_server.stress.conftest import (
    conversation_service as conversation_service,
)


CreateService = Callable[[bool], Awaitable[EventService]]


@pytest_asyncio.fixture
async def create_service(tmp_path: Path) -> AsyncIterator[CreateService]:
    services: list[EventService] = []

    async def create(with_lease: bool) -> EventService:
        workspace = tmp_path / uuid4().hex
        workspace.mkdir()
        service = EventService(
            stored=StoredConversation(
                id=uuid4(),
                title="before",
                workspace=LocalWorkspace(working_dir=str(workspace)),
            ),
            agent=Agent(llm=LLM(model="gpt-4o", usage_id="metadata-test"), tools=[]),
            conversations_dir=tmp_path / "conversations",
        )
        services.append(service)
        if with_lease:
            await service.start()
        else:
            service.conversation_dir.mkdir(parents=True)
        await service.save_meta()
        return service

    yield create
    for service in services:
        await service.close()


def block_meta_write(
    monkeypatch: pytest.MonkeyPatch,
    title: str,
    error: OSError | None = None,
) -> tuple[threading.Event, threading.Event, threading.Event, list[str]]:
    entered = threading.Event()
    release = threading.Event()
    second_entered = threading.Event()
    written: list[str] = []
    original = module.atomic_write_text

    def write(path: Path, data: str) -> None:
        if path.name != "meta.json":
            original(path, data)
            return
        value = json.loads(data)["title"]
        if value == "second":
            second_entered.set()
        if value == title:
            entered.set()
            if not release.wait(5):
                raise TimeoutError("metadata test write was not released")
            if error is not None:
                raise error
        original(path, data)
        written.append(value)

    monkeypatch.setattr(module, "atomic_write_text", write)
    return entered, release, second_entered, written


@pytest.mark.asyncio
@pytest.mark.parametrize("with_lease", [False, True])
async def test_health_completes_while_metadata_write_waits(
    create_service: CreateService,
    monkeypatch: pytest.MonkeyPatch,
    with_lease: bool,
) -> None:
    service = await create_service(with_lease)
    entered, release, _, _ = block_meta_write(monkeypatch, "after")
    health_done = threading.Event()
    observed: list[bool] = []

    def observe() -> None:
        if entered.wait(5):
            observed.append(health_done.wait(0.3))
        release.set()

    watcher = threading.Thread(target=observe, daemon=True)
    watcher.start()
    app = FastAPI()
    app.include_router(server_details_router)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:

            async def health() -> None:
                assert await asyncio.to_thread(entered.wait, 5)
                response = await client.get("/health")
                assert response.status_code == 200
                health_done.set()

            await asyncio.gather(
                health(),
                service.save_meta(service.stored.model_copy(update={"title": "after"})),
            )
    finally:
        release.set()
        await asyncio.to_thread(watcher.join, 5)
    assert observed == [True]
    assert (
        json.loads((service.conversation_dir / "meta.json").read_text())["title"]
        == service.stored.title
        == "after"
    )


@pytest.mark.asyncio
async def test_repeated_cancellation_does_not_release_write_order(
    create_service: CreateService, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = await create_service(False)
    entered, release, second_entered, written = block_meta_write(monkeypatch, "first")
    first = asyncio.create_task(
        service.save_meta(service.stored.model_copy(update={"title": "first"}))
    )
    second = None
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        first.cancel()
        await asyncio.sleep(0)
        first.cancel()
        await asyncio.sleep(0)
        second = asyncio.create_task(
            service.save_meta(service.stored.model_copy(update={"title": "second"}))
        )
        assert not await asyncio.to_thread(second_entered.wait, 0.15)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await first
        await second
    finally:
        release.set()
        await asyncio.gather(
            first, *([second] if second else []), return_exceptions=True
        )
    assert written == ["first", "second"]
    assert (
        json.loads((service.conversation_dir / "meta.json").read_text())["title"]
        == service.stored.title
        == "second"
    )


@pytest.mark.asyncio
async def test_cancelled_write_failure_is_reported_without_adopting_metadata(
    create_service: CreateService, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = await create_service(False)
    previous = service.stored
    entered, release, _, _ = block_meta_write(
        monkeypatch, "failed", OSError("metadata disk failure")
    )
    saving = asyncio.create_task(
        service.save_meta(previous.model_copy(update={"title": "failed"}))
    )
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        saving.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(OSError, match="metadata disk failure"):
            await saving
    finally:
        release.set()
        await asyncio.gather(saving, return_exceptions=True)
    assert service.stored is previous
    assert (
        json.loads((service.conversation_dir / "meta.json").read_text())["title"]
        == "before"
    )


@pytest.mark.asyncio
async def test_close_waits_for_dispatched_write_before_releasing_lease(
    create_service: CreateService, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = await create_service(True)
    entered, release, _, written = block_meta_write(monkeypatch, "after")
    saving = asyncio.create_task(
        service.save_meta(service.stored.model_copy(update={"title": "after"}))
    )
    closing = None
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        saving.cancel()
        await asyncio.sleep(0)
        closing = asyncio.create_task(service.close())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert not closing.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await saving
        await closing
    finally:
        release.set()
        await asyncio.gather(
            saving, *([closing] if closing else []), return_exceptions=True
        )
    assert written == ["after"]
    contender = ConversationLease(
        conversation_dir=service.conversation_dir,
        owner_instance_id="next-owner",
    )
    claim = await asyncio.to_thread(contender.claim)
    assert claim.generation >= 1
    await asyncio.to_thread(contender.release, claim.generation)
    with pytest.raises(ServiceInactive):
        await service.save_meta()


@pytest.mark.asyncio
async def test_stale_lease_write_preserves_disk_and_visible_metadata(
    create_service: CreateService, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = await create_service(True)
    previous = service.stored
    now = lease_module.time.time()
    monkeypatch.setattr(lease_module.time, "time", lambda: now + 100)
    contender = ConversationLease(
        conversation_dir=service.conversation_dir, owner_instance_id="new-owner"
    )
    claim = await asyncio.to_thread(contender.claim)
    try:
        with pytest.raises(ConversationOwnershipLostError):
            await service.save_meta(previous.model_copy(update={"title": "stale"}))
        assert service.stored is previous
        assert (
            json.loads((service.conversation_dir / "meta.json").read_text())["title"]
            == "before"
        )
    finally:
        await asyncio.to_thread(contender.release, claim.generation)


@pytest.mark.asyncio
async def test_credential_scrub_precedes_later_metadata_snapshot(
    create_service: CreateService, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = await create_service(False)
    await service.save_meta(
        service.stored.model_copy(
            update={
                "secrets": {
                    "test-token": StaticSecret(value=SecretStr("synthetic-token"))
                }
            }
        )
    )
    entered, release, _, _ = block_meta_write(monkeypatch, "before")
    binding = HttpVersionedCredentialBinding("http://unused.test/credential", {})
    scrubbing = asyncio.create_task(
        service._scrub_persisted_credentials({"test-token": binding})
    )
    saving = None
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        saving = asyncio.create_task(service.save_meta())
        release.set()
        await asyncio.gather(scrubbing, saving)
    finally:
        release.set()
        await asyncio.gather(
            scrubbing, *([saving] if saving else []), return_exceptions=True
        )
    persisted = StoredConversation.model_validate_json(
        (service.conversation_dir / "meta.json").read_text()
    )
    assert "test-token" not in persisted.secrets
    assert "test-token" in persisted.required_runtime_credential_bindings


@pytest.mark.asyncio
async def test_concurrent_metadata_field_updates_preserve_each_other(
    conversation_service: ConversationService,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conversation_service.enable_browser = False
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    info, _ = await conversation_service.start_conversation(
        StartConversationRequest(
            agent=Agent(llm=LLM(model="gpt-4o", usage_id="metadata-test"), tools=[]),
            workspace=LocalWorkspace(working_dir=str(workspace)),
            autotitle=False,
        )
    )
    service = await conversation_service.get_event_service(info.id)
    assert service is not None
    await service.save_meta(service.stored.model_copy(update={"title": "before"}))
    entered, release, _, _ = block_meta_write(monkeypatch, "first")
    native_save = service.save_meta
    second_submitted = asyncio.Event()
    submissions = 0

    async def save(
        value: (
            StoredConversation
            | Callable[[StoredConversation], StoredConversation]
            | None
        ) = None,
    ) -> None:
        nonlocal submissions
        submissions += 1
        if submissions == 2:
            second_submitted.set()
        await native_save(value)

    monkeypatch.setattr(service, "save_meta", save)
    first = asyncio.create_task(
        conversation_service.update_conversation(
            info.id, UpdateConversationRequest(title="first")
        )
    )
    second = None
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        second = asyncio.create_task(
            conversation_service.update_conversation(
                info.id, UpdateConversationRequest(tags={"phase": "second"})
            )
        )
        await asyncio.wait_for(second_submitted.wait(), 5)
        release.set()
        assert await first
        assert await second
    finally:
        release.set()
        await asyncio.gather(
            first, *([second] if second else []), return_exceptions=True
        )
    persisted = StoredConversation.model_validate_json(
        (service.conversation_dir / "meta.json").read_text()
    )
    assert persisted.title == service.stored.title == "first"
    assert persisted.tags == service.stored.tags == {"phase": "second"}


@pytest.mark.asyncio
async def test_queued_auto_title_preserves_a_manual_title(
    create_service: CreateService, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = await create_service(False)
    await service.save_meta(service.stored.model_copy(update={"title": None}))
    entered, release, _, written = block_meta_write(monkeypatch, "manual")
    saving = asyncio.create_task(
        service.save_meta(service.stored.model_copy(update={"title": "manual"}))
    )
    native_save = service.save_meta
    queued = asyncio.Event()
    completed = asyncio.Event()

    async def save(value: Callable[[StoredConversation], StoredConversation]) -> None:
        queued.set()
        try:
            await native_save(value)
        finally:
            completed.set()

    monkeypatch.setattr(service, "save_meta", save)
    monkeypatch.setattr(
        conversation_module, "generate_title_from_message", lambda *a, **kw: "automatic"
    )
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        await AutoTitleSubscriber(service=service)(
            MessageEvent(
                source="user",
                llm_message=Message(
                    role="user", content=[TextContent(text="Start the task")]
                ),
            )
        )
        await asyncio.wait_for(queued.wait(), 5)
        release.set()
        await saving
        await asyncio.wait_for(completed.wait(), 5)
    finally:
        release.set()
        await asyncio.gather(saving, return_exceptions=True)
    assert written == ["manual"]
    assert (
        json.loads((service.conversation_dir / "meta.json").read_text())["title"]
        == service.stored.title
        == "manual"
    )
