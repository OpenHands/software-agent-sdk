"""Tests for bash_service.py."""

import asyncio
import contextlib
import logging
import sys
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from openhands.agent_server import bash_router as bash_router_module
from openhands.agent_server.api import add_domain_error_handler
from openhands.agent_server.bash_service import BashEventService
from openhands.agent_server.config import Config
from openhands.agent_server.models import BashCommand, BashEventSortOrder, BashOutput
from openhands.agent_server.server_details_router import (
    mark_initialization_complete,
    server_details_router,
)
from openhands.sdk.utils.cipher import FERNET_TOKEN_PREFIX, Cipher
from tests.agent_server.conftest import install_test_context


@pytest_asyncio.fixture
async def bash_service(tmp_path: Path) -> AsyncIterator[BashEventService]:
    service = BashEventService(bash_events_dir=tmp_path / "bash_events")
    async with service:
        yield service


@pytest_asyncio.fixture
async def client(bash_service: BashEventService) -> AsyncIterator[httpx.AsyncClient]:
    app = FastAPI()
    add_domain_error_handler(app)
    install_test_context(app, Config(), bash_event_service=bash_service)
    app.include_router(server_details_router)
    app.include_router(bash_router_module.bash_router, prefix="/api")
    mark_initialization_complete()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as ac:
        yield ac


