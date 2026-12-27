"""Read and write roles: a reader reaches every route that reads and nothing
that writes, and every write that passes is logged."""

import functools
import json
import re
import subprocess
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from openhands.agent_server import access
from openhands.agent_server.access import endpoint_role, reads
from openhands.agent_server.api import create_app
from openhands.agent_server.auth import Role, authenticate
from openhands.agent_server.bash_service import BashEventService
from openhands.agent_server.config import Config
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.dependencies import (
    check_api_credential,
    check_workspace_session,
    get_server_bash_event_service,
)
from openhands.agent_server.event_service import EventService
from openhands.sdk.errors import Conflict
from tests.agent_server.conftest import Issuer, bearer


def member_config(issuer: Issuer, **overrides) -> Config:
    """A server whose issuer may sign write and read member tokens."""
    return Config(
        session_api_keys=[],
        auth_public_keys=[issuer.public_key_config(scopes=["api", "api:read"])],
        **overrides,
    )


READER_ROUTES = Path(__file__).with_name("reader_routes.txt")
UNCHECKED_ROUTES = Path(__file__).with_name("unchecked_routes.txt")
CID = "6f1c2d3e-4b5a-4c7d-8e9f-0a1b2c3d4e5f"


@pytest.fixture
def make_client(es384: Issuer):
    def _make(**overrides) -> TestClient:
        return TestClient(
            create_app(member_config(es384, **overrides)), raise_server_exceptions=False
        )

    return _make


@pytest.fixture
def reader(es384: Issuer) -> dict[str, str]:
    return bearer(es384.token(scope="api:read", sub="member:guest"))


@pytest.fixture
def writer(es384: Issuer) -> dict[str, str]:
    return bearer(es384.token(scope="api", sub="member:6080905", name="Engel"))


_ROLE_CHECKS = {check_api_credential, check_workspace_session}


def _calls(dependant) -> set:
    """Every dependency ``dependant`` runs, however deeply nested."""
    return {call for sub in dependant.dependencies for call in {sub.call, *_calls(sub)}}


def _routes(**overrides) -> list[tuple[str, APIRoute]]:
    """``(method, route)`` for every HTTP route of a server."""
    app = create_app(Config(session_api_keys=["k"], **overrides))
    routes = [
        (method, route)
        for route in app.routes
        if isinstance(route, APIRoute)
        for method in sorted(route.methods)
    ]
    # FastAPI 0.137+ keeps included routers nested, so app.routes no longer
    # lists their routes and these checks would pass on nothing.
    assert ("GET", "/api/settings/secrets/{name}") in {
        (method, route.path) for method, route in routes
    }
    return routes


def _role_checked(route: APIRoute) -> bool:
    return bool(_ROLE_CHECKS & _calls(route.dependant))


def _lines(path: Path) -> list[str]:
    return [line for line in path.read_text().split("\n") if line]


def test_reader_routes_match_the_reviewed_list():
    """A new route a reader can call must be listed on purpose.

    An endpoint needs write access unless it is marked ``@reads``. If you mark
    one, add its routes to ``reader_routes.txt``.
    """
    assert sorted(
        f"{method} {route.path}"
        for method, route in _routes()
        if _role_checked(route) and endpoint_role(route.endpoint) is Role.READ
    ) == _lines(READER_ROUTES)


def test_routes_outside_the_role_check_match_the_reviewed_list():
    """A route that skips the role check is public or has its own auth, so
    ``@reads`` means nothing there. A new one must be listed on purpose."""
    assert sorted(
        f"{method} {route.path}"
        for method, route in _routes()
        if not _role_checked(route)
    ) == _lines(UNCHECKED_ROUTES)


def test_a_wrapper_around_a_marked_endpoint_writes():
    """The mark names the endpoint itself: wrapping one (to add a side effect,
    say) makes a new endpoint, and an unmarked one writes."""

    @reads
    async def get_thing() -> None: ...

    @functools.wraps(get_thing)
    async def refresh_thing() -> None: ...

    assert endpoint_role(get_thing) is Role.READ
    assert endpoint_role(refresh_thing) is Role.WRITE


def test_docker_runtime_endpoints_do_not_read():
    """Docker runtimes are not used with member sign-in, so no endpoint
    into one is marked ``@reads``."""
    docker = _routes(secret_key="x" * 32, conversation_runtime="docker")

    assert [
        f"{method} {route.path}"
        for method, route in docker
        if route.endpoint.__module__.startswith("openhands.agent_server.docker_runtime")
        and endpoint_role(route.endpoint) is Role.READ
    ] == []


