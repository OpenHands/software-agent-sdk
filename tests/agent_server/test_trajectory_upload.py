import asyncio
import hashlib
import json
import logging
import sqlite3
import time
from pathlib import Path
from uuid import UUID, uuid4

import httpx
import pytest

from openhands.agent_server import trajectory_upload
from openhands.agent_server.config import WebhookSpec
from openhands.agent_server.trajectory_upload import (
    CLOUD_URL_ENV,
    TrajectoryUploader,
)
from openhands.sdk.trajectory import journal as trajectory_journal
from openhands.sdk.trajectory.capture import (
    TrajectoryCapture,
    bind_capture,
    capture_attempt,
    record_request,
    record_response,
)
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
    assert kinds(rows(held)) == ["capture_start", "event", "event"]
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
@pytest.mark.parametrize("retry_after", [None, "100000"])
async def test_refused_row_is_sent_as_a_gap_and_the_rest_delivered(
    spool, receiver, monkeypatch, refusal, retry_after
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

    async def with_retry_after(request):
        response = await receiver.handle(request)
        if response.status_code == status and retry_after is not None:
            response.headers["Retry-After"] = retry_after
        return response

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(with_retry_after)
    ) as client:
        uploader = TrajectoryUploader(spool, "http://cloud.test", client)
        assert await uploader.flush(8) == 0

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


@pytest.mark.parametrize("status", [403, 413, 422])
@pytest.mark.parametrize("head", [0, 2])
async def test_refusal_preserves_capture_boundaries(spool, receiver, status, head):
    conversation_id = uuid4()
    capture(conversation_id, 1)
    path = journal(spool, conversation_id)
    written = [row + b"\n" for row in iter_rows(path)]
    stored = receiver.captures[f"{conversation_id.hex}/{path.stem}"]
    if head:
        stored.acked_through = head
        stored.segments[(1, head)] = b"".join(written[:head])
    receiver.faults.extend(
        [
            httpx.Response(200, json={"acked_through": head}),
            *[httpx.Response(status)] * (1 if head else 2),
        ]
    )
    uploader = start(receiver)
    try:
        await until(lambda: not path.exists(), timeout=4)
    finally:
        await uploader.close()
    assert stored.rows() == written


def repeated_prompt(spool) -> Path:
    conversation_id = uuid4()
    opened = capture(conversation_id, 0, close=False)

    def generate(text):
        record_request(
            {
                "model": "sample",
                "messages": [
                    {"role": "system", "content": "shared"},
                    {"role": "user", "content": text},
                ],
            },
            "chat",
        )
        record_response({"id": "ok"})

    with bind_capture(opened):
        for text in ("rejected", "second", "safe"):
            capture_attempt("agent")(generate)(text)
    opened.close()
    return journal(spool, conversation_id)


def test_rejected_dependencies_survive_retries_and_restart(spool):
    path = repeated_prompt(spool)
    original = list(iter_rows(path))
    starts = [row for row in rows(path) if row["kind"] == "attempt_start"]
    first, second, third = [row["seq"] for row in starts]
    assert len(starts[1]["payloads"]) == 1
    for seq in (first, second):
        gap = trajectory_upload._batch(path, seq, 1, 403)
        assert json.loads(gap)["payloads"] == {}
        assert b'"content":"rejected"' not in gap
        restored = trajectory_upload._batch(path, seq + 1, 0, None)
        assert trajectory_upload._batch(path, seq + 1, 0, None) == restored
        assert b"rejected" not in restored
        later = [
            json.loads(body)
            for body in restored.splitlines()
            if json.loads(body)["kind"] == "attempt_start"
        ]
        assert len(later[0]["payloads"]) == (3 if seq == first else 1)
        assert len(later[-1]["payloads"]) == 1
    final = trajectory_upload._batch(path, third, 1, None)
    assert final == original[third - 1] + b"\n"
    assert list(iter_rows(path)) == original