@pytest.mark.timeout(30)
async def test_bash_timeout_runs_sigterm_trap(
    client: httpx.AsyncClient,
    bash_service: BashEventService,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    marker = tmp_path / "cleanup_ran"
    secret = "ghp_" + "a" * 36
    caplog.set_level(logging.DEBUG)
    resp = await client.post(
        "/api/bash/start_bash_command",
        json={
            "command": (
                f"LEAK_TEST={secret}; trap 'touch {marker}; exit 0' TERM; sleep 30"
            ),
            "timeout": 1,
        },
    )
    assert resp.status_code == 200, resp.text
    cmd_id = UUID(resp.json()["id"])

    # Wait for the timeout to fire and the process to be reaped.
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        items = (
            await client.get(
                "/api/bash/bash_events/search",
                params={"command_id__eq": str(cmd_id)},
            )
        ).json()["items"]
        if any(
            e["kind"] == "BashOutput" and e.get("exit_code") is not None for e in items
        ):
            break
        await asyncio.sleep(0.1)
    else:
        pytest.fail(f"command {cmd_id} did not finish")

    await asyncio.sleep(0.2)  # let the trap's filesystem write land
    assert marker.exists(), "SIGTERM trap did not run; cleanup skipped."
    assert "Command timed out" in caplog.text
    assert secret not in caplog.text


posix_only = pytest.mark.skipif(
    sys.platform == "win32",
    reason="Stop tests need the Unix process-group backend.",
)


async def _wait_for_command_exit(
    client: httpx.AsyncClient, cmd_id: UUID, deadline: float = 8.0
) -> list[dict]:
    """Poll bash events until the command publishes a terminal output."""
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        items = (
            await client.get(
                "/api/bash/bash_events/search",
                params={"command_id__eq": str(cmd_id)},
            )
        ).json()["items"]
        if any(
            e["kind"] == "BashOutput" and e.get("exit_code") is not None for e in items
        ):
            return items
        await asyncio.sleep(0.1)
    raise AssertionError(f"command {cmd_id} did not finish")


@posix_only
@pytest.mark.timeout(30)
async def test_stop_bash_command_terminates_group_and_records_output(
    client: httpx.AsyncClient,
    tmp_path: Path,
):
    marker = tmp_path / "stop_cleanup_ran"
    ready = tmp_path / "shell_ready"
    resp = await client.post(
        "/api/bash/start_bash_command",
        json={
            "command": (f"trap 'touch {marker}; exit 0' TERM; touch {ready}; sleep 30"),
            "timeout": 60,
        },
    )
    assert resp.status_code == 200, resp.text
    cmd_id = resp.json()["id"]

    # Wait until the shell has installed its TERM trap: stopping earlier
    # would signal a shell that cannot run cleanup yet.
    ready_deadline = time.monotonic() + 10
    while not ready.exists():
        assert time.monotonic() < ready_deadline, "shell never became ready"
        await asyncio.sleep(0.1)

    stop = await client.post(f"/api/bash/bash_commands/{cmd_id}/stop")
    assert stop.status_code == 200, stop.text
    assert stop.json() == {"success": True}

    items = await _wait_for_command_exit(client, UUID(cmd_id))
    assert any(e.get("exit_code") is not None for e in items)

    await asyncio.sleep(0.2)  # let the trap's filesystem write land
    assert marker.exists(), "SIGTERM trap did not run; stop skipped escalation."


@posix_only
@pytest.mark.timeout(30)
async def test_stop_bash_command_terminates_descendants(
    client: httpx.AsyncClient,
):
    """A background child holding the pipes must die with the group.

    With a pid-only kill the surviving child would keep stdout open and
    the command would never publish a terminal output; only a process
    group signal finishes promptly.
    """
    resp = await client.post(
        "/api/bash/start_bash_command",
        json={"command": "sleep 60 & sleep 45", "timeout": 120},
    )
    assert resp.status_code == 200, resp.text
    cmd_id = resp.json()["id"]

    stop = await client.post(f"/api/bash/bash_commands/{cmd_id}/stop")
    assert stop.status_code == 200, stop.text

    items = await _wait_for_command_exit(client, UUID(cmd_id))
    assert any(e.get("exit_code") is not None for e in items)


@posix_only
@pytest.mark.timeout(30)
async def test_stop_bash_command_leaves_concurrent_command_running(
    client: httpx.AsyncClient,
):
    first = (
        await client.post(
            "/api/bash/start_bash_command",
            json={"command": "sleep 30", "timeout": 60},
        )
    ).json()["id"]
    second = (
        await client.post(
            "/api/bash/start_bash_command",
            json={"command": "sleep 30", "timeout": 60},
        )
    ).json()["id"]

    stop = await client.post(f"/api/bash/bash_commands/{first}/stop")
    assert stop.status_code == 200, stop.text
    await _wait_for_command_exit(client, UUID(first))

    others = (
        await client.get(
            "/api/bash/bash_events/search",
            params={"command_id__eq": second},
        )
    ).json()["items"]
    assert not any(
        e["kind"] == "BashOutput" and e.get("exit_code") is not None for e in others
    ), "concurrent command was affected by the stop"

    stop_second = await client.post(f"/api/bash/bash_commands/{second}/stop")
    assert stop_second.status_code == 200, stop_second.text
    await _wait_for_command_exit(client, UUID(second))


@posix_only
@pytest.mark.timeout(30)
async def test_stop_bash_command_idempotent_for_finished_and_unknown(
    client: httpx.AsyncClient,
):
    unknown = await client.post(f"/api/bash/bash_commands/{uuid4()}/stop")
    assert unknown.status_code == 404, unknown.text

    cmd_id = (
        await client.post(
            "/api/bash/start_bash_command",
            json={"command": "echo hi", "timeout": 10},
        )
    ).json()["id"]
    await _wait_for_command_exit(client, UUID(cmd_id))

    for _ in range(2):
        stop = await client.post(f"/api/bash/bash_commands/{cmd_id}/stop")
        assert stop.status_code == 200, stop.text


async def test_bash_execution_error_log_omits_command(
    bash_service: BashEventService,
    caplog: pytest.LogCaptureFixture,
):
    secret = "ghp_" + "e" * 36
    caplog.set_level(logging.DEBUG)
    command = BashCommand(command=f"printf '{secret}'")
    failure = RuntimeError(f"failed to start command containing {secret}")

    with patch(
        "openhands.agent_server.bash_service.asyncio.create_subprocess_shell",
        new=AsyncMock(side_effect=failure),
    ):
        await bash_service._execute_bash_command(command)

    assert "Error executing bash command" in caplog.text
    assert secret not in caplog.text


@posix_only
@pytest.mark.timeout(30)
async def test_close_cancelling_pending_stop_reaps_process_group(tmp_path: Path):
    """Closing while a pending stop is escalating must still SIGKILL and reap."""
    import os

    from openhands.agent_server.models import ExecuteBashRequest

    service = BashEventService(bash_events_dir=tmp_path / "bash_events")
    allow_spawn = asyncio.Event()
    spawned_processes: list[asyncio.subprocess.Process] = []
    ready_file = tmp_path / "trap_ready"
    stop_in_wait = asyncio.Event()

    real_create = asyncio.create_subprocess_shell
    real_stop = service.stop_bash_command

    async def gated_create(*args, **kwargs):
        await allow_spawn.wait()
        proc = await real_create(*args, **kwargs)
        spawned_processes.append(proc)
        # Wait until the shell has installed its SIGTERM trap before
        # stop_bash_command sends SIGTERM.
        deadline = time.monotonic() + 5.0
        while not ready_file.exists() and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        return proc

    async def tracked_stop(command_id: UUID) -> bool:
        stop_in_wait.set()
        return await real_stop(command_id)

    try:
        with (
            patch(
                "openhands.agent_server.bash_service.asyncio.create_subprocess_shell",
                side_effect=gated_create,
            ),
            patch.object(service, "stop_bash_command", side_effect=tracked_stop),
        ):
            # Ignore SIGTERM so stop_bash_command blocks in the 1s grace wait.
            cmd, _task = await service.start_bash_command(
                ExecuteBashRequest(
                    command=f"trap '' TERM; touch {ready_file}; sleep 30",
                    timeout=60,
                )
            )
            assert await service.stop_bash_command(cmd.id) is True
            stop_in_wait.clear()
            allow_spawn.set()
            await stop_in_wait.wait()
            # Give stop_bash_command a moment to enter its 1s SIGTERM wait.
            await asyncio.sleep(0.1)

            await service.close()

        assert len(spawned_processes) == 1
        proc = spawned_processes[0]
        assert proc.returncode is not None
        with pytest.raises(ProcessLookupError):
            os.kill(proc.pid, 0)
    finally:
        for proc in spawned_processes:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, 9)
                await proc.wait()


