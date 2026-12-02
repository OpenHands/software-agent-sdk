from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from openhands.agent_server.dependencies import get_event_service
from openhands.agent_server.event_router import event_read_router
from openhands.agent_server.event_service import EventService
from openhands.agent_server.models import StoredConversation
from openhands.sdk.conversation.event_store import EventLog
from openhands.sdk.event import MessageEvent, TurnPickupEvent, TurnSnapshotEvent
from openhands.sdk.io import LocalFileStore
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.workspace import LocalWorkspace


@pytest.mark.parametrize("legacy", [False, True])
async def test_http_history_search_paginates_pickup_metadata_after_reopen(
    tmp_path, legacy
):
    stored = StoredConversation(
        id=uuid4(),
        workspace=LocalWorkspace(working_dir=str(tmp_path)),
    )
    fs = LocalFileStore(str(tmp_path / stored.id.hex))
    events = EventLog(fs)
    user = MessageEvent(
        source="user",
        llm_message=Message(
            role="user",
            content=[TextContent(text="started")],
        ),
    )
    events.append(user)
    if legacy:
        event = TurnSnapshotEvent(
            capture_id=uuid4().hex,
            parent_id=user.id,
            message_ids=[user.id],
            capture={"status": "pending"},
        )
        fs.write(
            f"events/turn-snapshots/00000-{event.id}.json", event.model_dump_json()
        )
    else:
        event = TurnPickupEvent(
            pickup_id=uuid4().hex,
            parent_id=user.id,
            message_ids=[user.id],
            pickup_realtime_ns=1,
            status="acknowledged",
            wait_ms=50,
            ack_before_release=1,
            receipt={"label": "ready"},
        )
        events.record_turn_pickup(0, event)
    reply = MessageEvent(
        source="agent",
        llm_message=Message(
            role="assistant",
            content=[TextContent(text="done")],
        ),
        parent_id=user.id,
    )
    events.append(reply)
    app = FastAPI()
    app.include_router(event_read_router, prefix="/api")
    service = EventService.for_persisted_events(stored, tmp_path)
    app.dependency_overrides[get_event_service] = lambda: service
    path = f"/api/conversations/{stored.id}/events"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local"
    ) as client:
        response = await client.get(f"{path}/search", params={"limit": 1})
        assert response.status_code == 200
        assert [e["id"] for e in response.json()["items"]] == [user.id]
        response = await client.get(
            f"{path}/search",
            params={
                "page_id": response.json()["next_page_id"],
            },
        )
        assert [e["id"] for e in response.json()["items"]] == [event.id, reply.id]
        response = await client.get(
            f"{path}/search", params={"kind": type(event).__name__}
        )
        assert [e["message_ids"] for e in response.json()["items"]] == [[user.id]]
        assert await service.get_event(event.id) == event
        assert await service.count_events() == 3
    assert len(service._events_for_read()) == 2
