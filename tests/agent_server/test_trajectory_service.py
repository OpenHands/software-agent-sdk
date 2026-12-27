"""Trajectory capture and upload as the agent-server runs them."""

import asyncio
import json
import time
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from pydantic import SecretStr

from openhands.agent_server import trajectory_upload
from openhands.agent_server.config import WebhookSpec
from openhands.agent_server.conversation_service import (
    SERVER_SHUTDOWN_WS_CLOSE,
    ConversationService,
)
from openhands.agent_server.event_service import EventService
from openhands.agent_server.pub_sub import Subscriber
from openhands.agent_server.trajectory_upload import (
    CLOUD_URL_ENV,
    TrajectoryUploader,
)
from openhands.sdk.event import Event
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.testing import TestLLM
from openhands.sdk.trajectory import capture as trajectory_capture
from openhands.sdk.trajectory.journal import SPOOL_ENV, JournalWriter
from tests.agent_server.stress.scripts import start_conversation_with_test_llm
from tests.agent_server.trajectory_receiver import Receiver
from tests.sdk.trajectory.support import (
    journals,
    kinds,
    rows,
    started_journal,
)


@pytest.fixture
def spool(tmp_path, monkeypatch):
    path = tmp_path / "spool"
    monkeypatch.setenv(SPOOL_ENV, str(path))
    monkeypatch.delenv(CLOUD_URL_ENV, raising=False)
    return path


@pytest.fixture
def workspace(tmp_path) -> Path:
    path = tmp_path / "workspace"
    path.mkdir()
    return path


def service(tmp_path: Path) -> ConversationService:
    return ConversationService(conversations_dir=tmp_path / "conversations")


async def start(svc: ConversationService, workspace: Path, *texts: str) -> UUID:
    info = await start_conversation_with_test_llm(
        svc,
        parent_llm=TestLLM(
            usage_id="test-llm", model="openai/gpt-4o", api_key=SecretStr("unused")
        ),
        workspace_dir=str(workspace),
        usage_id="test-llm",
        initial_text=texts[0] if texts else None,
    )
    event_service = await svc.get_event_service(info.id)
    assert event_service is not None
    for text in texts[1:]:
        await event_service.send_message(
            Message(role="user", content=[TextContent(text=text)]), run=False
        )
    return info.id


async def test_service_runs_the_uploader_and_delivers_on_close(
    tmp_path, spool, workspace, monkeypatch
):
    receiver = Receiver()
    monkeypatch.setenv(CLOUD_URL_ENV, "http://cloud.test/api/v1/webhooks")
    start_uploader = TrajectoryUploader.start
    monkeypatch.setattr(
        TrajectoryUploader,
        "start",
        staticmethod(
            lambda key, **kwargs: start_uploader(
                key, transport=receiver.transport, **kwargs
            )
        ),
    )

    async with service(tmp_path) as svc:
        conversation_id = await start(svc, workspace, "hello")
        journal = started_journal(spool, conversation_id)

    stored = receiver.captures[f"{conversation_id.hex}/{journal.stem}"]
    delivered = [json.loads(row) for row in stored.rows()]
    assert [row["seq"] for row in delivered] == list(range(1, len(delivered) + 1))
    assert delivered[-1]["kind"] == "capture_end"
    assert stored.acked_through == delivered[-1]["seq"]
    assert not journal.exists()


async def test_fork_records_a_fork_row_not_the_copied_history(
    tmp_path, spool, workspace
):
    async with service(tmp_path) as svc:
        source_id = await start(svc, workspace, "first", "second")
        fork_info = await svc.fork_conversation(source_id)
        assert fork_info is not None

    source_events = {
        row["data"]["event_id"]
        for journal in journals(spool, source_id)
        for row in rows(journal)
        if row["kind"] == "event"
    }
    fork_rows = [rows(journal) for journal in journals(spool, fork_info.id)]
    (fork_capture,) = [found for found in fork_rows if "fork" in kinds(found)]
    assert kinds(fork_capture) == ["capture_start", "fork", "capture_end"]
    assert fork_capture[1]["data"] == {
        "source_conversation_id": source_id.hex,
        "from_event_id": None,
    }
    assert all(found[-1]["kind"] == "capture_end" for found in fork_rows)
    assert source_events
    assert not source_events & {
        row["data"]["event_id"]
        for found in fork_rows
        for row in found
        if row["kind"] == "event"
    }


