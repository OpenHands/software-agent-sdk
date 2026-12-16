"""Tests for the inbox: every conversation's attention, with the ``inbox``
experimental feature on."""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI

from openhands.agent_server.api import add_domain_error_handler
from openhands.agent_server.config import Config
from openhands.agent_server.conversation_attention import (
    ConversationAttention,
    attention_of,
)
from openhands.agent_server.conversation_outcome import ConversationOutcomeSubscriber
from openhands.agent_server.conversation_router import conversation_router
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.dependencies import get_conversation_service
from openhands.agent_server.experimental_features_router import (
    experimental_features_router,
)
from openhands.agent_server.inbox_router import inbox_router
from openhands.agent_server.models import (
    StartConversationRequest,
    UpdateConversationRequest,
)
from openhands.agent_server.persistence import PersistedSettings, ServerStores
from openhands.sdk import LLM, Agent, Message, TextContent
from openhands.sdk.conversation.resolution import (
    ResolutionState,
    ResolutionVerdict,
    verdict_from_judgments,
)
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import ConversationStateUpdateEvent, MessageEvent
from openhands.sdk.workspace import LocalWorkspace
from tests.agent_server.conftest import install_test_context, update_test_context


pytestmark = pytest.mark.inbox_on

Status = ConversationExecutionStatus
Attention = ConversationAttention


# The attention rule


@pytest.mark.parametrize(
    ("status", "tags", "expected"),
    [
        (Status.RUNNING, {}, Attention.WORKING),
        (Status.WAITING_FOR_CONFIRMATION, {}, Attention.NEEDS_YOU),
        (Status.ERROR, {"resolved": "user"}, Attention.NEEDS_YOU),
        (Status.FINISHED, {}, Attention.IDLE),
        (Status.FINISHED, {"turn": "asking"}, Attention.ASKING),
        # A reloaded conversation is idle: its question is no longer on screen.
        (Status.IDLE, {"turn": "asking"}, Attention.IDLE),
        (Status.FINISHED, {"turn": "asking", "resolved": "auto"}, Attention.RESOLVED),
        (Status.RUNNING, {"resolved": "user"}, Attention.WORKING),
        # A tag value the server never writes counts as no tag.
        (Status.FINISHED, {"resolved": "yes", "turn": "maybe"}, Attention.IDLE),
    ],
)
def test_attention_comes_from_the_status_then_the_tags(status, tags, expected):
    assert attention_of(status, tags) == expected


# The routes, against a real ConversationService


@pytest.fixture
def stores(tmp_path, monkeypatch) -> ServerStores:
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / "persist"))
    return ServerStores.from_config(Config())


@pytest.fixture
async def service(tmp_path, stores) -> AsyncIterator[ConversationService]:
    async with ConversationService(
        conversations_dir=tmp_path / "conversations", stores=stores
    ) as service:
        yield service


@pytest.fixture
async def client(service, stores) -> AsyncIterator[httpx.AsyncClient]:
    app = FastAPI()
    add_domain_error_handler(app)
    install_test_context(
        app,
        Config(static_files_path=None, session_api_keys=[], secret_key=None),
        conversation_service=service,
    )
    update_test_context(app, stores=stores)
    app.include_router(inbox_router, prefix="/api")
    app.include_router(conversation_router, prefix="/api")
    app.include_router(experimental_features_router, prefix="/api")
    app.dependency_overrides[get_conversation_service] = lambda: service
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def _start(
    service: ConversationService,
    tmp_path: Path,
    title: str,
    status: ConversationExecutionStatus = Status.IDLE,
    tags: dict[str, str] | None = None,
) -> UUID:
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    info, _ = await service.start_conversation(
        StartConversationRequest(
            agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
            workspace=LocalWorkspace(working_dir=str(workspace)),
        )
    )
    await service.update_conversation(info.id, UpdateConversationRequest(title=title))
    for key, value in (tags or {}).items():
        await service.attention.set_conversation_tag(info.id, key, value)
    event_service = await service.get_event_service(info.id)
    assert event_service is not None
    state = await event_service.get_state()
    with state:
        state.execution_status = status
    return info.id


async def _tags(service: ConversationService, conversation_id: UUID) -> dict:
    info = await service.get_conversation(conversation_id)
    assert info is not None
    return dict(info.tags)


@pytest.mark.inbox_off
@pytest.mark.asyncio
async def test_the_inbox_answers_404_while_off(client, service, tmp_path):
    cid = await _start(service, tmp_path, "plain")

    listed = await client.get("/api/inbox")
    resolved = await client.post(f"/api/inbox/{cid}/resolve")

    assert listed.status_code == 404
    assert "inbox" in listed.json()["detail"]
    assert resolved.status_code == 404
    assert await _tags(service, cid) == {}