@posix_only
@pytest.mark.timeout(30)
async def test_close_cancelling_running_command_reaps_process_group(tmp_path: Path):
    """Closing while a command is running must SIGKILL and reap its process group."""
    import os

    from openhands.agent_server.models import ExecuteBashRequest

    service = BashEventService(bash_events_dir=tmp_path / "bash_events")
    spawned_processes: list[asyncio.subprocess.Process] = []
    spawned = asyncio.Event()
    real_create = asyncio.create_subprocess_shell

    async def tracked_create(*args, **kwargs):
        proc = await real_create(*args, **kwargs)
        spawned_processes.append(proc)
        spawned.set()
        return proc

    try:
        with patch(
            "openhands.agent_server.bash_service.asyncio.create_subprocess_shell",
            side_effect=tracked_create,
        ):
            await service.start_bash_command(
                ExecuteBashRequest(command="sleep 30 & wait", timeout=60)
            )
            await spawned.wait()
            await service.close()

        assert len(spawned_processes) == 1
        proc = spawned_processes[0]
        assert proc.returncode is not None
        assert not service._tasks
        assert not service._processes
        with pytest.raises(ProcessLookupError):
            os.kill(proc.pid, 0)
    finally:
        for proc in spawned_processes:
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, 9)
                await proc.wait()


@pytest.mark.timeout(30)
async def test_start_bash_command_closed_during_pubsub_does_not_spawn(tmp_path: Path):
    """If close() runs while start_bash_command awaits pub_sub, no task is spawned."""
    from openhands.agent_server.models import ExecuteBashRequest

    service = BashEventService(bash_events_dir=tmp_path / "bash_events")
    orig_call = type(service._pub_sub).__call__

    async def closing_pub_sub(event):
        await orig_call(service._pub_sub, event)
        await service.close()

    with (
        patch.object(type(service._pub_sub), "__call__", side_effect=closing_pub_sub),
        patch(
            "openhands.agent_server.bash_service.asyncio.create_subprocess_shell"
        ) as mock_spawn,
    ):
        with pytest.raises(RuntimeError, match="closed"):
            await service.start_bash_command(
                ExecuteBashRequest(command="echo should-not-run", timeout=10)
            )

    mock_spawn.assert_not_called()
    assert not service._tasks
    assert not service._processes


# ---------------------------------------------------------------------------
# search_bash_events
# ---------------------------------------------------------------------------