async def test_deleting_a_loaded_conversation_deletes_its_journals(
    tmp_path, spool, workspace
):
    async with service(tmp_path) as svc:
        conversation_id = await start(svc, workspace, "hello")
        started_journal(spool, conversation_id)
        assert await svc.delete_conversation(conversation_id)

    assert not (spool / conversation_id.hex).exists()


async def test_deleting_an_unloaded_conversation_opens_no_capture(
    tmp_path, spool, workspace, monkeypatch
):
    async with service(tmp_path) as svc:
        conversation_id = await start(svc, workspace, "hello")
    assert journals(spool, conversation_id)
    opened: list[str] = []

    class Spy(JournalWriter):
        def __init__(self, spool, conversation_hex, *args, **kwargs):
            opened.append(conversation_hex)
            super().__init__(spool, conversation_hex, *args, **kwargs)

    monkeypatch.setattr(trajectory_capture, "JournalWriter", Spy)
    async with service(tmp_path) as svc:
        assert await svc.delete_conversation(conversation_id)

    assert opened == []
    assert not (spool / conversation_id.hex).exists()


async def test_deleting_a_broken_conversation_deletes_its_journals(
    tmp_path, spool, workspace
):
    async with service(tmp_path) as svc:
        conversation_id = await start(svc, workspace, "hello")
    assert journals(spool, conversation_id)
    meta = tmp_path / "conversations" / conversation_id.hex / "meta.json"
    meta.write_text('{"truncated":')

    async with service(tmp_path) as svc:
        page = await svc.search_conversations()
        assert [item.id for item in page.broken_items] == [conversation_id]
        assert await svc.delete_conversation(conversation_id)

    assert not (spool / conversation_id.hex).exists()


async def test_service_uploads_with_its_webhook_credential(
    tmp_path, spool, monkeypatch
):
    receiver = Receiver()
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return await receiver.handle(request)

    monkeypatch.setenv(CLOUD_URL_ENV, "http://cloud.test/api/v1/webhooks")
    start_uploader = TrajectoryUploader.start
    monkeypatch.setattr(
        TrajectoryUploader,
        "start",
        staticmethod(
            lambda key, **kwargs: start_uploader(
                key, transport=httpx.MockTransport(handler), **kwargs
            )
        ),
    )
    svc = ConversationService(
        conversations_dir=tmp_path / "conversations",
        webhook_specs=[
            WebhookSpec(
                base_url="http://cloud.test/api/v1/webhooks",
                headers={"X-Callback-Key": "callback-key"},
            )
        ],
    )

    async with svc:
        opened = trajectory_capture.TrajectoryCapture.for_conversation(
            str(uuid4()), resumed=False
        )
        assert opened is not None
        opened.close()

    assert {request.method for request in seen} == {"GET", "POST"}
    for request in seen:
        assert request.headers["X-Callback-Key"] == "callback-key"
        assert "X-Session-API-Key" not in request.headers


@pytest.fixture
def cloud(spool, monkeypatch) -> Receiver:
    receiver = Receiver()
    monkeypatch.setenv(CLOUD_URL_ENV, "http://cloud.test/api/v1/webhooks")
    monkeypatch.setattr(trajectory_upload, "_SCAN_SECONDS", 3600)
    start_uploader = TrajectoryUploader.start
    monkeypatch.setattr(
        TrajectoryUploader,
        "start",
        staticmethod(
            lambda key, **kwargs: start_uploader(
                key, transport=receiver.transport, **kwargs
            )
        ),
    )
    return receiver


def delivered(cloud: Receiver, conversation_id: UUID, journal: Path) -> list[dict]:
    stored = cloud.captures[f"{conversation_id.hex}/{journal.stem}"]
    return [json.loads(row) for row in stored.rows()]


async def test_unload_closes_and_delivers_before_the_key_is_revoked(
    tmp_path, spool, workspace, cloud
):
    async with service(tmp_path) as svc:
        conversation_id = await start(svc, workspace, "hello")
        journal = started_journal(spool, conversation_id)

        assert await svc.unload_conversations(5) == (1, 0)

        rows_sent = delivered(cloud, conversation_id, journal)
        assert rows_sent[-1]["kind"] == "capture_end"
        assert [row["seq"] for row in rows_sent] == list(range(1, len(rows_sent) + 1))
        assert not journal.exists()
        cloud.faults.extend([httpx.Response(401)] * 50)

        reloaded = await svc.get_event_service(conversation_id)
        assert reloaded is not None and reloaded.is_open()


class _Socket(Subscriber[Event]):
    def __init__(self) -> None:
        self.closed: list[tuple[int, str]] = []

    async def __call__(self, event: Event) -> None:
        pass

    async def close_connection(self, code: int, reason: str) -> None:
        self.closed.append((code, reason))


