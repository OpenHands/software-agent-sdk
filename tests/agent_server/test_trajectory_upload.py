import asyncio
import json
import sqlite3
import time
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest

from openhands.agent_server import trajectory_upload
from openhands.agent_server.trajectory_upload import (
    CLOUD_URL_ENV,
    TrajectoryUploader,
)
from openhands.sdk.trajectory import journal as trajectory_journal
from openhands.sdk.trajectory.capture import TrajectoryCapture
from openhands.sdk.trajectory.journal import (
    SPOOL_ENV,
    iter_rows,
    last_row,
)
from tests.agent_server import trajectory_receiver
from tests.agent_server.trajectory_receiver import Receiver
from tests.sdk.trajectory.support import (
    journals,
    kinds,
    message_event,
    rows,
    started_journal,
    wait_for,
)


@pytest.fixture
def spool(tmp_path, monkeypatch):
    path = tmp_path / "spool"
    monkeypatch.setenv(SPOOL_ENV, str(path))
    monkeypatch.setenv(CLOUD_URL_ENV, "http://cloud.test/api/v1/webhooks")
    monkeypatch.setattr(trajectory_upload, "_SCAN_SECONDS", 0.02)
    return path


@pytest.fixture
def receiver():
    return Receiver()


def capture(conversation_id: UUID, messages: int, *, close: bool = True):
    opened = TrajectoryCapture.for_conversation(str(conversation_id), resumed=False)
    assert opened is not None
    for index in range(messages):
        opened.event(message_event(f"message {index}"))
    if close:
        opened.close()
    return opened


def journal(spool: Path, conversation_id: UUID) -> Path:
    return started_journal(spool, conversation_id)


async def until(condition, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.02)


def start(receiver: Receiver) -> TrajectoryUploader:
    uploader = TrajectoryUploader.start("session-key", transport=receiver.transport)
    assert uploader is not None
    return uploader


async def test_delivers_a_capture_and_deletes_it_after_capture_end(spool, receiver):
    conversation_id = uuid4()
    capture(conversation_id, 3)
    path = journal(spool, conversation_id)
    expected = [row + b"\n" for row in iter_rows(path)]
    key = f"{conversation_id.hex}/{path.stem}"

    uploader = start(receiver)
    try:
        await until(lambda: not path.exists())
    finally:
        await uploader.close()

    assert receiver.captures[key].rows() == expected
    assert receiver.requests[0] == ("GET", key, None)
    assert [method for method, _, _ in receiver.requests[1:]] == ["POST"]
    assert not path.with_suffix(".lock").exists()
    assert path.parent.is_dir()


async def test_open_capture_waits_for_a_boundary_and_is_kept(spool, receiver):
    conversation_id = uuid4()
    open_capture = capture(conversation_id, 2, close=False)
    path = journal(spool, conversation_id)
    uploader = start(receiver)
    try:
        await asyncio.sleep(0.5)
        assert [method for method, _, _ in receiver.requests] == ["GET"]
        open_capture.close()
        key = f"{conversation_id.hex}/{path.stem}"
        await until(lambda: receiver.captures[key].acked_through == 4)
    finally:
        await uploader.close()


async def test_lost_ack_is_resent_and_matched(spool, receiver):
    conversation_id = uuid4()
    capture(conversation_id, 2)
    path = journal(spool, conversation_id)
    key = f"{conversation_id.hex}/{path.stem}"
    receiver.faults.extend([httpx.Response(200, json={"acked_through": 0}), "lose_ack"])

    uploader = start(receiver)
    try:
        await until(lambda: not path.exists())
    finally:
        await uploader.close()

    posts = [first for method, _, first in receiver.requests if method == "POST"]
    assert posts == [1, 1]
    assert receiver.captures[key].acked_through == 4
    assert len(receiver.captures[key].segments) == 1


async def test_restart_resumes_from_the_acknowledged_row(spool, receiver, monkeypatch):
    monkeypatch.setattr(trajectory_upload, "_MAX_ROWS", 2)
    conversation_id = uuid4()
    capture(conversation_id, 4)
    path = journal(spool, conversation_id)
    key = f"{conversation_id.hex}/{path.stem}"
    receiver.captures[key].segments[(1, 2)] = b"".join(
        row + b"\n" for row in list(iter_rows(path))[:2]
    )
    receiver.captures[key].acked_through = 2

    uploader = start(receiver)
    try:
        await until(lambda: not path.exists())
    finally:
        await uploader.close()

    posts = [first for method, _, first in receiver.requests if method == "POST"]
    assert posts == [3, 5]
    assert receiver.captures[key].acked_through == 6