@pytest.mark.parametrize("failure", [None, "missing", "hash_mismatch"])
def test_deferred_payloads_keep_their_bytes_or_become_a_gap(spool, failure):
    conversation_id = uuid4()
    writer = trajectory_journal.JournalWriter(
        spool, conversation_id.hex, {}, resumed=False
    )
    reused = trajectory_journal.Payload({"logit_bias": {9: 2, 10: 1}})
    unique = trajectory_journal.Payload("\ud83d\ude00")
    writer.submit(trajectory_journal.Row("event", {"body": reused}))
    writer.submit(trajectory_journal.Row("event", {"a": reused, "b": unique}))
    writer.close()
    path = journal(spool, conversation_id)
    original = list(iter_rows(path))

    trajectory_upload._batch(path, 2, 1, 413)
    key = hashlib.sha256(reused.encode()).hexdigest()
    with sqlite3.connect(path) as db:
        if failure == "missing":
            db.execute("DELETE FROM rows WHERE seq=2")
        if failure == "hash_mismatch":
            db.execute(
                "UPDATE rows SET body=? WHERE seq=2",
                (original[1].replace(reused.encode(), b'{"bad":1}'),),
            )

    restored = trajectory_upload._batch(path, 3, 1, None)
    if failure:
        assert json.loads(restored)["data"]["kind"] == "payload_unavailable"
    else:
        assert b'"%s":%s' % (key.encode(), reused.encode()) in restored
        assert unique.encode() in restored
        assert json.loads(restored)["data"] == json.loads(original[2])["data"]
    assert trajectory_upload._batch(path, 3, 1, None) == restored
    assert trajectory_upload._batch(path, 4, 1, None) == original[3] + b"\n"


def test_restored_row_obeys_batch_and_single_row_limits(spool, monkeypatch):
    path = repeated_prompt(spool)
    original = list(iter_rows(path))
    first, second, third = (
        row["seq"] for row in rows(path) if row["kind"] == "attempt_start"
    )
    trajectory_upload._batch(path, first, 1, 422)
    monkeypatch.setattr(
        trajectory_upload,
        "_MAX_BYTES",
        len(original[second - 2]) + len(original[second - 1]) + 2,
    )
    batch = trajectory_upload._batch(path, second - 1, 2, None)
    assert batch == original[second - 2] + b"\n"
    restored = trajectory_upload._batch(path, second, 1, None)
    assert b'"content":"shared"' in restored
    with monkeypatch.context() as limited:
        limited.setattr(trajectory_journal, "MAX_ROW_BYTES", len(restored) - 1)
        as_written = trajectory_upload._batch(path, second, 1, None)
        assert as_written == original[second - 1] + b"\n"
    assert trajectory_upload._batch(path, third, 1, None) == original[third - 1] + b"\n"
    assert list(iter_rows(path)) == original


@pytest.mark.parametrize("too_large", [False, True])
async def test_refused_rows_payload_is_restored_into_one_later_row_at_most(
    spool, receiver, monkeypatch, too_large
):
    marker = "blocked-by-the-edge"
    receiver.waf_marker = marker.encode()
    filler = ""
    if too_large:
        monkeypatch.setattr(trajectory_journal, "MAX_ROW_BYTES", 64 * 1024)
        filler = "x" * 40_000
    conversation_id = uuid4()
    writer = trajectory_journal.JournalWriter(
        spool,
        conversation_id.hex,
        {"conversation_id": conversation_id.hex},
        resumed=False,
    )
    poisoned = trajectory_journal.Payload(f"{marker} {filler}")
    writer.submit(trajectory_journal.Row("event", {"body": poisoned}))
    for name in "BCD":
        own = trajectory_journal.Payload(f"{name} {filler}")
        writer.submit(trajectory_journal.Row("event", {"body": poisoned, "own": own}))
    writer.close()
    path = journal(spool, conversation_id)
    written = [row + b"\n" for row in iter_rows(path)]

    async with httpx.AsyncClient(transport=receiver.transport) as client:
        uploader = TrajectoryUploader(spool, "http://cloud.test", client)
        assert await uploader.flush(20) == 0

    stored = receiver.captures[f"{conversation_id.hex}/{path.stem}"].rows()
    assert kinds([json.loads(row) for row in stored]) == [
        "capture_start",
        "capture_gap:row_rejected",
        "event",
        "event",
        "event",
        "capture_end",
    ]
    assert stored[2:] == written[2:]


def test_rejected_attempt_start_keeps_its_attempt_id(spool):
    path = repeated_prompt(spool)
    start = next(row for row in rows(path) if row["kind"] == "attempt_start")
    gap = trajectory_upload._batch(path, start["seq"], 1, 403)
    assert json.loads(gap)["data"] == {
        "kind": "row_rejected",
        "error_type": None,
        "row_kind": "attempt_start",
        "status": 403,
        "attempt_id": start["data"]["attempt_id"],
    }