def test_read_token_is_refused_where_the_caller_does_not_check_roles(es384):
    config = member_config(es384)
    token = es384.token(scope="api:read")

    assert authenticate(config, bearer_token=token) is None
    principal = authenticate(config, bearer_token=token, allow_read=True)
    assert principal is not None and principal.role is Role.READ


def test_token_with_both_scopes_writes(es384):
    token = es384.token(scope="api:read api")

    principal = authenticate(member_config(es384), bearer_token=token, allow_read=True)

    assert principal is not None and principal.role is Role.WRITE


def test_reader_reads(make_client, reader):
    client = make_client()

    assert client.get("/api/tools/", headers=reader).status_code == 200


@pytest.mark.projects_on
def test_reader_can_read_the_usage_of_a_project(make_client, reader, writer):
    with make_client() as client:
        project = client.post(
            "/api/projects", headers=writer, json={"name": "Usage fixture"}
        )
        assert project.status_code == 201
        project_id = project.json()["id"]

        response = client.get(f"/api/projects/{project_id}/usage", headers=reader)

        assert response.status_code == 200
        assert response.json()["project_id"] == project_id


def test_reader_may_post_a_query(make_client, reader):
    response = make_client().post(
        f"/api/conversations/{CID}/events/batch", headers=reader, json=[]
    )

    assert response.status_code not in (401, 403)


def test_default_issuer_key_admits_readers(es384):
    default = Config(session_api_keys=[], auth_public_keys=[es384.public_key_config()])
    token = es384.token(scope="api:read")

    assert authenticate(default, bearer_token=token, allow_read=True) is not None


def test_issuer_key_listing_only_api_admits_no_readers(es384):
    writers_only = Config(
        session_api_keys=[],
        auth_public_keys=[es384.public_key_config(scopes=["api"])],
    )
    token = es384.token(scope="api:read")

    assert authenticate(writers_only, bearer_token=token, allow_read=True) is None


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/conversations"),
        ("PATCH", "/api/settings"),
        ("DELETE", "/api/settings/secrets/GITHUB_TOKEN"),
        ("POST", f"/api/conversations/{CID}/events"),
        ("GET", "/api/settings/secrets/GITHUB_TOKEN"),
        ("GET", "/api/file/download?path=/proc/self/environ"),
        ("GET", f"/api/conversations/{CID}/file/archive?path=/"),
        ("GET", "/api/git/repositories/search?query=x"),
        ("GET", "/api/marketplaces/catalog"),
        ("GET", "/api/llm/subscription/openai/status"),
        ("POST", "/app-backends/notes/session"),
        ("GET", "/api/mcp/oauth/status/job-1"),
        # Caller-chosen project dirs, org repos and marketplaces.
        ("POST", "/api/skills"),
        ("POST", "/api/plugins"),
        ("POST", "/api/sub-agents"),
        ("POST", "/api/hooks"),
    ],
)
def test_reader_cannot_write(make_client, reader, method, path):
    response = make_client().request(method, path, headers=reader)

    assert response.status_code == 403, response.text


def test_reader_cannot_ask_for_secrets(make_client, reader):
    headers = {**reader, "X-Expose-Secrets": "plaintext"}

    assert make_client().get("/api/settings", headers=headers).status_code == 403


def test_reader_does_not_get_llm_extra_headers(make_client, reader, writer):
    """Headers can carry account ids (e.g. chatgpt-account-id)."""
    headers = {"chatgpt-account-id": "acct-synthetic"}
    llm = {"model": "openai/gpt-4o", "api_key": "sk-x", "extra_headers": headers}
    client = make_client()
    saved = client.post("/api/profiles/hdr", headers=writer, json={"llm": llm})
    assert saved.status_code == 201
    assert client.post("/api/profiles/hdr/activate", headers=writer).is_success

    for path, llm_of in [
        ("/api/profiles/hdr", lambda body: body["config"]),
        ("/api/settings", lambda body: body["agent_settings"]["llm"]),
    ]:
        as_writer = llm_of(client.get(path, headers=writer).json())
        as_reader = llm_of(client.get(path, headers=reader).json())
        assert as_writer["extra_headers"] == headers, path
        assert "extra_headers" not in as_reader, path
        assert as_reader["model"] == "openai/gpt-4o", path