async def test_search_bash_events_filters_and_paginates(tmp_path: Path):
    service = BashEventService(bash_events_dir=tmp_path / "bash_events")
    command_id = uuid4()
    other_command_id = uuid4()

    command = BashCommand(command="echo target", id=command_id, timestamp=_OLD)
    output_0 = BashOutput(
        command_id=command_id,
        order=0,
        stdout="first",
        timestamp=_OLD.replace(microsecond=1),
    )
    output_1 = BashOutput(
        command_id=command_id,
        order=1,
        stdout="second",
        timestamp=_OLD.replace(microsecond=2),
    )
    other_output = BashOutput(
        command_id=other_command_id,
        order=0,
        stdout="other",
        timestamp=_OLD.replace(microsecond=3),
    )
    for event in (command, output_0, output_1, other_output):
        service._save_event_to_file(event)

    first_page = await service.search_bash_events(
        kind__eq="BashOutput",
        command_id__eq=command_id,
        sort_order=BashEventSortOrder.TIMESTAMP,
        limit=1,
    )
    assert [event.id for event in first_page.items] == [output_0.id]
    assert first_page.next_page_id is not None

    second_page = await service.search_bash_events(
        kind__eq="BashOutput",
        command_id__eq=command_id,
        sort_order=BashEventSortOrder.TIMESTAMP,
        page_id=first_page.next_page_id,
        limit=10,
    )
    assert [event.id for event in second_page.items] == [output_1.id]
    assert second_page.next_page_id is None


async def test_search_bash_events_applies_order_gt_before_paging(tmp_path: Path):
    """``order__gt`` must filter before ``limit`` cuts the page (#4388)."""
    service = BashEventService(bash_events_dir=tmp_path / "bash_events")
    command_id = uuid4()
    outputs = [
        BashOutput(
            command_id=command_id,
            order=order,
            stdout=f"chunk {order}",
            timestamp=_OLD.replace(microsecond=order + 1),
        )
        for order in range(5)
    ]
    for output in outputs:
        service._save_event_to_file(output)

    async def search(page_id: str | None = None):
        return await service.search_bash_events(
            kind__eq="BashOutput",
            command_id__eq=command_id,
            order__gt=1,
            page_id=page_id,
            limit=2,
        )

    first_page = await search()
    assert [event.id for event in first_page.items] == [
        outputs[2].id,
        outputs[3].id,
    ]
    assert first_page.next_page_id is not None

    second_page = await search(first_page.next_page_id)
    assert [event.id for event in second_page.items] == [outputs[4].id]
    assert second_page.next_page_id is None


async def test_search_bash_events_no_cursor_when_rest_is_filtered(tmp_path: Path):
    """A full page whose remaining files are all filtered out has no cursor."""
    service = BashEventService(bash_events_dir=tmp_path / "bash_events")
    command_id = uuid4()
    other_command_id = uuid4()
    target = BashOutput(
        command_id=command_id,
        order=3,
        stdout="new",
        timestamp=_OLD.replace(microsecond=1),
    )
    service._save_event_to_file(target)
    # Older chunks of another command sort after the target but are filtered.
    for order in range(3):
        service._save_event_to_file(
            BashOutput(
                command_id=other_command_id,
                order=order,
                stdout="old",
                timestamp=_OLD.replace(microsecond=order + 2),
            )
        )

    page = await service.search_bash_events(kind__eq="BashOutput", order__gt=2, limit=1)
    assert [event.id for event in page.items] == [target.id]
    assert page.next_page_id is None


async def test_search_bash_events_runs_blocking_scan_off_event_loop(
    tmp_path: Path,
):
    service = BashEventService(bash_events_dir=tmp_path / "bash_events")
    service._save_event_to_file(BashCommand(command="echo ok"))

    with patch(
        "openhands.agent_server.bash_service.asyncio.to_thread",
        wraps=asyncio.to_thread,
    ) as to_thread:
        page = await service.search_bash_events(limit=10)

    assert len(page.items) == 1
    assert to_thread.call_count == 1
    assert to_thread.call_args.args[0] == service._search_bash_events_sync


async def test_get_bash_event_runs_blocking_scan_off_event_loop(tmp_path: Path):
    service = BashEventService(bash_events_dir=tmp_path / "bash_events")
    command = BashCommand(command="echo ok")
    service._save_event_to_file(command)

    with patch(
        "openhands.agent_server.bash_service.asyncio.to_thread",
        wraps=asyncio.to_thread,
    ) as to_thread:
        event = await service.get_bash_event(command.id.hex)

    assert event is not None
    assert event.id == command.id
    assert to_thread.call_count == 1
    assert to_thread.call_args.args[0] == service._get_bash_event_sync