def test_rejected_tool_result_keeps_its_action_and_tool_call_ids(spool):
    conversation_id = uuid4()
    writer = trajectory_journal.JournalWriter(
        spool, conversation_id.hex, {}, resumed=False
    )
    result = {
        "action_id": "action-1",
        "tool_call_id": "call_1",
        "status": "completed",
        "error_type": None,
        "results": [trajectory_journal.Payload({"text": "output"})],
        "count": trajectory_journal.Payload(2),
    }
    writer.submit(trajectory_journal.Row("tool_result", result))
    writer.close()
    path = journal(spool, conversation_id)
    gap = trajectory_upload._batch(path, 2, 1, 422)
    assert json.loads(gap)["data"] == {
        "kind": "row_rejected",
        "error_type": None,
        "row_kind": "tool_result",
        "status": 422,
        "action_id": "action-1",
        "tool_call_id": "call_1",
    }


async def test_restart_after_storing_a_gap_before_updating_the_head(spool, receiver):
    path = repeated_prompt(spool)
    original = list(iter_rows(path))
    stored = receiver.captures[f"{path.parent.name}/{path.stem}"]
    stored.acked_through = 1
    stored.segments[(1, 1)] = original[0] + b"\n"
    gap = trajectory_upload._batch(path, 2, 1, 403)
    stored.segments[(2, 2)] = gap
    assert list(iter_rows(path)) == original

    async with httpx.AsyncClient(transport=receiver.transport) as client:
        uploader = TrajectoryUploader(spool, "http://cloud.test", client)
        assert await uploader.flush(3) == 0
    delivered = stored.rows()
    assert len(delivered) == stored.acked_through == len(original)
    assert delivered[1] == gap
    assert b'"content":"rejected"' not in b"".join(delivered)
    assert b'"content":"shared"' in b"".join(delivered)
    assert [json.loads(row)["seq"] for row in delivered] == list(
        range(1, len(original) + 1)
    )


def test_read_back_original_after_a_refused_gap(spool):
    path = repeated_prompt(spool)
    original = list(iter_rows(path))
    first = next(row["seq"] for row in rows(path) if row["kind"] == "attempt_start")
    trajectory_upload._batch(path, first, 1, 403)
    assert trajectory_journal.retry_original(path, first)
    for seq in range(first, len(original) + 1):
        assert trajectory_upload._batch(path, seq, 1, None) == original[seq - 1] + b"\n"


def test_missing_local_sequence_does_not_send_misnumbered_rows(spool):
    path = repeated_prompt(spool)
    with sqlite3.connect(path) as db:
        db.execute("DELETE FROM rows WHERE seq=2")
    db.close()
    with pytest.raises(ValueError, match="Non-contiguous"):
        trajectory_upload._batch(path, 1, 0, None)


async def test_only_shared_payloads_are_redelivered(spool, receiver, monkeypatch):
    path = repeated_prompt(spool)
    monkeypatch.setattr(trajectory_upload, "_MAX_ROWS", 2)
    receiver.waf_marker = b'"content":"rejected"'
    uploader = start(receiver)
    try:
        await until(lambda: not path.exists())
    finally:
        await uploader.close()
    stored = receiver.captures[f"{path.parent.name}/{path.stem}"].rows()
    assert receiver.waf_marker not in b"".join(stored)
    delivered = [json.loads(body) for body in stored]
    assert kinds(delivered).count("capture_gap:row_rejected") == 1
    available = {}
    for row in delivered:
        assert not available.keys() & row["payloads"].keys()
        available.update(row["payloads"])
        if row["kind"] == "attempt_start":
            data = row["data"]
            for ref in [data["params"], *data["input"]]:
                assert ref["$payload"] in available


@pytest.mark.parametrize("status", [200, 409])
async def test_ack_beyond_post_is_confirmed_by_get(
    spool, receiver, monkeypatch, status
):
    monkeypatch.setattr(trajectory_upload, "_MAX_ROWS", 2)
    conversation_id = uuid4()
    capture(conversation_id, 2)
    path = journal(spool, conversation_id)
    written = [row + b"\n" for row in iter_rows(path)]
    receiver.faults.extend(
        [
            httpx.Response(200, json={"acked_through": 0}),
            httpx.Response(status, json={"acked_through": 4}),
        ]
    )
    uploader = start(receiver)
    try:
        await until(lambda: not path.exists())
    finally:
        await uploader.close()
    assert [first for _, _, first in receiver.requests] == [None, 1, None, 1, 3]
    assert receiver.captures[f"{conversation_id.hex}/{path.stem}"].rows() == written