def test_no_reader_route_returns_llm_extra_headers(
    make_client, reader, writer, tmp_path
):
    """Seed headers on every LLM a conversation and the settings can hold,
    then read every reader GET route and both sockets: the marker never
    comes back to a reader. A new reader route is swept automatically."""
    marker = "acct-marker-x"
    llm = {"model": "test", "extra_headers": {"chatgpt-account-id": marker}}
    with make_client(conversations_path=tmp_path / "c") as client:
        guard = {**llm, "usage_id": "guard"}
        started = client.post(
            "/api/conversations",
            headers=writer,
            json={
                "agent": {"kind": "Agent", "llm": llm, "tools": []},
                "workspace": {"kind": "LocalWorkspace", "working_dir": str(tmp_path)},
                "security_analyzer": {
                    "kind": "ToolShieldLLMSecurityAnalyzer",
                    "llm": guard,
                },
            },
        )
        assert started.status_code == 201, started.text
        cid = started.json()["id"]
        profile = {**llm, "model": "openai/gpt-4o", "api_key": "sk-x"}
        assert client.post(
            "/api/profiles/hdr", headers=writer, json={"llm": profile}
        ).is_success
        routed = client.post(
            f"/api/conversations/{cid}/model_router/routes",
            headers=writer,
            json={"profile_name": "hdr"},
        )
        assert routed.is_success, routed.text
        meta = {"x": {**llm, "usage_id": "mx"}}
        assert client.patch(
            "/api/settings",
            headers=writer,
            json={"agent_settings_diff": {"meta_profile_llms": meta}},
        ).is_success

        def answers(headers: dict[str, str]) -> dict[str, str]:
            seen = {}
            for line in _lines(READER_ROUTES):
                method, path = line.split(" ", 1)
                path = path.replace("{conversation_id}", cid)
                path = path.replace("{runtime_conversation_id}", cid)
                if method == "GET" and "{" not in path:
                    seen[path] = client.get(path, headers=headers).text
            for path in [f"/sockets/events/{cid}", f"/sockets/session/{cid}"]:
                with client.websocket_connect(
                    f"{path}?after_seq=-1", headers=headers
                ) as ws:  # up to the first state update (the full state)
                    text = ""
                    while "ConversationStateUpdateEvent" not in text:
                        text = ws.receive_text()
                        seen[path] = seen.get(path, "") + text
            return seen

        as_writer = answers(writer)
        for path in [f"/api/conversations/{cid}", f"/sockets/events/{cid}"]:
            assert as_writer[path].count(marker) >= 3, path  # agent, route, guard
        assert marker in as_writer["/api/settings"]
        leaks = [path for path, text in answers(reader).items() if marker in text]
        assert leaks == []


def test_openai_routes_stay_write_only(make_client, reader):
    assert make_client().get("/v1/models", headers=reader).status_code == 401


def test_openai_writes_are_logged(make_client, writer):
    client = make_client()

    client.get("/v1/models", headers=writer)
    client.post("/v1/responses", headers=writer, json={})

    lines = access.auth_log_path().read_text().splitlines()
    assert [json.loads(line)["route"] for line in lines] == ["/v1/responses"]


def test_write_is_logged_without_its_body(make_client, writer):
    log = access.auth_log_path()
    client = make_client()

    client.request(
        "DELETE", "/api/settings/secrets/GITHUB_TOKEN", headers=writer, json={"x": 1}
    )
    client.get("/api/tools/", headers=writer)

    lines = log.read_text().splitlines()
    assert len(lines) == 1
    entry = json.loads(lines[0])
    assert entry["credential"] == "jwt"
    assert entry["subject"] == "member:6080905"
    assert entry["name"] == "Engel"
    assert entry["method"] == "DELETE"
    assert entry["route"] == "/api/settings/secrets/{name}"
    assert entry["params"] == {"name": "GITHUB_TOKEN"}
    assert '"x"' not in lines[0]


def test_write_that_cannot_be_logged_is_refused(make_client, reader, writer):
    # A directory cannot be opened for appending.
    access.auth_log_path().mkdir(parents=True)
    client = make_client()

    refused = client.request(
        "DELETE", "/api/settings/secrets/GITHUB_TOKEN", headers=writer
    )

    assert refused.status_code == 503
    assert client.get("/api/tools/", headers=reader).status_code == 200


def _bash_client(es384: Issuer, **overrides) -> tuple[TestClient, MagicMock]:
    app = create_app(member_config(es384, **overrides))
    bash_service = MagicMock(spec=BashEventService)
    bash_service.subscribe_to_events = AsyncMock(return_value=uuid4())
    bash_service.unsubscribe_from_events = AsyncMock(return_value=True)
    bash_service.start_bash_command = AsyncMock()
    app.dependency_overrides[get_server_bash_event_service] = lambda: bash_service
    return TestClient(app), bash_service