async def test_conflict_resyncs_to_the_receivers_head(spool, receiver):
    conversation_id = uuid4()
    capture(conversation_id, 1)
    path = journal(spool, conversation_id)
    key = f"{conversation_id.hex}/{path.stem}"
    receiver.faults.append(httpx.Response(200, json={"acked_through": 0}))
    receiver.captures[key].segments[(1, 2)] = b"".join(
        row + b"\n" for row in list(iter_rows(path))[:2]
    )
    receiver.captures[key].acked_through = 2

    uploader = start(receiver)
    try:
        await until(lambda: not path.exists())
    finally:
        await uploader.close()

    posts = [first for method, _, first in receiver.requests if method == "POST"]
    assert posts == [1, 3]


async def test_gone_deletes_an_ended_journal_without_sending_it(spool, receiver):
    conversation_id = uuid4()
    capture(conversation_id, 1)
    path = journal(spool, conversation_id)
    receiver.faults.append(httpx.Response(410))

    uploader = start(receiver)
    try:
        await until(lambda: not path.exists())
        capture_again = uuid4()
        capture(capture_again, 1)
        delivered = journal(spool, capture_again)
        await until(lambda: not delivered.exists())
    finally:
        await uploader.close()

    assert [key for _, key, _ in receiver.requests].count(
        f"{conversation_id.hex}/{path.stem}"
    ) == 1
    assert not path.with_suffix(".lock").exists()


async def test_gone_keeps_an_open_journal_until_it_ends(spool, receiver):
    conversation_id = uuid4()
    open_capture = capture(conversation_id, 2, close=False)
    path = journal(spool, conversation_id)
    receiver.faults.append(httpx.Response(410))

    uploader = start(receiver)
    try:
        await until(lambda: len(receiver.requests) == 1)
        await asyncio.sleep(0.3)
        assert path.exists()
        open_capture.close()
        await until(lambda: not path.exists())
    finally:
        await uploader.close()

    assert [method for method, _, _ in receiver.requests] == ["GET"]


async def test_cloud_ahead_sets_the_journal_aside_for_good(
    spool, receiver, monkeypatch, caplog
):
    conversation_id = uuid4()
    unfinished = capture(conversation_id, 2, close=False)
    path = journal(spool, conversation_id)
    wait_for(lambda: last_row(path)[0] == 3)
    write = trajectory_journal.Journal.write

    def no_end(self, rows):
        if any(row.kind == "capture_end" for row in rows):
            raise sqlite3.OperationalError("disk I/O error")
        write(self, rows)

    monkeypatch.setattr(trajectory_journal.Journal, "write", no_end)
    unfinished.close()
    monkeypatch.setattr(trajectory_journal.Journal, "write", write)
    key = f"{conversation_id.hex}/{path.stem}"
    receiver.captures[key].acked_through = 9

    uploader = start(receiver)
    try:
        await until(lambda: not path.exists())
    finally:
        await uploader.close()
    restarted = start(receiver)
    await asyncio.sleep(0.3)
    await restarted.close()
    resumed = TrajectoryCapture.for_conversation(str(conversation_id), resumed=True)
    assert resumed is not None
    resumed.close()

    assert [request[1] for request in receiver.requests].count(key) == 1
    assert "Cloud holds rows 1..9" in caplog.text
    held = path.with_name(f"{path.name}.held")
    assert [json.loads(row)["seq"] for row in iter_rows(held)] == [1, 2, 3]
    (new,) = journals(spool, conversation_id)
    assert new != path
    assert kinds(rows(new)) == ["capture_start", "capture_end"]


async def test_cloud_ahead_moves_a_live_writer_to_a_new_capture(
    spool, receiver, caplog
):
    conversation_id = uuid4()
    live = capture(conversation_id, 2, close=False)
    path = journal(spool, conversation_id)
    wait_for(lambda: last_row(path)[0] == 3)
    key = f"{conversation_id.hex}/{path.stem}"
    receiver.captures[key].acked_through = 9
    held = path.with_name(f"{path.name}.held")

    uploader = start(receiver)
    try:
        await until(held.exists)
        live.event(message_event("after"))
        live.close()
        await until(lambda: not list(spool.glob("*/*.sqlite3")))
    finally:
        await uploader.close()

    assert "Cloud holds rows 1..9" in caplog.text
    assert held.exists()
    (new_key,) = receiver.captures.keys() - {key}
    stored = [json.loads(row) for row in receiver.captures[new_key].rows()]
    assert kinds(stored) == [
        "capture_start",
        "capture_gap:journal_lost",
        "event",
        "capture_end",
    ]
    assert stored[1]["data"]["lost_capture_id"] == path.stem
    assert not path.with_suffix(".lock").exists()


