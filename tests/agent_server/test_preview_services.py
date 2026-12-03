"""Preview services declared in .openhands/services.json, run with real processes."""

import asyncio
import json
import shlex
import socket
import sys
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from uuid import uuid4

import httpx
import psutil
import pytest
import pytest_asyncio
from fastapi import FastAPI

from openhands.agent_server.api import add_domain_error_handler
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.dependencies import get_conversation_service
from openhands.agent_server.models import StartConversationRequest
from openhands.agent_server.preview_services import (
    PortPool,
    PreviewServiceManager,
    PreviewServices,
    PreviewServiceStatus,
)
from openhands.agent_server.preview_services_router import preview_services_router
from openhands.sdk import LLM, Agent
from openhands.sdk.workspace import LocalWorkspace
from tests.agent_server.conftest import install_test_context
from tests.agent_server.stress.scripts import (
    SlowTestLLM,
    start_conversation_with_test_llm,
    text_message,
)


pytestmark = pytest.mark.timeout(60)

PYTHON = shlex.quote(sys.executable)
HTTP_SERVER = f"{PYTHON} -m http.server $PORT --bind 127.0.0.1"
# The shell backgrounds a grandchild and records both pids, so a test can tell
# a killed process group from a killed shell.
SLEEPER = "sleep 600 & echo $$ $! > pids-{name}; wait"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _workers(count: int) -> PortPool:
    return PortPool({f"WORKER_{i}": _free_port() for i in range(1, count + 1)})


def _manager(
    ports: PortPool | None = None, poll_interval: float = 0.05
) -> PreviewServiceManager:
    return PreviewServiceManager(
        ports=ports or _workers(4),
        poll_interval=poll_interval,
        first_backoff=0.05,
        max_backoff=0.2,
        max_quick_exits=3,
    )


def _declare(working_dir: Path, *services: tuple[str, str]) -> None:
    path = working_dir / ".openhands" / "services.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(
            {"services": [{"name": name, "command": cmd} for name, cmd in services]}
        )
    )


def _sleeper(name: str) -> tuple[str, str]:
    return name, SLEEPER.format(name=name)


async def _eventually[T](
    read: Callable[[], T | None], predicate: Callable[[T], bool], timeout: float = 10
) -> T:
    deadline = time.monotonic() + timeout
    while True:
        value = read()
        if value is not None and predicate(value):
            return value
        if time.monotonic() > deadline:
            raise AssertionError(f"Condition not met; last value: {value!r}")
        await asyncio.sleep(0.05)


async def _service(
    manager: PreviewServiceManager,
    conversation_id,
    working_dir: Path,
    name: str,
    *statuses: str,
) -> PreviewServiceStatus:
    """Wait until ``name`` reaches one of ``statuses``."""
    deadline = time.monotonic() + 10
    while True:
        services = (await manager.status(conversation_id, working_dir)).services
        found = next((s for s in services if s.name == name), None)
        if found is not None and found.status in statuses:
            return found
        if time.monotonic() > deadline:
            raise AssertionError(f"{name} never reached {statuses}: {services}")
        await asyncio.sleep(0.05)


def _alive(pid: int) -> bool:
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


async def _pids(working_dir: Path, name: str) -> list[int]:
    path = working_dir / f"pids-{name}"
    text = await _eventually(
        lambda: path.read_text() if path.exists() else None,
        lambda text: len(text.split()) == 2,
    )
    return [int(pid) for pid in text.split()]


async def _all_dead(pids: list[int]) -> None:
    await _eventually(lambda: pids, lambda pids: not any(map(_alive, pids)))


@pytest_asyncio.fixture
async def manager() -> AsyncIterator[PreviewServiceManager]:
    manager = _manager()
    yield manager
    await manager.close()


@pytest.fixture
def working_dir(tmp_path: Path) -> Path:
    path = tmp_path / "workspace"
    path.mkdir()
    return path


@pytest.mark.parametrize(
    "content, problem",
    [
        ("{not json", "Invalid JSON"),
        ('{"services": [{"name": "a", "cmd": "x"}]}', "services.0.cmd"),
        ('{"services": [{"name": "Has Space", "command": "x"}]}', "services.0.name"),
        ('{"services": [{"name": "a", "command": ""}]}', "services.0.command"),
        (
            json.dumps({"services": [{"name": "a", "command": c} for c in "xy"]}),
            "duplicate service names: a",
        ),
        (
            json.dumps(
                {"services": [{"name": f"s{i}", "command": "x"} for i in range(5)]}
            ),
            "at most 4 items",
        ),
        ('{"services": "game"}', "services"),
    ],
)
async def test_invalid_file_runs_nothing_and_reports_why(
    manager, working_dir, content, problem
):
    path = working_dir / ".openhands" / "services.json"
    path.parent.mkdir()
    path.write_text(content)

    result = await manager.reconcile(uuid4(), working_dir)

    assert result.services == []
    assert result.error is not None
    assert result.error.startswith("Invalid .openhands/services.json")
    assert problem in result.error