async def test_concurrent_searches_serialize_filesystem_scans(tmp_path: Path):
    service = BashEventService(bash_events_dir=tmp_path / "bash_events")
    service._save_event_to_file(BashCommand(command="echo ok"))

    active = 0
    max_active = 0
    original_search = service._search_bash_events_sync

    def tracked_search(*args):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        try:
            # Keep the worker occupied long enough for all concurrent callers
            # to queue on the async semaphore.
            time.sleep(0.02)
            return original_search(*args)
        finally:
            active -= 1

    with patch.object(service, "_search_bash_events_sync", tracked_search):
        pages = await asyncio.gather(
            *(service.search_bash_events(limit=10) for _ in range(8))
        )

    assert all(len(page.items) == 1 for page in pages)
    assert max_active == 1


# ---------------------------------------------------------------------------
# delete_events_older_than
# ---------------------------------------------------------------------------

_OLD = datetime(2020, 1, 1, tzinfo=UTC)
_NEW = datetime(2022, 1, 1, tzinfo=UTC)
_CUTOFF = datetime(2021, 1, 1, tzinfo=UTC)


def test_delete_events_older_than_removes_old_keeps_new(tmp_path: Path):
    service = BashEventService(bash_events_dir=tmp_path / "bash_events")

    old_cmd = BashCommand(command="echo old", timestamp=_OLD)
    new_cmd = BashCommand(command="echo new", timestamp=_NEW)
    service._save_event_to_file(old_cmd)
    service._save_event_to_file(new_cmd)

    count = service.delete_events_older_than(_CUTOFF)

    assert count == 1
    remaining = service._get_event_files_by_pattern("*")
    assert len(remaining) == 1
    assert new_cmd.id.hex in remaining[0].name


def test_delete_events_older_than_empty_directory(tmp_path: Path):
    service = BashEventService(bash_events_dir=tmp_path / "bash_events")
    count = service.delete_events_older_than(_CUTOFF)
    assert count == 0


def test_delete_events_older_than_all_newer_are_skipped(tmp_path: Path):
    service = BashEventService(bash_events_dir=tmp_path / "bash_events")

    new_cmd = BashCommand(command="echo new", timestamp=_NEW)
    service._save_event_to_file(new_cmd)

    count = service.delete_events_older_than(_CUTOFF)

    assert count == 0
    assert len(service._get_event_files_by_pattern("*")) == 1


def test_delete_events_older_than_returns_correct_count(tmp_path: Path):
    service = BashEventService(bash_events_dir=tmp_path / "bash_events")

    for i in range(3):
        service._save_event_to_file(BashCommand(command=f"echo {i}", timestamp=_OLD))
    service._save_event_to_file(BashCommand(command="echo new", timestamp=_NEW))

    count = service.delete_events_older_than(_CUTOFF)

    assert count == 3
    assert len(service._get_event_files_by_pattern("*")) == 1


async def test_search_bash_events_timestamp_bounds_honor_utc_offset(
    tmp_path: Path,
):
    """A +02:00 bound selects the same events as its UTC spelling."""
    service = BashEventService(bash_events_dir=tmp_path / "bash_events")
    event = BashCommand(
        command="echo tz", timestamp=datetime(2021, 6, 1, 10, tzinfo=UTC)
    )
    service._save_event_to_file(event)
    plus_two = timezone(timedelta(hours=2))

    async def search(
        gte: datetime | None = None, lt: datetime | None = None
    ) -> list[UUID]:
        page = await service.search_bash_events(timestamp__gte=gte, timestamp__lt=lt)
        return [e.id for e in page.items]

    # 11:00+02:00 is 09:00Z (before the event); 12:30+02:00 is 10:30Z (after).
    before = datetime(2021, 6, 1, 11, tzinfo=plus_two)
    after = datetime(2021, 6, 1, 12, 30, tzinfo=plus_two)
    assert await search(gte=before) == [event.id]
    assert await search(lt=after) == [event.id]
    assert await search(gte=after) == []
    assert await search(lt=before) == []
    # A naive bound is still read as UTC.
    assert await search(gte=datetime(2021, 6, 1, 9)) == [event.id]
    assert await search(gte=datetime(2021, 6, 1, 11)) == []


# ---------------------------------------------------------------------------
# run_retention_cleanup_loop
# ---------------------------------------------------------------------------