async def test_unload_tells_clients_to_reconnect(tmp_path, spool, workspace, cloud):
    async with service(tmp_path) as svc:
        conversation_id = await start(svc, workspace, "hello")
        event_service = await svc.get_event_service(conversation_id)
        assert event_service is not None
        socket = _Socket()
        await event_service.subscribe_to_events(socket)

        assert await svc.unload_conversations(5) == (1, 0)

        assert socket.closed == [SERVER_SHUTDOWN_WS_CLOSE]


async def test_unload_retries_a_busy_receiver(tmp_path, spool, workspace, cloud):
    async with service(tmp_path) as svc:
        conversation_id = await start(svc, workspace, "hello")
        journal = started_journal(spool, conversation_id)
        cloud.faults.append(httpx.Response(503, headers={"Retry-After": "1"}))

        assert await svc.unload_conversations(5) == (1, 0)

        assert delivered(cloud, conversation_id, journal)[-1]["kind"] == "capture_end"


async def test_unload_counts_a_journal_cloud_rejected(
    tmp_path, spool, workspace, cloud
):
    async with service(tmp_path) as svc:
        await start(svc, workspace, "hello")
        cloud.faults.extend([httpx.Response(422, json={"detail": "bad"})] * 50)
        assert await svc.unload_conversations(2) == (1, 1)
        cloud.faults.clear()

        assert await svc.unload_conversations(2) == (0, 1)


async def test_a_slow_close_does_not_hold_back_other_uploads(
    tmp_path, spool, workspace, cloud, monkeypatch
):
    async with service(tmp_path) as svc:
        slow_id = await start(svc, workspace, "slow")
        fast_id = await start(svc, workspace, "fast")
        fast_journal = started_journal(spool, fast_id)
        release = asyncio.Event()
        close = EventService.close

        async def gated_close(self):
            if self.stored.id == slow_id:
                await release.wait()
            await close(self)

        monkeypatch.setattr(EventService, "close", gated_close)
        unload = asyncio.create_task(svc.unload_conversations(10))
        try:
            for _ in range(100):
                if f"{fast_id.hex}/{fast_journal.stem}" in cloud.captures:
                    break
                await asyncio.sleep(0.05)

            assert delivered(cloud, fast_id, fast_journal)[-1]["kind"] == "capture_end"
            assert not unload.done()
        finally:
            release.set()
        assert await unload == (2, 0)


async def test_loads_do_not_wait_for_unload_uploads(tmp_path, spool, workspace, cloud):
    async with service(tmp_path) as svc:
        conversation_id = await start(svc, workspace, "hello")
        cloud.hang = True
        unload = asyncio.create_task(svc.unload_conversations(3))
        await asyncio.sleep(0.5)

        started = time.monotonic()
        assert await svc.get_event_service(conversation_id) is not None
        assert time.monotonic() - started < 1
        unloaded, _ = await unload
        assert unloaded == 1


async def test_pending_counts_rows_written_after_the_last_upload(
    tmp_path, spool, workspace, cloud
):
    async with service(tmp_path) as svc:
        conversation_id = await start(svc, workspace, "hello")
        uploader = svc._trajectory_uploader
        assert uploader is not None
        assert await uploader.flush(5) == 0
        # flush(0) still starts an upload step; a held request keeps it from
        # acknowledging the new rows before the count is taken.
        cloud.hang = True
        journal = started_journal(spool, conversation_id)
        written = len(rows(journal))
        event_service = await svc.get_event_service(conversation_id)
        assert event_service is not None
        await event_service.send_message(
            Message(role="user", content=[TextContent(text="more")]), run=False
        )
        for _ in range(100):
            if len(rows(journal)) > written:
                break
            await asyncio.sleep(0.05)

        cloud.faults.extend([httpx.Response(503)] * 50)
        assert await uploader.flush(0) == 1


async def test_unload_with_nothing_loaded(tmp_path, spool, cloud):
    async with service(tmp_path) as svc:
        assert await svc.unload_conversations(1) == (0, 0)


async def test_delete_uploads_the_journal_before_deleting_it(
    tmp_path, spool, workspace, cloud
):
    async with service(tmp_path) as svc:
        conversation_id = await start(svc, workspace, "hello")
        journal = started_journal(spool, conversation_id)

        assert await svc.delete_conversation(conversation_id)

    assert delivered(cloud, conversation_id, journal)[-1]["kind"] == "capture_end"
    assert not journals(spool, conversation_id)