async def test_no_file_means_no_services_and_no_error(manager, working_dir):
    assert await manager.reconcile(uuid4(), working_dir) == PreviewServices(services=[])


async def test_invalid_file_stops_services_that_were_running(manager, working_dir):
    conversation_id = uuid4()
    _declare(working_dir, _sleeper("a"))
    await manager.reconcile(conversation_id, working_dir)
    pids = await _pids(working_dir, "a")

    (working_dir / ".openhands" / "services.json").write_text("{")
    result = await manager.reconcile(conversation_id, working_dir)

    assert result.services == [] and result.error
    await _all_dead(pids)


async def test_service_serves_on_its_port_and_logs_it(manager, working_dir):
    conversation_id = uuid4()
    _declare(working_dir, ("web", HTTP_SERVER))
    (working_dir / "index.html").write_text("hello preview")

    await manager.reconcile(conversation_id, working_dir)
    web = await _service(manager, conversation_id, working_dir, "web", "running")

    assert web.worker == "WORKER_1"
    async with httpx.AsyncClient() as client:
        response = await client.get(f"http://127.0.0.1:{web.port}/index.html")
    assert response.text == "hello preview"
    log_dir = working_dir / ".openhands" / "services"
    first_line = (log_dir / "web.log").read_text().splitlines()[0]
    assert f"port {web.port} (WORKER_1)" in first_line
    assert (log_dir / ".gitignore").read_text() == "*\n"


async def test_worker_ports_go_in_order_and_run_out(working_dir, tmp_path):
    manager = _manager(_workers(2))
    first, second = uuid4(), uuid4()
    other_dir = tmp_path / "other"
    other_dir.mkdir()
    _declare(working_dir, _sleeper("a"), _sleeper("b"), _sleeper("c"))
    _declare(other_dir, _sleeper("a"))
    try:
        result = await manager.reconcile(first, working_dir)
        other = await manager.reconcile(second, other_dir)

        assert [(s.name, s.worker) for s in result.services] == [
            ("a", "WORKER_1"),
            ("b", "WORKER_2"),
            ("c", None),
        ]
        assert result.services[2].status == "failed"
        assert result.services[2].error == "no port left"
        assert result.services[2].port is None
        assert other.services[0].error == "no port left"

        # Removing a service frees its WORKER port for the next reconcile.
        _declare(working_dir, _sleeper("a"), _sleeper("c"))
        result = await manager.reconcile(first, working_dir)
        assert [(s.name, s.worker) for s in result.services] == [
            ("a", "WORKER_1"),
            ("c", "WORKER_2"),
        ]
    finally:
        await manager.close()


async def test_worker_ports_come_from_the_environment(monkeypatch, working_dir):
    ports = [_free_port() for _ in range(3)]
    monkeypatch.setenv("WORKER_10", str(ports[2]))
    monkeypatch.setenv("WORKER_2", str(ports[1]))
    monkeypatch.setenv("WORKER_1", str(ports[0]))
    manager = PreviewServiceManager()
    _declare(working_dir, _sleeper("a"), _sleeper("b"), _sleeper("c"))
    try:
        result = await manager.reconcile(uuid4(), working_dir)
    finally:
        await manager.close()

    assert [(s.worker, s.port) for s in result.services] == [
        ("WORKER_1", ports[0]),
        ("WORKER_2", ports[1]),
        ("WORKER_10", ports[2]),
    ]


async def test_local_ports_are_unique_per_conversation_and_skip_busy_ones(tmp_path):
    manager = _manager(PortPool({}))
    dirs = [tmp_path / name for name in ("one", "two")]
    for path in dirs:
        path.mkdir()
        _declare(path, _sleeper("game"))
    # The lowest free port, taken by something else before the services start.
    reserved = PortPool({}).take((uuid4(), "x"))
    assert reserved is not None
    busy_port = reserved[0]
    busy = socket.socket()
    try:
        busy.bind(("127.0.0.1", busy_port))
        busy.listen()
        ports = [
            (await manager.reconcile(uuid4(), path)).services[0].port for path in dirs
        ]
    finally:
        busy.close()
        await manager.close()

    assert None not in ports and len(set(ports)) == 2
    assert busy_port not in ports
    assert all(p is not None and 12000 <= p < 13000 for p in ports)