@pytest.mark.parametrize(("status", "ack"), [(200, 0), (200, 2), (409, 0)])
async def test_invalid_ack_backs_off_without_advancing(spool, receiver, status, ack):
    conversation_id = uuid4()
    capture(conversation_id, 1)
    path = journal(spool, conversation_id)
    receiver.faults.extend(
        [
            httpx.Response(200, json={"acked_through": 0}),
            httpx.Response(status, json={"acked_through": ack}),
        ]
    )
    async with httpx.AsyncClient(transport=receiver.transport) as client:
        uploader = TrajectoryUploader(spool, "http://cloud.test", client)
        current = trajectory_upload._Capture(path)
        await uploader._sync(current, final=True)
        assert current.retry_at > time.monotonic()
        assert current.acked == 0
        assert len(receiver.requests) == 2
        assert path.exists()


@pytest.mark.parametrize("matching", [True, False])
async def test_segment_written_before_head_update(spool, receiver, matching):
    conversation_id = uuid4()
    capture(conversation_id, 1)
    path = journal(spool, conversation_id)
    original = list(iter_rows(path))
    body = b"\n".join(original) + b"\n"
    stored = receiver.captures[f"{conversation_id.hex}/{path.stem}"]
    orphan = body if matching else body.replace(b"message 0", b"alternate")
    assert (body == orphan) is matching
    stored.segments[(1, 3)] = orphan
    async with httpx.AsyncClient(transport=receiver.transport) as client:
        uploader = TrajectoryUploader(spool, "http://cloud.test", client)
        assert await uploader.flush(3) == (0 if matching else 1)
        assert await uploader.flush(1) == (0 if matching else 1)
    assert not path.exists()
    assert stored.acked_through == (3 if matching else 0)
    assert stored.segments == {(1, 3): orphan}
    assert [first for _, _, first in receiver.requests] == [None, 1]
    if not matching:
        assert list(iter_rows(path.with_name(path.name + ".held"))) == original


@pytest.mark.parametrize("status", [403, 413, 422])
async def test_single_refusal_does_not_discard_an_event(spool, receiver, status):
    conversation_id = uuid4()
    capture(conversation_id, 1)
    path = journal(spool, conversation_id)
    written = [row + b"\n" for row in iter_rows(path)]
    stored = receiver.captures[f"{conversation_id.hex}/{path.stem}"]
    stored.acked_through = 1
    stored.segments[(1, 1)] = written[0]
    receiver.faults.append(httpx.Response(status))
    async with httpx.AsyncClient(transport=receiver.transport) as client:
        uploader = TrajectoryUploader(spool, "http://cloud.test", client)
        current = trajectory_upload._Capture(path, acked=1, max_rows=1)
        await uploader._sync(current, final=True)
        assert current.retry_at > time.monotonic()
        await uploader._sync(current, final=True)
    assert stored.rows() == written


@pytest.mark.parametrize("status", [403, 413, 422])
async def test_refused_gap_backs_off_and_retries_original(spool, receiver, status):
    conversation_id = uuid4()
    capture(conversation_id, 1)
    path = journal(spool, conversation_id)
    written = [row + b"\n" for row in iter_rows(path)]
    stored = receiver.captures[f"{conversation_id.hex}/{path.stem}"]
    stored.acked_through = 1
    stored.segments[(1, 1)] = written[0]
    receiver.faults.extend([httpx.Response(422), httpx.Response(status)])

    async with httpx.AsyncClient(transport=receiver.transport) as client:
        uploader = TrajectoryUploader(spool, "http://cloud.test", client)
        current = trajectory_upload._Capture(path, acked=1, max_rows=1, suspect=2)
        await uploader._sync(current, final=True)
        await uploader._sync(current, final=True)
        assert current.retry_at > time.monotonic()
        assert path.exists()
        await uploader._sync(current, final=True)
        assert stored.rows() == written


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
        "POST",
    ]


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize(("retry_after", "delay"), [("60", 60), ("100000", 300)])
async def test_throttled_batch_waits_for_retry_after_up_to_a_cap(
    spool, receiver, status, retry_after, delay
):
    conversation_id = uuid4()
    capture(conversation_id, 1)
    path = journal(spool, conversation_id)
    receiver.faults.append(httpx.Response(status, headers={"Retry-After": retry_after}))

    async with httpx.AsyncClient(transport=receiver.transport) as client:
        uploader = TrajectoryUploader(spool, "http://cloud.test", client)
        current = trajectory_upload._Capture(path, acked=0)
        await uploader._sync(current, final=True)

    assert delay - 1 < current.retry_at - time.monotonic() <= delay
    assert receiver.requests == [("POST", f"{conversation_id.hex}/{path.stem}", 1)]


