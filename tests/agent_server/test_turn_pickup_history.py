import json
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from openhands.agent_server.dependencies import get_event_service
from openhands.agent_server.event_router import event_read_router
from openhands.agent_server.event_service import EventService
from openhands.agent_server.models import StoredConversation
from openhands.sdk.conversation.event_store import EventLog
from openhands.sdk.event import MessageEvent, TurnPickupEvent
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
        event_id = str(uuid4())
        pickup_id = uuid4().hex
        receipt = {
            "capture_id": pickup_id,
            "status": "pending",
            "reason": "legacy detail",
            "gate_ms": 50,
            "pickup_realtime_ns": 1,
            "ack_before_release": 1,
        }
        event = TurnPickupEvent(
            id=event_id,
            timestamp=user.timestamp,
            pickup_id=pickup_id,
            parent_id=user.id,
            message_ids=[user.id],
            pickup_realtime_ns=1,
            status="acknowledged",
            wait_ms=50,
            ack_before_release=1,
            receipt=receipt,
        )
        fs.write(
            f"events/turn-snapshots/00000-{event_id}.json",
            json.dumps(
                {
                    "id": event_id,
                    "kind": "TurnSnapshotEvent",
                    "timestamp": user.timestamp,
                    "source": "environment",
                    "parent_id": user.id,
                    "message_ids": [user.id],
                    "capture_id": pickup_id,
                    "capture": receipt,
                }
            ),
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
    reader = service._events_for_read()
    cached_view = reader.with_turn_pickups()
    cached_index = reader._pickup_view_cache
    assert cached_index is not None
    assert len(reader.with_turn_pickups()) == len(cached_view)
    assert reader._pickup_view_cache is cached_index
    late = TurnPickupEvent(
        parent_id=user.id,
        message_ids=[user.id],
        pickup_id=uuid4().hex,
        status="skipped",
    )
    events.record_turn_pickup(0, late)
    updated_view = reader.with_turn_pickups()
    assert reader._pickup_view_cache is not cached_index
    assert updated_view[updated_view.get_index(late.id)] == late
    (tmp_path / stored.id.hex / f"events/turn-pickups/00000-{late.id}.json").unlink()
    assert len(reader.with_turn_pickups()) == len(cached_view)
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
        assert response.json()["items"][0]["kind"] == "TurnPickupEvent"
        assert response.json()["items"][0]["receipt"] == event.receipt
        assert await service.get_event(event.id) == event
        assert await service.count_events() == 3
    assert len(service._events_for_read()) == 2