async def test_crash_loop_backs_off_then_gives_up(manager, working_dir):
    conversation_id = uuid4()
    _declare(working_dir, ("crash", "echo boom; exit 3"))

    await manager.reconcile(conversation_id, working_dir)
    crash = await _service(manager, conversation_id, working_dir, "crash", "failed")

    assert crash.last_exit_code == 3
    assert crash.restarts == 2
    assert crash.error is not None and "3 times in a row" in crash.error
    log = (working_dir / ".openhands" / "services" / "crash.log").read_text()
    assert log.splitlines().count("boom") == 3
    assert "restarting in 0.05s" in log and "restarting in 0.1s" in log


async def test_exited_service_is_restarted(manager, working_dir):
    conversation_id = uuid4()
    _declare(
        working_dir,
        ("web", f"test -f started || {{ touch started; exit 1; }}; exec {HTTP_SERVER}"),
    )

    await manager.reconcile(conversation_id, working_dir)
    web = await _service(manager, conversation_id, working_dir, "web", "running")

    assert (web.restarts, web.last_exit_code) == (1, 1)


async def test_start_retries_a_failed_service(manager, working_dir):
    conversation_id = uuid4()
    _declare(working_dir, ("web", f"test -f fixed || exit 2; exec {HTTP_SERVER}"))
    await manager.reconcile(conversation_id, working_dir)
    await _service(manager, conversation_id, working_dir, "web", "failed")

    (working_dir / "fixed").touch()
    await manager.reconcile(conversation_id, working_dir)

    web = await _service(manager, conversation_id, working_dir, "web", "running")
    assert web.restarts == 0


async def test_changed_command_restarts_on_the_same_port(manager, working_dir):
    conversation_id = uuid4()
    _declare(working_dir, _sleeper("a"))
    before = (await manager.reconcile(conversation_id, working_dir)).services[0]
    old_pids = await _pids(working_dir, "a")

    _declare(working_dir, ("a", f"{SLEEPER.format(name='a2')} # changed"))
    after = (await manager.reconcile(conversation_id, working_dir)).services[0]

    await _all_dead(old_pids)
    assert all(map(_alive, await _pids(working_dir, "a2")))
    assert after.port == before.port and after.command.endswith("# changed")


async def test_unchanged_service_is_left_running(manager, working_dir):
    conversation_id = uuid4()
    _declare(working_dir, _sleeper("a"))
    await manager.reconcile(conversation_id, working_dir)
    pids = await _pids(working_dir, "a")

    await manager.reconcile(conversation_id, working_dir)

    assert (await _pids(working_dir, "a")) == pids
    assert all(map(_alive, pids))


async def test_removed_service_is_stopped(manager, working_dir):
    conversation_id = uuid4()
    _declare(working_dir, _sleeper("a"), _sleeper("b"))
    await manager.reconcile(conversation_id, working_dir)
    a_pids, b_pids = await _pids(working_dir, "a"), await _pids(working_dir, "b")

    _declare(working_dir, _sleeper("b"))
    started = time.monotonic()
    result = await manager.reconcile(conversation_id, working_dir)

    # SIGTERM reaches the whole group, so no SIGKILL escalation was needed.
    assert time.monotonic() - started < 3
    assert [s.name for s in result.services] == ["b"]
    await _all_dead(a_pids)
    assert all(map(_alive, b_pids))


async def test_close_stops_everything_and_starts_nothing_after(tmp_path):
    manager = _manager()
    dirs = [tmp_path / name for name in ("one", "two")]
    pids = []
    for path in dirs:
        path.mkdir()
        _declare(path, _sleeper("a"))
        await manager.reconcile(uuid4(), path)
        pids += await _pids(path, "a")

    await manager.close()

    await _all_dead(pids)
    late_dir = tmp_path / "late"
    late_dir.mkdir()
    _declare(late_dir, _sleeper("a"))
    late = await manager.reconcile(uuid4(), late_dir)
    assert [s.status for s in late.services] == ["stopped"]
    assert not (late_dir / "pids-a").exists()


async def test_run_watcher_starts_a_service_declared_mid_run(manager, working_dir):
    conversation_id = uuid4()
    run = asyncio.create_task(asyncio.sleep(30))
    manager.watch_run(conversation_id, working_dir, run)
    await asyncio.sleep(0.2)

    _declare(working_dir, _sleeper("a"))

    await _service(manager, conversation_id, working_dir, "a", "running", "starting")
    assert not run.done()
    run.cancel()


async def test_run_end_retries_services_that_failed_during_the_run(working_dir):
    # The poll never comes round again during the run, and services.json does
    # not change: only the end-of-run reconcile can restart the service.
    manager = _manager(poll_interval=3600)
    conversation_id = uuid4()
    _declare(working_dir, ("web", f"test -f fixed || exit 2; exec {HTTP_SERVER}"))
    gate = asyncio.Event()
    run = asyncio.create_task(gate.wait())
    try:
        manager.watch_run(conversation_id, working_dir, run)
        await _service(manager, conversation_id, working_dir, "web", "failed")
        (working_dir / "fixed").touch()

        gate.set()

        await _service(manager, conversation_id, working_dir, "web", "running")
    finally:
        await manager.close()