def test_reader_socket_receives_but_cannot_send(es384, reader):
    client, bash_service = _bash_client(es384)

    with client.websocket_connect("/sockets/bash-events", headers=reader) as ws:
        ws.send_json({"command": "id"})
        error = ws.receive_json()

    assert error["code"] == "Forbidden"
    bash_service.start_bash_command.assert_not_awaited()


def test_writer_socket_frame_is_logged(es384, writer):
    log = access.auth_log_path()
    client, bash_service = _bash_client(es384)

    with client.websocket_connect("/sockets/bash-events", headers=writer) as ws:
        ws.send_json({"command": "id"})
        # Answered with an error only after the command frame was handled.
        ws.send_text("not json")
        ws.receive_json()

    entry = json.loads(log.read_text())
    assert entry["method"] == "WS"
    assert entry["route"] == "/sockets/bash-events"
    assert entry["subject"] == "member:6080905"


def test_docker_runtime_routes_need_write(es384, reader):
    """Docker runtimes are not classified for readers: every route into one
    needs write access, even a GET."""
    app = create_app(
        member_config(es384, secret_key="x" * 32, conversation_runtime="docker")
    )
    client = TestClient(app, raise_server_exceptions=False)

    response = client.get(f"/api/conversations/{CID}/vscode/status", headers=reader)

    assert response.status_code == 403, response.text


def test_short_write_still_logs_whole_line(make_client, writer, monkeypatch):
    real_write = access.os.write
    monkeypatch.setattr(access.os, "write", lambda fd, data: real_write(fd, data[:7]))
    log = access.auth_log_path()

    make_client().request(
        "DELETE", "/api/settings/secrets/GITHUB_TOKEN", headers=writer
    )

    assert json.loads(log.read_text())["params"] == {"name": "GITHUB_TOKEN"}


def test_reader_listing_agent_profiles_changes_nothing(make_client, reader, writer):
    client = make_client()

    as_reader = client.get("/api/agent-profiles", headers=reader).json()
    as_reader_again = client.get("/api/agent-profiles", headers=reader).json()
    as_writer = client.get("/api/agent-profiles", headers=writer).json()

    assert (
        as_reader
        == as_reader_again
        == {
            "profiles": [],
            "active_agent_profile_id": None,
        }
    )
    assert [p["name"] for p in as_writer["profiles"]] == ["default"]
    assert as_writer["active_agent_profile_id"] is not None


def test_token_socket_closes_when_the_token_expires(es384):
    client, _ = _bash_client(es384)
    token = es384.token(scope="api:read", exp=int(time.time()) + 2)

    with client.websocket_connect("/sockets/bash-events", headers=bearer(token)) as ws:
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()

    assert closed.value.code == 4001


@pytest.fixture
async def conversations(tmp_path):
    async with ConversationService(conversations_dir=tmp_path) as service:
        yield service


async def test_reader_lookup_of_an_idle_conversation_is_a_conflict(conversations):
    cid = uuid4()
    conversations._conversation_records[cid] = MagicMock()  # saved, not running

    with pytest.raises(Conflict, match="not running"):
        await conversations.get_event_service(cid, wake=False)
    assert cid not in conversations._event_services


async def test_reader_lookup_of_an_unknown_conversation_finds_nothing(conversations):
    assert await conversations.get_event_service(uuid4(), wake=False) is None


async def test_reader_lookup_of_a_running_conversation_serves_it(conversations):
    cid = uuid4()
    running = AsyncMock(spec=EventService)
    running.is_open = MagicMock(return_value=True)
    conversations._event_services[cid] = running

    assert await conversations.get_event_service(cid, wake=False) is running


def _concrete(path: str) -> str:
    """``path`` with every ``{param}`` filled in."""
    return re.sub(r"\{[^}]+\}", "x", path)


def test_a_live_request_sees_the_declared_role(make_client, reader):
    """The role check sees the endpoint FastAPI really serves: a reader is
    refused on every unmarked endpoint and admitted to every marked one."""
    client = make_client()
    mismatched = []
    for method, route in _routes():
        if not _role_checked(route) or method == "HEAD":
            continue
        response = client.request(method, _concrete(route.path), headers=reader)
        refused = response.status_code == 403 and "This needs write access" in (
            response.text
        )
        if refused is not (endpoint_role(route.endpoint) is Role.WRITE):
            mismatched.append(f"{method} {route.path}: {response.status_code}")

    assert mismatched == []