async def test_uploader_leaves_corrupt_journals_to_the_writer(spool, receiver):
    conversation_id = uuid4()
    folder = spool / conversation_id.hex
    folder.mkdir(parents=True)
    broken = folder / f"{uuid4().hex}.sqlite3"
    broken.write_bytes(b"not a database" * 100)

    uploader = start(receiver)
    try:
        await until(lambda: len(receiver.requests) == 1)
        await asyncio.sleep(0.3)
    finally:
        await uploader.close()
    assert broken.exists()
    assert len(receiver.requests) == 1

    resumed = TrajectoryCapture.for_conversation(str(conversation_id), resumed=True)
    assert resumed is not None
    resumed.close()
    (new,) = journals(spool, conversation_id)
    assert kinds(rows(new)) == [
        "capture_start",
        "capture_gap:spool_lost",
        "capture_end",
    ]
    assert broken.with_name(f"{broken.name}.corrupt").exists()


async def test_failed_scan_does_not_stop_uploads(spool, receiver, monkeypatch):
    monkeypatch.setattr(trajectory_upload, "_CADENCE_SECONDS", 0.05)
    scan = trajectory_upload._journals
    calls = []

    def flaky(path):
        calls.append(path)
        if len(calls) == 1:
            raise PermissionError("spool unreadable")
        return scan(path)

    monkeypatch.setattr(trajectory_upload, "_journals", flaky)
    conversation_id = uuid4()
    capture(conversation_id, 1)
    path = journal(spool, conversation_id)

    uploader = start(receiver)
    try:
        await until(lambda: not path.exists())
    finally:
        await uploader.close()

    assert len(calls) > 1


@pytest.mark.parametrize("refusal", ["waf", "too_large"])
async def test_refused_row_is_sent_as_a_gap_and_the_rest_delivered(
    spool, receiver, monkeypatch, refusal
):
    marker = "blocked-by-the-edge"
    if refusal == "waf":
        receiver.waf_marker = marker.encode()
        refused, status = f"payload {marker} payload", 403
    else:
        monkeypatch.setattr(trajectory_receiver, "MAX_ROW_BYTES", 64 * 1024)
        refused, status = "x" * 100_000, 413
    conversation_id = uuid4()
    opened = TrajectoryCapture.for_conversation(str(conversation_id), resumed=False)
    assert opened is not None
    for text in ("before", refused, "after"):
        opened.event(message_event(text))
    opened.close()
    path = journal(spool, conversation_id)
    written = [row + b"\n" for row in iter_rows(path)]
    key = f"{conversation_id.hex}/{path.stem}"

    uploader = start(receiver)
    try:
        await until(lambda: not path.exists())
    finally:
        await uploader.close()

    stored = receiver.captures[key].rows()
    assert [json.loads(row)["seq"] for row in stored] == [1, 2, 3, 4, 5]
    assert stored[:2] + stored[3:] == written[:2] + written[3:]
    gap = json.loads(stored[2])
    assert (gap["kind"], gap["payloads"]) == ("capture_gap", {})
    assert gap["data"] == {
        "kind": "row_rejected",
        "error_type": None,
        "row_kind": "event",
        "status": status,
    }
    assert len(stored[2]) < 1024
    assert all(marker.encode() not in row for row in stored)


@pytest.mark.parametrize("status", [413, 422])
async def test_refused_gap_backs_off(spool, receiver, status):
    conversation_id = uuid4()
    capture(conversation_id, 1)
    path = journal(spool, conversation_id)
    receiver.faults.extend(
        [httpx.Response(200, json={"acked_through": 0}), *[httpx.Response(status)] * 3]
    )

    uploader = start(receiver)
    try:
        await until(lambda: len(receiver.requests) == 4)
        await asyncio.sleep(0.5)
    finally:
        await uploader.close()

    assert receiver.requests[1:] == [("POST", receiver.requests[0][1], 1)] * 3
    assert path.exists()


@pytest.mark.parametrize("status", [401, 429])
async def test_unauthorized_or_throttled_batch_is_retried_whole(
    spool, receiver, status
):
    conversation_id = uuid4()
    capture(conversation_id, 1)
    path = journal(spool, conversation_id)
    written = [row + b"\n" for row in iter_rows(path)]
    receiver.faults.extend(
        [
            httpx.Response(200, json={"acked_through": 0}),
            httpx.Response(status, headers={"Retry-After": "0"}),
        ]
    )

    uploader = start(receiver)
    try:
        await until(lambda: not path.exists())
    finally:
        await uploader.close()

    assert [first for method, _, first in receiver.requests] == [None, 1, 1]
    assert receiver.captures[f"{conversation_id.hex}/{path.stem}"].rows() == written