@pytest.mark.asyncio
async def test_every_conversation_is_counted_in_its_group(client, service, tmp_path):
    await _start(service, tmp_path, "blocked", Status.WAITING_FOR_CONFIRMATION)
    await _start(service, tmp_path, "asks", Status.FINISHED, {"turn": "asking"})
    await _start(service, tmp_path, "busy", Status.RUNNING)
    await _start(service, tmp_path, "done", Status.FINISHED)
    await _start(service, tmp_path, "fresh")
    await _start(service, tmp_path, "settled", Status.FINISHED, {"resolved": "user"})

    counts_only = await client.get("/api/inbox")
    needs_you = await client.get("/api/inbox", params={"group": "needs_you"})

    assert counts_only.status_code == 200
    assert counts_only.json()["counts"] == {
        "needs_you": 2,
        "working": 1,
        "idle": 2,
        "resolved": 1,
    }
    assert counts_only.json()["items"] == []
    page = needs_you.json()
    assert page["counts"] == counts_only.json()["counts"]
    # Newest-updated first; a question shows as asking, with its group.
    assert [(i["title"], i["attention"]) for i in page["items"]] == [
        ("asks", "asking"),
        ("blocked", "needs_you"),
    ]


@pytest.mark.asyncio
async def test_an_archived_conversation_leaves_the_inbox(client, service, tmp_path):
    kept = await _start(service, tmp_path, "kept", Status.FINISHED)
    archived = await _start(service, tmp_path, "archived", Status.FINISHED)

    await service.set_conversation_archived(archived, archived=True)
    while_archived = (await client.get("/api/inbox", params={"group": "idle"})).json()
    await service.set_conversation_archived(archived, archived=False)
    after = (await client.get("/api/inbox", params={"group": "idle"})).json()

    assert while_archived["counts"]["idle"] == 1
    assert [i["conversation_id"] for i in while_archived["items"]] == [kept.hex]
    assert after["counts"]["idle"] == 2


@pytest.mark.asyncio
async def test_a_group_is_listed_page_by_page(client, service, tmp_path):
    for n in range(5):
        await _start(service, tmp_path, f"idle {n}")

    pages: list[list[str]] = []
    page_id = None
    while True:
        params = {"group": "idle", "limit": 2}
        if page_id:
            params["page_id"] = page_id
        page = (await client.get("/api/inbox", params=params)).json()
        pages.append([item["title"] for item in page["items"]])
        page_id = page["next_page_id"]
        if page_id is None:
            break

    assert pages == [["idle 4", "idle 3"], ["idle 2", "idle 1"], ["idle 0"]]


@pytest.mark.asyncio
async def test_a_page_follows_on_when_its_next_row_leaves_the_group(
    client, service, tmp_path
):
    ids = [await _start(service, tmp_path, f"idle {n}") for n in range(5)]
    first = (
        await client.get("/api/inbox", params={"group": "idle", "limit": 2})
    ).json()

    # The row the next page would start with leaves Idle in between.
    assert (await client.post(f"/api/inbox/{ids[2].hex}/resolve")).status_code == 204
    second = (
        await client.get(
            "/api/inbox",
            params={"group": "idle", "limit": 2, "page_id": first["next_page_id"]},
        )
    ).json()

    assert [i["title"] for i in first["items"]] == ["idle 4", "idle 3"]
    assert [i["title"] for i in second["items"]] == ["idle 1", "idle 0"]


@pytest.mark.asyncio
@pytest.mark.parametrize("page_id", ["not-a-cursor", "2026-12-01T10:00:00~" + "0" * 32])
async def test_a_bad_page_id_is_refused(client, service, tmp_path, page_id):
    await _start(service, tmp_path, "idle")

    response = await client.get(
        "/api/inbox", params={"group": "idle", "page_id": page_id}
    )

    assert response.status_code == 422


@pytest.mark.asyncio
async def test_the_user_resolves_and_reopens_any_conversation(
    client, service, tmp_path
):
    cid = await _start(
        service, tmp_path, "plain", Status.FINISHED, {"resolved": "auto"}
    )
    await service.attention.set_conversation_tag(cid, "resolvenote", "0.93 nothing")

    resolved = await client.post(f"/api/inbox/{cid}/resolve")
    after_resolve = await _tags(service, cid)
    reopened = await client.post(f"/api/inbox/{cid}/reopen")

    assert resolved.status_code == 204
    # The user's resolve replaces the judge's, and its note.
    assert after_resolve == {"resolved": "user"}
    assert reopened.status_code == 204
    assert await _tags(service, cid) == {}
    missing = await client.post(f"/api/inbox/{uuid4()}/resolve")
    assert missing.status_code == 404


@pytest.mark.asyncio
async def test_a_client_cannot_set_the_attention_tags(client, service, tmp_path):
    cid = await _start(service, tmp_path, "plain", Status.FINISHED, {"turn": "asking"})

    patched = await client.patch(
        f"/api/conversations/{cid}",
        json={"tags": {"team": "web", "resolved": "user"}},
    )

    assert patched.status_code == 200
    assert await _tags(service, cid) == {"team": "web", "turn": "asking"}