async def test_shutdown_is_bounded(spool, receiver):
    capture(uuid4(), 1)
    receiver.hang = True
    uploader = start(receiver)
    await until(lambda: len(receiver.requests) == 1)

    started = time.monotonic()
    await uploader.close()

    assert time.monotonic() - started < 4


async def test_flush_timeout_does_not_cancel_a_step_used_by_shutdown(spool, receiver):
    conversation_id = uuid4()
    capture(conversation_id, 1)
    path = journal(spool, conversation_id)
    started, release = asyncio.Event(), asyncio.Event()
    posts = 0

    async def delayed(request):
        nonlocal posts
        if request.method == "POST":
            posts += 1
            started.set()
            await release.wait()
        return await receiver.handle(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(delayed)) as client:
        uploader = TrajectoryUploader(spool, "http://cloud.test", client)
        flush = asyncio.create_task(uploader.flush(0.3))
        await asyncio.wait_for(started.wait(), 2)
        close = asyncio.create_task(uploader.close())
        try:
            assert await flush == 1
            assert not close.done()
        finally:
            release.set()
            await close

    assert posts == 1
    assert not path.exists()


@pytest.mark.parametrize("remove_folder", [False, True])
def test_deleting_a_vanished_journal_does_not_leave_a_lock(spool, remove_folder):
    conversation_id = uuid4()
    capture(conversation_id, 1)
    path = journal(spool, conversation_id)
    stamp = trajectory_upload._journals(spool)[path][:2]
    for entry in path.parent.iterdir():
        entry.unlink()
    if remove_folder:
        path.parent.rmdir()
    assert trajectory_upload._delete(path, stamp)
    assert not path.with_suffix(".lock").exists()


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


async def deliver(
    spool: Path,
    session_api_key: str | None,
    webhooks: list[WebhookSpec] | None = None,
) -> tuple[Path, UUID, list[httpx.Request]]:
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
        session_api_key,
        webhooks=webhooks or [],
        transport=httpx.MockTransport(handler),
    )
    assert uploader is not None
    try:
        await until(lambda: not path.exists())
    finally:
        await uploader.close()
    return path, conversation_id, seen


async def test_session_key_and_protocol_headers_are_sent(spool):
    path, conversation_id, (get, post) = await deliver(spool, "session-key")

    assert str(get.url) == (
        f"http://cloud.test/api/v1/webhooks/trajectories/"
        f"{conversation_id.hex}/{path.stem}"
    )
    assert post.url.params["first"] == "1"
    assert post.headers["X-Session-API-Key"] == "session-key"
    assert post.headers["Content-Type"] == "application/x-ndjson"
    assert post.content.count(b"\n") == 3


async def test_the_cloud_webhook_credential_is_sent_without_a_session_key(spool):
    webhooks = [
        WebhookSpec(base_url="http://other.test/hooks", headers={"X-Other": "no"}),
        WebhookSpec(
            base_url="http://cloud.test/api/v1/webhooks/",
            headers={"X-Callback-Key": "callback-key"},
        ),
    ]

    _, _, requests = await deliver(spool, None, webhooks)

    assert [request.method for request in requests] == ["GET", "POST"]
    for request in requests:
        assert request.headers["X-Callback-Key"] == "callback-key"
        assert "X-Session-API-Key" not in request.headers
        assert "X-Other" not in request.headers


async def test_both_credentials_are_sent_like_the_webhook_calls(spool):
    webhooks = [
        WebhookSpec(
            base_url="http://cloud.test/api/v1",
            headers={"X-Callback-Key": "callback-key"},
        )
    ]

    _, _, requests = await deliver(spool, "session-key", webhooks)

    for request in requests:
        assert request.headers["X-Callback-Key"] == "callback-key"
        assert request.headers["X-Session-API-Key"] == "session-key"


@pytest.mark.parametrize(
    "base_url",
    [
        "http://other.test/api/v1/webhooks",
        "https://cloud.test/api/v1/webhooks",
        "http://cloud.test/api/v1/web",
        "http://cloud.test/api/v1/webhooks/trajectories",
    ],
)
async def test_another_servers_webhook_credential_is_not_sent(spool, base_url):
    webhooks = [WebhookSpec(base_url=base_url, headers={"X-Callback-Key": "no"})]

    _, _, requests = await deliver(spool, "session-key", webhooks)

    for request in requests:
        assert "X-Callback-Key" not in request.headers
        assert request.headers["X-Session-API-Key"] == "session-key"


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