async def test_transient_errors_retry_and_honor_retry_after(spool, receiver):
    conversation_id = uuid4()
    capture(conversation_id, 1)
    path = journal(spool, conversation_id)
    receiver.faults.extend(
        [
            httpx.Response(503, headers={"Retry-After": "0"}),
            httpx.Response(429, headers={"Retry-After": "0"}),
            httpx.Response(403, headers={"Retry-After": "0"}),
        ]
    )

    uploader = start(receiver)
    try:
        await until(lambda: not path.exists())
    finally:
        await uploader.close()

    assert [method for method, _, _ in receiver.requests] == [
        "GET",
        "GET",
        "GET",
        "GET",
        "POST",
    ]


async def test_shutdown_is_bounded(spool, receiver):
    capture(uuid4(), 1)
    receiver.hang = True
    uploader = start(receiver)
    await until(lambda: len(receiver.requests) == 1)

    started = time.monotonic()
    await uploader.close()

    assert time.monotonic() - started < 4


async def test_shutdown_sends_what_is_left(spool, receiver, monkeypatch):
    monkeypatch.setattr(trajectory_upload, "_SCAN_SECONDS", 3600)
    uploader = start(receiver)
    await asyncio.sleep(0.1)
    conversation_id = uuid4()
    capture(conversation_id, 2)
    path = journal(spool, conversation_id)

    await uploader.close()

    assert receiver.captures[f"{conversation_id.hex}/{path.stem}"].acked_through == 4
    assert not path.exists()
    assert not path.with_suffix(".lock").exists()


async def test_shutdown_survives_a_failing_scan(spool, receiver, monkeypatch):
    uploader = start(receiver)

    def broken(path):
        raise PermissionError("spool unreadable")

    monkeypatch.setattr(trajectory_upload, "_journals", broken)

    await uploader.close()

    assert uploader._client.is_closed


async def test_session_key_and_protocol_headers_are_sent(spool):
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "GET":
            return httpx.Response(200, json={"acked_through": 0})
        return httpx.Response(200, json={"acked_through": 3})

    conversation_id = uuid4()
    capture(conversation_id, 1)
    path = journal(spool, conversation_id)
    uploader = TrajectoryUploader.start(
        "session-key", transport=httpx.MockTransport(handler)
    )
    assert uploader is not None
    try:
        await until(lambda: not path.exists())
    finally:
        await uploader.close()

    get, post = seen
    assert str(get.url) == (
        f"http://cloud.test/api/v1/webhooks/trajectories/"
        f"{conversation_id.hex}/{path.stem}"
    )
    assert post.url.params["first"] == "1"
    assert post.headers["X-Session-API-Key"] == "session-key"
    assert post.headers["Content-Type"] == "application/x-ndjson"
    assert post.content.count(b"\n") == 3


def test_not_started_without_configuration(monkeypatch):
    monkeypatch.delenv(CLOUD_URL_ENV, raising=False)
    assert TrajectoryUploader.start("session-key") is None


async def test_flush_sends_an_open_capture_without_waiting(
    spool, receiver, monkeypatch
):
    monkeypatch.setattr(trajectory_upload, "_SCAN_SECONDS", 3600)
    uploader = start(receiver)
    await asyncio.sleep(0.1)
    try:
        conversation_id = uuid4()
        open_capture = capture(conversation_id, 2, close=False)
        path = journal(spool, conversation_id)
        await until(lambda: last_row(path)[0] == 3)

        assert await uploader.flush(5) == 0
        assert (
            receiver.captures[f"{conversation_id.hex}/{path.stem}"].acked_through == 3
        )
        assert path.exists()
        open_capture.close()
    finally:
        await uploader.close()


async def test_flush_is_scoped_to_one_conversation(spool, receiver, monkeypatch):
    monkeypatch.setattr(trajectory_upload, "_SCAN_SECONDS", 3600)
    uploader = start(receiver)
    await asyncio.sleep(0.1)
    try:
        kept, flushed = uuid4(), uuid4()
        capture(kept, 1)
        capture(flushed, 1)
        flushed_path = journal(spool, flushed)

        assert await uploader.flush(5, flushed.hex) == 0

        assert not flushed_path.exists()
        assert {key.split("/")[0] for _, key, _ in receiver.requests} == {flushed.hex}
    finally:
        await uploader.close()


async def test_flush_is_bounded_and_reports_what_is_left(spool, receiver):
    capture(uuid4(), 1)
    receiver.hang = True
    uploader = start(receiver)
    try:
        started = time.monotonic()
        assert await uploader.flush(0.3) == 1
        assert time.monotonic() - started < 1
    finally:
        await uploader.close()


async def test_flush_never_sends_a_range_twice_with_the_loop(spool, receiver):
    uploader = start(receiver)
    try:
        for _ in range(5):
            capture(uuid4(), 3)
            await uploader.flush(5)
        await until(lambda: not list(spool.glob("*/*.sqlite3")))
    finally:
        await uploader.close()

    posts = [request for request in receiver.requests if request[0] == "POST"]
    assert len(posts) == len(set(posts)) == 5