@pytest.mark.inbox_off
@pytest.mark.asyncio
async def test_attention_tags_are_ordinary_tags_while_the_inbox_is_off(
    client, service, tmp_path
):
    cid = await _start(service, tmp_path, "plain")

    patched = await client.patch(
        f"/api/conversations/{cid}", json={"tags": {"resolved": "user"}}
    )

    assert patched.status_code == 200
    assert await _tags(service, cid) == {"resolved": "user"}


# Following conversations


async def _wait_for_tags(
    service: ConversationService, cid: UUID, expected: dict[str, str]
) -> dict:
    tags: dict = {}
    for _ in range(200):
        tags = await _tags(service, cid)
        if tags == expected:
            break
        await asyncio.sleep(0.01)
    return tags


@pytest.mark.asyncio
async def test_a_plain_conversation_is_followed_and_reopened(service, tmp_path):
    cid = await _start(service, tmp_path, "plain", Status.FINISHED, {"turn": "asking"})
    event_service = await service.get_event_service(cid)
    assert event_service is not None

    assert service.attention.is_watched(cid)
    await event_service._pub_sub(
        MessageEvent(
            source="user",
            llm_message=Message(role="user", content=[TextContent(text="Go on")]),
        )
    )

    assert await _wait_for_tags(service, cid, {}) == {}


@pytest.mark.inbox_off
@pytest.mark.asyncio
async def test_nothing_follows_a_plain_conversation_while_the_inbox_is_off(
    service, tmp_path
):
    cid = await _start(service, tmp_path, "plain")

    assert not service.attention.is_watched(cid)


@pytest.mark.inbox_off
@pytest.mark.asyncio
async def test_turning_the_inbox_on_follows_the_live_conversations(
    client, service, tmp_path
):
    cid = await _start(service, tmp_path, "plain")
    assert not service.attention.is_watched(cid)

    response = await client.patch(
        "/api/settings/experimental/inbox", json={"enabled": True}
    )

    assert response.status_code == 200
    assert service.attention.is_watched(cid)
    assert service.stores is not None
    saved = service.stores.settings.load() or PersistedSettings()
    assert saved.experimental_features == {"inbox": True}


@pytest.mark.asyncio
async def test_a_plain_conversations_turn_is_judged_and_resolved():
    tags: dict[str, str] = {}
    finished: list[object] = []

    async def set_tag(_cid, key, value, *, only_if_absent=False):
        if only_if_absent and key in tags:
            return tags
        if value is None:
            tags.pop(key, None)
        else:
            tags[key] = value
        return tags

    async def judge(state: ResolutionState) -> ResolutionVerdict | None:
        return verdict_from_judgments({"handled": 1, "task_done": 1})

    async def keeps_attention() -> bool:
        return True

    async def on_finished(*args) -> None:
        finished.append(args)

    subscriber = ConversationOutcomeSubscriber(
        conversation_id=uuid4(),
        tags=lambda: tags,
        set_tag=set_tag,
        judge=judge,
        keeps_attention=keeps_attention,
        on_finished=on_finished,
    )

    for event in (
        MessageEvent(
            source="user",
            llm_message=Message(role="user", content=[TextContent(text="Fix it")]),
        ),
        ConversationStateUpdateEvent(key="execution_status", value="running"),
        MessageEvent(
            source="agent",
            llm_message=Message(
                role="assistant", content=[TextContent(text="Fixed and merged.")]
            ),
        ),
        ConversationStateUpdateEvent(key="execution_status", value="finished"),
    ):
        await subscriber(event)
    await subscriber.drain()

    assert tags["turn"] == "finished"
    assert tags["resolved"] == "auto"
    # No project: there is no coordinator to tell.
    assert finished == []


@pytest.mark.asyncio
async def test_a_verdict_is_dropped_when_the_inbox_goes_off_while_judging():
    tags: dict[str, str] = {}
    tracked = True
    judging = asyncio.Event()
    release = asyncio.Event()

    async def set_tag(_cid, key, value, *, only_if_absent=False):
        if only_if_absent and key in tags:
            return tags
        if value is None:
            tags.pop(key, None)
        else:
            tags[key] = value
        return tags

    async def judge(state: ResolutionState) -> ResolutionVerdict | None:
        judging.set()
        await release.wait()
        return verdict_from_judgments({"handled": 1, "task_done": 1})

    async def keeps_attention() -> bool:
        return tracked

    subscriber = ConversationOutcomeSubscriber(
        conversation_id=uuid4(),
        tags=lambda: tags,
        set_tag=set_tag,
        judge=judge,
        keeps_attention=keeps_attention,
    )
    for event in (
        MessageEvent(
            source="user",
            llm_message=Message(role="user", content=[TextContent(text="Fix it")]),
        ),
        ConversationStateUpdateEvent(key="execution_status", value="running"),
        MessageEvent(
            source="agent",
            llm_message=Message(
                role="assistant", content=[TextContent(text="Fixed and merged.")]
            ),
        ),
        ConversationStateUpdateEvent(key="execution_status", value="finished"),
    ):
        await subscriber(event)

    await judging.wait()
    tracked = False  # the user switched the inbox off
    release.set()
    await subscriber.drain()

    assert "resolved" not in tags
    assert "resolvenote" not in tags
