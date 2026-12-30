"""No browser, socket, or running model is needed for team coordination."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from openhands.agent_server.api import add_domain_error_handler
from openhands.agent_server.conversation_router import conversation_router
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.dependencies import get_conversation_service
from openhands.agent_server.models import StartConversationRequest
from openhands.agent_server.openapi import build_public_openapi
from openhands.agent_server.persistence.task_board import TaskBoardStore
from openhands.sdk import LLM, Agent
from openhands.sdk.conversation.task_board import (
    BoardTask,
    ClaimTask,
    CreateTask,
    TaskBoard,
)
from openhands.sdk.errors import NotFound
from openhands.sdk.workspace import LocalWorkspace


async def _start(
    service: ConversationService, workspace: Path, parent: UUID | None = None
) -> UUID:
    info, _ = await service.start_conversation(
        StartConversationRequest(
            agent=Agent(llm=LLM(model="gpt-4o", usage_id="board-test"), tools=[]),
            workspace=LocalWorkspace(working_dir=str(workspace)),
            parent_conversation_id=parent,
        )
    )
    return info.id


def _client(service: ConversationService) -> httpx.AsyncClient:
    app = FastAPI()
    app.include_router(conversation_router, prefix="/api")
    app.dependency_overrides[get_conversation_service] = lambda: service
    add_domain_error_handler(app)
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    )


def _url(member: UUID, root: UUID | None = None) -> str:
    path = f"/api/conversations/{member}/task-board"
    return f"{path}?root_id={root}" if root else path


_CREATE = {"op": "create", "id": "parse", "title": "Parse events"}
_CLAIM = {"op": "claim", "id": "parse", "version": 1, "role": "worker"}


@pytest.mark.asyncio
async def test_tree_claim_restart_and_teardown(tmp_path):
    directory = tmp_path / "conversations"
    async with (
        ConversationService(conversations_dir=directory) as service,
        _client(service) as client,
    ):
        lead = await _start(service, tmp_path)
        child = await _start(service, tmp_path, lead)
        nested = await _start(service, tmp_path, child)
        other = await _start(service, tmp_path)
        assert (await client.get(_url(nested))).json() == {
            "root_id": str(lead),
            "tasks": [],
        }
        assert (await client.get(_url(other, lead))).status_code == 404
        assert (await client.post(_url(other, lead), json=_CREATE)).status_code == 404
        assert (await client.post(_url(lead, child), json=_CREATE)).status_code == 404
        assert (await client.get(_url(uuid4()))).status_code == 404
        assert (await client.post(_url(child, lead), json=_CREATE)).json()["applied"]

        members = [child, nested]
        claims = await asyncio.gather(
            *(client.post(_url(member, lead), json=_CLAIM) for member in members)
        )
        results = [r.json() for r in claims]
        assert sorted(r["applied"] for r in results) == [False, True]
        assert results[0]["task"] == results[1]["task"]
        winner = child if results[0]["applied"] else nested
        assert results[0]["task"]["owner"] == str(winner)
        assert (await client.get(_url(other))).json()["tasks"] == []

    # Reload from the server catalog with no connected clients or live agent.
    async with (
        ConversationService(conversations_dir=directory) as service,
        _client(service) as client,
    ):
        board = (await client.get(_url(lead))).json()
        assert board["tasks"] == [results[0]["task"]]
        finish = {"op": "complete", "id": "parse", "version": 2, "commit": "98abcef"}
        assert (await client.post(_url(lead, lead), json=finish)).json()[
            "conflict"
        ] == "not_owner"
        done = (await client.post(_url(winner, lead), json=finish)).json()
        assert done["applied"] and done["task"]["status"] == "done"

    async with (
        ConversationService(conversations_dir=directory) as service,
        _client(service) as client,
    ):
        assert (await client.get(_url(nested))).json()["tasks"][0][
            "commit"
        ] == "98abcef"
        assert await service.delete_conversation(lead)
        assert (await client.get(_url(nested, lead))).status_code == 404
        assert not (directory / lead.hex).exists()
        assert (await client.get(_url(other))).status_code == 200


@pytest.mark.asyncio
async def test_dependencies_blocking_and_reassignment(tmp_path):
    async with (
        ConversationService(conversations_dir=tmp_path / "conversations") as service,
        _client(service) as client,
    ):
        lead = await _start(service, tmp_path)
        worker = await _start(service, tmp_path, lead)
        url = _url(worker, lead)
        assert (
            await client.post(url, json={**_CREATE, "depends_on": ["parse"]})
        ).status_code == 400
        await client.post(url, json=_CREATE)
        duplicate = await client.post(url, json={**_CREATE, "title": "overwrite"})
        assert duplicate.json()["task"]["title"] == "Parse events"
        assert duplicate.json()["conflict"] == "already_exists"

        dependent = {
            **_CREATE,
            "id": "check",
            "depends_on": ["parse"],
            "parallel_group": "checks",
        }
        assert (await client.post(url, json=dependent)).json()["applied"]
        claim = {**_CLAIM, "id": "check"}
        pending = (await client.post(url, json=claim)).json()
        assert pending["conflict"] == "dependencies" and pending["task"]["version"] == 1
        await client.post(url, json=_CLAIM)
        block = {
            "op": "block",
            "id": "parse",
            "version": 2,
            "blocked": {"reason": "needs fixtures", "by": "qa"},
        }
        blocked = (await client.post(url, json=block)).json()["task"]
        assert blocked["blocked"] == block["blocked"] and blocked["status"] == "blocked"
        complete = {"op": "complete", "id": "parse", "version": 3, "commit": "aaaaaaa"}
        assert (await client.post(url, json=complete)).json()[
            "conflict"
        ] == "invalid_status"
        resume = {"op": "resume", "id": "parse", "version": 3}
        resumed = (await client.post(url, json=resume)).json()["task"]
        assert resumed["status"] == "in_progress" and resumed["blocked"] is None
        assert (await client.post(url, json={**complete, "version": 4})).json()[
            "applied"
        ]
        assert (await client.post(url, json=claim)).json()["task"][
            "parallel_group"
        ] == "checks"
        assert await service.delete_conversation(worker)
        release = {"op": "release", "id": "check", "version": 2}
        freed = (await client.post(_url(lead, lead), json=release)).json()["task"]
        assert freed["owner"] is None and freed["role"] is None
        assert (await client.post(_url(lead, lead), json=claim)).json()[
            "conflict"
        ] == "stale"
        assert (
            await client.post(_url(lead, lead), json={**claim, "version": 3})
        ).json()["applied"]


@pytest.mark.asyncio
async def test_invalid_wire_data_cannot_mutate_or_impersonate(tmp_path):
    async with (
        ConversationService(conversations_dir=tmp_path / "conversations") as service,
        _client(service) as client,
    ):
        lead = await _start(service, tmp_path)
        url = _url(lead, lead)
        for body in [
            {**_CREATE, "status": "doing"},
            {**_CREATE, "role": "dev"},
            {**_CLAIM, "owner": str(uuid4())},
            {**_CLAIM, "version": True},
            {**_CLAIM, "role": "  "},
            {**_CREATE, "title": ""},
            {"op": "block", "id": "a", "version": 1},
            {"op": "complete", "id": "a", "version": 1},
        ]:
            assert (await client.post(url, json=body)).status_code == 422
        assert (await client.post(_url(lead), json=_CREATE)).status_code == 422
        assert (await client.post(url, json=_CLAIM)).status_code == 404
        assert (await client.get(url)).json()["tasks"] == []


def test_competing_stores_serialize_claims(tmp_path):
    root = uuid4()
    directory = tmp_path / root.hex
    directory.mkdir()
    (directory / "meta.json").write_text("{}")
    TaskBoardStore(tmp_path, root).apply(root, CreateTask.model_validate(_CREATE))
    barrier = Barrier(2)

    def claim(member: UUID):
        store = TaskBoardStore(tmp_path, root)
        barrier.wait(timeout=10)
        return store.apply(member, ClaimTask.model_validate(_CLAIM))

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, [uuid4(), uuid4()]))
    assert sum(r.applied for r in results) == 1
    assert results[0].task == results[1].task
    assert TaskBoardStore(tmp_path, root).read().tasks == [results[0].task]


def test_failed_write_leaves_claim_available(tmp_path, monkeypatch):
    root = uuid4()
    store = TaskBoardStore(tmp_path, root)
    store.directory.mkdir()
    (store.directory / "meta.json").write_text("{}")
    store.apply(root, CreateTask.model_validate(_CREATE))
    before = store.path.read_bytes()
    claim = ClaimTask.model_validate(_CLAIM)

    def fail_replace(_source: Path, _destination: Path):
        raise OSError("Storage failure")

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_replace)
        with pytest.raises(OSError, match="Storage failure"):
            store.apply(uuid4(), claim)
    assert store.path.read_bytes() == before
    assert store.apply(root, claim).applied


def test_corrupt_graph_cannot_silently_discard_tasks():
    task = BoardTask(
        id="one",
        title="One",
        owner=None,
        role=None,
        blocked=None,
        status="todo",
        commit=None,
        version=1,
    )
    with pytest.raises(ValidationError):
        TaskBoard(root_id=uuid4(), tasks=[task, task])
    with pytest.raises(ValidationError):
        TaskBoard(
            root_id=uuid4(), tasks=[task.model_copy(update={"depends_on": ["one"]})]
        )


def test_fail_closed_on_lost_or_invalid_board(tmp_path):
    root = uuid4()
    store = TaskBoardStore(tmp_path, root)
    with pytest.raises(NotFound):
        store.read()
    assert not store.directory.exists()
    store.directory.mkdir()
    (store.directory / "meta.json").write_text("{}")
    for data in ("{", TaskBoard(root_id=uuid4(), tasks=[]).model_dump_json()):
        store.path.write_text(data)
        with pytest.raises(ValueError):
            store.apply(root, CreateTask.model_validate(_CREATE))
        assert store.path.read_text() == data


@pytest.mark.parametrize(
    "update",
    [
        {"role": "dev"},
        {"owner": str(uuid4())},
        {"status": "doing"},
        {"status": "blocked", "owner": str(uuid4()), "role": "qa"},
        {"status": "done", "owner": str(uuid4()), "role": "qa"},
        {"blocked": {"reason": "wait", "by": "dev"}},
        {"commit": "fffffff"},
    ],
)
def test_invalid_task_state(update):
    task = dict(
        id="t",
        title="Title",
        version=1,
        status="todo",
        owner=None,
        role=None,
        blocked=None,
        commit=None,
    )
    with pytest.raises(ValidationError):
        BoardTask.model_validate({**task, **update})


def test_board_is_on_public_api():
    paths = build_public_openapi()["paths"]
    route = paths["/api/conversations/{conversation_id}/task-board"]
    assert set(route) >= {"get", "post"}
    for method, name in (("get", "TaskBoard"), ("post", "BoardChangeResult")):
        schema = route[method]["responses"]["200"]["content"]["application/json"][
            "schema"
        ]
        assert schema["$ref"].endswith("/" + name)