async def test_cancel_before_first_step_does_not_block_next_flush(spool, receiver):
    conversation_id = uuid4()
    capture(conversation_id, 1)
    path = journal(spool, conversation_id)
    async with httpx.AsyncClient(transport=receiver.transport) as client:
        uploader = TrajectoryUploader(spool, "http://cloud.test", client)
        current = trajectory_upload._Capture(path)
        uploader._captures[path] = current
        step = uploader._schedule(current)
        step.cancel()
        with pytest.raises(asyncio.CancelledError):
            await step
        assert await uploader.flush(1) == 0
        assert not path.exists()


async def test_shutdown_reuses_a_step_scheduled_during_scan(spool, receiver):
    conversation_id = uuid4()
    capture(conversation_id, 1)
    path = journal(spool, conversation_id)
    async with httpx.AsyncClient(transport=receiver.transport) as client:
        uploader = TrajectoryUploader(spool, "http://cloud.test", client)
        current = trajectory_upload._Capture(path)
        uploader._captures[path] = current
        step = uploader._schedule(current, final=True)
        second = uploader._schedule(current, final=True)
        await asyncio.gather(step, second)
        assert second is step
    assert [first for _, _, first in receiver.requests] == [None, 1]


@pytest.mark.parametrize("after", ["GET", "POST"])
async def test_same_path_replacement_cannot_inherit_an_ack(
    spool, receiver, after, tmp_path
):
    conversation_id = uuid4()
    capture(conversation_id, 1)
    path = journal(spool, conversation_id)
    replacement = tmp_path / "replacement.sqlite3"
    with sqlite3.connect(path) as source, sqlite3.connect(replacement) as dest:
        source.backup(dest)
        dest.execute(
            "UPDATE rows SET body = CAST(replace(body, 'message 0', 'different') "
            "AS BLOB) WHERE seq=2"
        )
    source.close()
    dest.close()
    replaced = list(iter_rows(replacement))
    assert replaced != list(iter_rows(path))

    async def swap(request: httpx.Request) -> httpx.Response:
        response = await receiver.handle(request)
        if request.method == after:
            replacement.replace(path)
        return response

    async with httpx.AsyncClient(transport=httpx.MockTransport(swap)) as client:
        uploader = TrajectoryUploader(spool, "http://cloud.test", client)
        assert await uploader.flush(2) == 1
    assert list(iter_rows(path.with_name(path.name + ".held"))) == replaced
    assert [r[0] for r in receiver.requests] == (
        ["GET"] if after == "GET" else ["GET", "POST"]
    )


@pytest.mark.parametrize("retry_after", ["inf", "31536000"])
async def test_backoff_survives_extended_outages(spool, receiver, retry_after):
    async with httpx.AsyncClient(transport=receiver.transport) as client:
        uploader = TrajectoryUploader(spool, "http://cloud.test", client)
        current = trajectory_upload._Capture(spool, failures=1024)
        uploader._back_off(current, retry_after, "busy")
        delay = current.retry_at - time.monotonic()
        assert 0 < delay <= trajectory_upload._MAX_BACKOFF_SECONDS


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


def retry_levels(caplog) -> list[int]:
    return [r.levelno for r in caplog.records if "will retry" in r.getMessage()]


@pytest.mark.parametrize(
    ("status", "warned"), [(503, False), (429, False), (500, True)]
)
async def test_only_lasting_throttling_is_a_warning(
    spool, receiver, caplog, status, warned
):
    conversation_id = uuid4()
    capture(conversation_id, 1)
    path = journal(spool, conversation_id)
    receiver.faults.append(httpx.Response(status))

    async with httpx.AsyncClient(transport=receiver.transport) as client:
        uploader = TrajectoryUploader(spool, "http://cloud.test", client)
        current = trajectory_upload._Capture(path)
        with caplog.at_level(logging.DEBUG):
            await uploader._sync(current, final=True)
            first = retry_levels(caplog)
            caplog.clear()
            for _ in range(9):
                uploader._back_off(current, None, str(status), quiet=not warned)
            tenth = retry_levels(caplog)

    assert first == [logging.WARNING if warned else logging.DEBUG]
    assert tenth.count(logging.WARNING) == 1