@pytest.mark.timeout(5)
async def test_run_retention_cleanup_loop_purges_old_events(tmp_path: Path):
    service = BashEventService(bash_events_dir=tmp_path / "bash_events")

    # Write an event whose recorded timestamp is well in the past.
    service._save_event_to_file(BashCommand(command="echo old", timestamp=_OLD))
    assert len(service._get_event_files_by_pattern("*")) == 1

    # Run the loop with a 1-second retention window and a 50 ms tick so
    # the test doesn't have to wait for the default 60-second interval.
    task = asyncio.create_task(
        service.run_retention_cleanup_loop(retention_seconds=1, interval_seconds=0.05)
    )
    try:
        # Give the loop time to fire at least once.
        await asyncio.sleep(0.15)
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    assert len(service._get_event_files_by_pattern("*")) == 0, (
        "Old event file should have been purged by the retention loop"
    )


_SECRET_IN_COMMAND = "printf %s 'header.payload.signature' > /tmp/token"


def _only_file(directory: Path) -> Path:
    [path] = list(directory.iterdir())
    return path


@pytest.mark.asyncio
async def test_event_files_are_encrypted_at_rest_with_a_cipher(tmp_path: Path):
    """With a cipher, nothing of a command or its output is readable on the
    volume; the service still serves the event."""
    events_dir = tmp_path / "bash_events"
    service = BashEventService(bash_events_dir=events_dir, cipher=Cipher("k" * 32))
    command = BashCommand(command=_SECRET_IN_COMMAND)
    output = BashOutput(command_id=command.id, stdout="ghp_" + "a" * 36)

    service._save_event_to_file(command)
    service._save_event_to_file(output)

    for path in events_dir.iterdir():
        text = path.read_text()
        assert text.startswith(FERNET_TOKEN_PREFIX)
        assert "header.payload.signature" not in text
        assert "ghp_" not in text
    loaded = await service.get_bash_event(command.id.hex)
    assert isinstance(loaded, BashCommand)
    assert loaded.command == _SECRET_IN_COMMAND
    loaded_output = await service.get_bash_event(output.id.hex)
    assert isinstance(loaded_output, BashOutput)
    assert loaded_output.stdout == output.stdout


@pytest.mark.asyncio
async def test_plaintext_event_files_from_before_encryption_still_load(
    tmp_path: Path,
):
    events_dir = tmp_path / "bash_events"
    command = BashCommand(command="echo ok")
    BashEventService(bash_events_dir=events_dir)._save_event_to_file(command)
    assert _only_file(events_dir).read_text().startswith("{")

    service = BashEventService(bash_events_dir=events_dir, cipher=Cipher("k" * 32))

    loaded = await service.get_bash_event(command.id.hex)
    assert isinstance(loaded, BashCommand)
    assert loaded.command == "echo ok"


@pytest.mark.asyncio
async def test_event_files_survive_a_key_rotation(tmp_path: Path):
    """A resume rotates the session key and keeps the old one as a previous
    key, so events written before the rotation still read."""
    events_dir = tmp_path / "bash_events"
    command = BashCommand(command="echo ok")
    BashEventService(
        bash_events_dir=events_dir, cipher=Cipher("old-key" * 5)
    )._save_event_to_file(command)

    service = BashEventService(
        bash_events_dir=events_dir,
        cipher=Cipher("new-key" * 5, previous_keys=["old-key" * 5]),
    )

    loaded = await service.get_bash_event(command.id.hex)
    assert isinstance(loaded, BashCommand)


@pytest.mark.asyncio
async def test_encrypted_event_file_is_skipped_without_a_usable_key(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    """No cipher, or the wrong key: the file is reported and skipped, never
    raised on and never served as garbage."""
    events_dir = tmp_path / "bash_events"
    command = BashCommand(command="echo ok")
    BashEventService(
        bash_events_dir=events_dir, cipher=Cipher("k" * 32)
    )._save_event_to_file(command)

    caplog.set_level(logging.ERROR)
    without_cipher = BashEventService(bash_events_dir=events_dir)
    assert await without_cipher.get_bash_event(command.id.hex) is None
    wrong_key = BashEventService(bash_events_dir=events_dir, cipher=Cipher("x" * 32))
    assert await wrong_key.get_bash_event(command.id.hex) is None
    assert "no cipher is configured" in caplog.text
    assert "does not decrypt with any key" in caplog.text