def test_reader_searches_a_state_update_that_cleared_a_value(
    make_client, reader, writer, tmp_path
):
    """Search leaves out null fields; a cleared value must not break it."""
    with make_client(conversations_path=tmp_path / "c") as client:
        started = client.post(
            "/api/conversations",
            headers=writer,
            json={
                "agent": {"kind": "Agent", "llm": {"model": "test"}, "tools": []},
                "workspace": {"kind": "LocalWorkspace", "working_dir": str(tmp_path)},
            },
        )
        cid = started.json()["id"]
        for analyzer in [{"kind": "LLMSecurityAnalyzer"}, None]:
            assert client.post(
                f"/api/conversations/{cid}/security_analyzer",
                headers=writer,
                json={"security_analyzer": analyzer},
            ).is_success

        def updates(headers: dict[str, str]) -> list[str]:
            page = client.get(
                f"/api/conversations/{cid}/events/search?limit=100", headers=headers
            )
            assert page.status_code == 200, page.text
            return [
                e["id"]
                for e in page.json()["items"]
                if e.get("key") == "security_analyzer"
            ]

        ids = updates(writer)
        assert len(ids) == 2  # set, then cleared
        assert updates(reader) == ids


def test_reader_state_update_has_no_llm_headers():
    """A saved ``agent`` update (e.g. after an LLM switch), as a model or as
    the JSON an event search reads, loses only its LLMs' headers."""
    from openhands.agent_server.event_service import hide_llm_headers
    from openhands.sdk.event.conversation_state import ConversationStateUpdateEvent

    llm = {"model": "m", "usage_id": "agent", "extra_headers": {"a": "b"}}
    agent = {"llm": llm, "tools": [{"model": "x", "extra_headers": ["kept"]}]}
    event = ConversationStateUpdateEvent(key="agent", value=agent)
    other = ConversationStateUpdateEvent(key="stats", value={"extra_headers": 1})

    hidden = hide_llm_headers(event)
    as_json = hide_llm_headers(event.model_dump(mode="json"))

    for value in (hidden.value, as_json["value"]):
        assert value["llm"] == {"model": "m", "usage_id": "agent"}
        assert value["tools"] == agent["tools"]
    assert event.value["llm"]["extra_headers"] == {"a": "b"}  # a copy
    assert hide_llm_headers(other) == other
    cleared = {"kind": "ConversationStateUpdateEvent", "key": "security_analyzer"}
    assert hide_llm_headers(cleared) == cleared  # search leaves out a null value


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    (path / "a.txt").write_text("a\n")
    return path


def test_reader_gets_git_data_and_folders_inside_the_workspace_root(
    make_client, reader, tmp_path
):
    repo = _git_repo(tmp_path / "root" / "repo")
    client = make_client(workspace_root=tmp_path / "root")

    changes = client.get("/api/git/changes", params={"path": str(repo)}, headers=reader)
    folders = client.get(
        "/api/file/search_subdirs", params={"path": str(repo.parent)}, headers=reader
    )

    assert changes.status_code == 200, changes.text
    assert [c["path"] for c in changes.json()] == ["a.txt"]
    assert [f["name"] for f in folders.json()["items"]] == ["repo"]


@pytest.mark.parametrize(
    "path",
    [
        "/api/git/changes",
        "/api/git/commits",
        "/api/git/diff",
        "/api/file/search_subdirs",
    ],
)
def test_reader_is_refused_git_data_and_folders_outside_the_root(
    make_client, reader, writer, tmp_path, path
):
    repo = _git_repo(tmp_path / "elsewhere")
    root = tmp_path / "root"
    root.mkdir()
    client = make_client(workspace_root=root)
    target = str(repo / "a.txt") if path.endswith("diff") else str(repo)

    refused = client.get(path, params={"path": target}, headers=reader)

    assert refused.status_code == 403
    assert refused.json()["detail"] == (
        "This file is outside the workspace folder, so it can't be read here"
    )
    assert client.get(path, params={"path": target}, headers=writer).is_success


@pytest.mark.parametrize("role", ["reader", "writer"])
def test_folder_listing_hides_server_state(make_client, request, tmp_path, role):
    root = tmp_path / "root"
    (root / "conversations").mkdir(parents=True)
    (root / "project").mkdir()
    client = make_client(workspace_root=root, conversations_path=root / "conversations")

    folders = client.get(
        "/api/file/search_subdirs",
        params={"path": str(root)},
        headers=request.getfixturevalue(role),
    )

    assert [f["name"] for f in folders.json()["items"]] == ["project"]