# Through the conversation service and the REST routes.


@pytest_asyncio.fixture
async def conversation_service(tmp_path: Path) -> AsyncIterator[ConversationService]:
    persist = tmp_path / "persist"
    persist.mkdir()
    async with ConversationService(
        conversations_dir=persist, preview_services=_manager()
    ) as service:
        yield service


@pytest_asyncio.fixture
async def client(conversation_service) -> AsyncIterator[httpx.AsyncClient]:
    app = FastAPI()
    add_domain_error_handler(app)
    install_test_context(app, conversation_service=conversation_service)
    app.include_router(preview_services_router, prefix="/api")
    app.dependency_overrides[get_conversation_service] = lambda: conversation_service
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        yield client


async def _start_conversation(service: ConversationService, working_dir: Path):
    info, _ = await service.start_conversation(
        StartConversationRequest(
            agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
            workspace=LocalWorkspace(working_dir=str(working_dir)),
        )
    )
    return info.id


async def test_get_lists_declared_services_without_starting_them(
    conversation_service, client, working_dir
):
    conversation_id = await _start_conversation(conversation_service, working_dir)
    _declare(working_dir, _sleeper("a"))

    for _ in range(2):
        response = await client.get(f"/api/conversations/{conversation_id}/services")
        assert response.status_code == 200
        assert response.json() == {
            "services": [
                {
                    "name": "a",
                    "command": SLEEPER.format(name="a"),
                    "port": None,
                    "worker": None,
                    "status": "stopped",
                    "restarts": 0,
                    "last_exit_code": None,
                    "error": None,
                }
            ],
            "error": None,
        }
    await asyncio.sleep(0.2)
    assert not (working_dir / "pids-a").exists()
    assert not (working_dir / ".openhands" / "services").exists()


async def test_routes_404_for_an_unknown_conversation(client):
    unknown = uuid4()
    assert (
        await client.post(f"/api/conversations/{unknown}/services/start")
    ).status_code == 404
    assert (
        await client.get(f"/api/conversations/{unknown}/services")
    ).status_code == 404


async def test_start_route_then_delete_kills_the_process_group(
    conversation_service, client, working_dir
):
    conversation_id = await _start_conversation(conversation_service, working_dir)
    _declare(working_dir, _sleeper("a"))

    response = await client.post(f"/api/conversations/{conversation_id}/services/start")
    assert response.status_code == 200
    assert response.json()["services"][0]["worker"] == "WORKER_1"
    pids = await _pids(working_dir, "a")
    assert all(map(_alive, pids))

    assert await conversation_service.delete_conversation(conversation_id)

    await _all_dead(pids)


async def test_shutdown_kills_every_service(tmp_path, working_dir):
    persist = tmp_path / "persist"
    persist.mkdir()
    async with ConversationService(
        conversations_dir=persist, preview_services=_manager()
    ) as service:
        conversation_id = await _start_conversation(service, working_dir)
        _declare(working_dir, _sleeper("a"))
        await service.preview_services.reconcile(conversation_id, working_dir)
        pids = await _pids(working_dir, "a")

    await _all_dead(pids)


async def test_server_boot_starts_no_service(tmp_path, working_dir):
    persist = tmp_path / "persist"
    persist.mkdir()
    async with ConversationService(conversations_dir=persist) as service:
        conversation_id = await _start_conversation(service, working_dir)
    _declare(working_dir, _sleeper("a"))

    async with ConversationService(
        conversations_dir=persist, preview_services=_manager()
    ) as service:
        await asyncio.sleep(0.3)
        result = await service.preview_services.status(conversation_id, working_dir)

    assert [s.status for s in result.services] == ["stopped"]
    assert not (working_dir / "pids-a").exists()


async def test_agent_run_starts_a_service_declared_during_the_run(
    conversation_service, working_dir
):
    llm_latency = 5.0
    info = await start_conversation_with_test_llm(
        conversation_service,
        parent_llm=SlowTestLLM.from_messages(
            [text_message("done")], latency_s=llm_latency
        ),
        workspace_dir=str(working_dir),
        usage_id="preview-run",
    )
    event_service = await conversation_service.get_event_service(info.id)
    assert event_service is not None

    started = time.monotonic()
    await event_service.run()
    _declare(working_dir, _sleeper("a"))
    pids = await _pids(working_dir, "a")

    # Up while the agent is still waiting for its model, i.e. in the same turn.
    assert time.monotonic() - started < llm_latency
    await event_service.wait_for_run_completion(timeout=30)
    assert all(map(_alive, pids))
