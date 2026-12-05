import sqlite3
from contextlib import closing, contextmanager
from threading import Event, Thread, Timer
from time import monotonic, sleep

import pytest

from openhands.sdk.observability import trajectory_writer
from openhands.sdk.observability.trajectory_capture import ShadowCapture, capture_run
from openhands.sdk.observability.trajectory_journal import Journal, JournalEntry
from openhands.sdk.observability.trajectory_writer import (
    CaptureWrite,
    TrajectoryWriter,
)


@pytest.mark.parametrize("wait", ["submit", "flush", "close"])
def test_stalled_sqlite_write_disables_writer(tmp_path, monkeypatch, wait):
    monkeypatch.setattr(trajectory_writer, "_PENDING_RECORDS", 2)
    monkeypatch.setattr(trajectory_writer, "_STALL_SECONDS", 0.1)
    journal = Journal(tmp_path, "conversation")
    writing = Event()
    release = Event()
    insert = journal._insert_batch

    def stall(db, entries):
        sequences = insert(db, entries)
        writing.set()
        assert release.wait(5)
        return sequences

    def write(sessions, writes):
        sessions.write(journal, [entry.shadow for entry in writes if entry.shadow])

    monkeypatch.setattr(journal, "_insert_batch", stall)
    writer = TrajectoryWriter(write)
    writer.submit(CaptureWrite(JournalEntry.prepare("in_flight", {}), None))
    thread = writer._thread
    assert thread is not None
    try:
        assert writing.wait(2)
        queued = CaptureWrite(JournalEntry.prepare("queued", {}), None)
        ticket = writer.submit(queued)
        if wait == "submit":
            with pytest.raises(RuntimeError, match="Trajectory writer is unavailable"):
                writer.submit(queued)
        elif wait == "flush":
            assert not writer.flush(ticket)
        else:
            assert not writer.close()
        assert thread.is_alive()
        with journal.read() as (head, _):
            assert head == 0
    finally:
        release.set()
        thread.join(timeout=2)

    assert not thread.is_alive()
    assert not writer.flush(ticket)
    assert not writer.close()
    with pytest.raises(RuntimeError, match="Trajectory writer is unavailable"):
        writer.submit(queued)
    with journal.read() as (head, rows):
        assert head == 1
        assert [record.kind for record, _ in rows] == ["in_flight"]


def test_capture_close_times_out_during_session_teardown(tmp_path, monkeypatch):
    monkeypatch.setattr(trajectory_writer, "_IDLE_SECONDS", 0.01)
    monkeypatch.setattr(trajectory_writer, "_STALL_SECONDS", 0.1)
    journal = Journal(tmp_path, "conversation")
    release = Event()
    closing = Event()
    batch_writer = journal.batch_writer

    @contextmanager
    def stall(**kwargs):
        with batch_writer(**kwargs) as write:
            yield write
            closing.set()
            assert release.wait(5)

    monkeypatch.setattr(journal, "batch_writer", stall)
    capture = ShadowCapture(journal)
    capture.append("record", {})
    thread = capture._writer._thread
    assert thread is not None
    try:
        assert closing.wait(2)
        assert capture.enabled
        capture.close()
        assert not capture.enabled
        assert capture.shadow_failed
        assert thread.is_alive()
    finally:
        release.set()
        thread.join(timeout=2)

    assert not thread.is_alive()
    with journal.read() as (head, rows):
        assert head == 2
        record, checkpoint = [record for record, _ in rows]
    assert record.kind == "record"
    assert checkpoint.kind == "capture_gap"
    assert checkpoint.data["kind"] == "checkpoint"
    assert checkpoint.data["error_type"] == "TimeoutError"


def test_close_deadline_limits_a_flush_already_in_progress(tmp_path, monkeypatch):
    monkeypatch.setattr(trajectory_writer, "_CLOSE_WAIT_SECONDS", 0.3)
    monkeypatch.setattr(trajectory_writer, "_BATCH_RECORDS", 1)
    journal = Journal(tmp_path, "conversation")
    writing = Event()
    commits = []

    def write(sessions, writes):
        writing.set()
        sleep(0.1)
        sessions.write(journal, [entry.shadow for entry in writes if entry.shadow])
        commits.append(monotonic())

    writer = TrajectoryWriter(write)
    for index in range(12):
        writer.submit(
            CaptureWrite(JournalEntry.prepare("record", {"index": index}), None)
        )
    results = []
    flushing = Thread(target=lambda: results.append(writer.flush()), daemon=True)
    flushing.start()
    worker = writer._thread
    assert worker is not None
    try:
        assert writing.wait(2)
        deadline = writer.begin_shutdown()
        sleep(0.15)
        assert writer.begin_shutdown() == deadline
        assert not writer.close()
        assert monotonic() - deadline < 0.4
        assert len(commits) >= 1
    finally:
        flushing.join(timeout=2)
        worker.join(timeout=2)

    assert results == [False]
    assert not worker.is_alive()
    with journal.read() as (head, rows):
        assert 0 < head < 12
        assert [row.data["index"] for row, _ in rows] == list(range(head))


def test_close_times_out_acquiring_capture_lock_and_records_gap(tmp_path, monkeypatch):
    monkeypatch.setattr(trajectory_writer, "_CLOSE_WAIT_SECONDS", 0.1)
    journal = Journal(tmp_path, "conversation")
    capture = ShadowCapture(journal)
    closer = Thread(target=capture.close, daemon=True)
    with capture._write_lock:
        capture.begin_shutdown()
        closer.start()
        closer.join(timeout=1)
        assert not closer.is_alive()
    assert not capture.enabled
    if (worker := capture._writer._thread) is not None:
        worker.join(timeout=2)
        assert not worker.is_alive()
    with journal.read() as (_, rows):
        (checkpoint,) = [row for row, _ in rows]
    assert checkpoint.kind == "capture_gap"
    assert checkpoint.data["error_type"] == "TimeoutError"


@pytest.mark.parametrize(
    ("wait", "delay", "max_wait", "complete"),
    [
        ("submit", 0.3, None, True),
        ("flush", 1.4, None, True),
        ("close", 0.3, None, True),
        ("flush", 0.3, 0.8, False),
    ],
)
def test_slow_batches_progress_within_wait_budget(
    tmp_path, monkeypatch, wait, delay, max_wait, complete
):
    if max_wait is not None:
        monkeypatch.setattr(trajectory_writer, "_MAX_WAIT_SECONDS", max_wait)
    monkeypatch.setattr(trajectory_writer, "_PENDING_BYTES", 4096)
    journal = Journal(tmp_path, "conversation")

    def write(sessions, writes):
        sleep(delay)
        sessions.write(journal, [entry.shadow for entry in writes if entry.shadow])

    writer = TrajectoryWriter(write)
    ticket = 128
    for index in range(ticket):
        assert (
            writer.submit(
                CaptureWrite(JournalEntry.prepare("entry", {"i": index}), None)
            )
            == index + 1
        )
    thread = writer._thread
    assert thread is not None
    try:
        if wait == "submit":
            oversized = JournalEntry.prepare("oversized", {"blob": "x" * 4096})
            assert writer.submit(CaptureWrite(oversized, None)) == ticket + 1
            with journal.read() as (head, _):
                assert head >= ticket
            assert writer.flush()
        elif wait == "flush":
            assert writer.flush(ticket) is complete
        else:
            assert writer.close()

        with journal.read() as (head, _):
            assert (head >= ticket) is complete
    finally:
        writer.close()
        thread.join(timeout=2)
    assert not thread.is_alive()
    with journal.read() as (head, rows):
        expected = ticket + (wait == "submit")
        if complete:
            assert head == expected
        else:
            assert 0 < head < expected
        assert [row.data["i"] for row, _ in rows if row.kind == "entry"] == list(
            range(min(head, ticket))
        )


@pytest.mark.parametrize("release_after", [1.2, None], ids=["transient", "persistent"])
def test_shadow_sqlite_lock_preserves_witness(tmp_path, monkeypatch, release_after):
    journal = Journal(tmp_path / "shadow", "conversation")
    witness = Journal(tmp_path / "witness", "conversation")
    with (
        closing(ShadowCapture(journal, witness)) as capture,
        closing(sqlite3.connect(journal.path, check_same_thread=False)) as lock,
    ):
        lock.execute("BEGIN IMMEDIATE")
        unlock = (
            Timer(release_after, lock.rollback) if release_after is not None else None
        )
        insert = journal._insert_batch

        def write(db, entries):
            if unlock is not None and unlock.ident is None:
                unlock.start()
            return insert(db, entries)

        monkeypatch.setattr(journal, "_insert_batch", write)
        try:
            with capture_run(capture, lambda: None, lambda: "finished"):
                assert capture.enabled
        finally:
            if unlock is not None and unlock.ident is not None:
                unlock.cancel()
                unlock.join()
        lock.rollback()

        with capture_run(capture, lambda: None, lambda: "finished"):
            assert capture.witness is witness
            assert capture.shadow_failed is (release_after is None)

    with journal.read() as (head, rows):
        assert [row.kind for row, _ in rows] == (
            ["run_start", "run_end"] * 2 if release_after is not None else []
        )
        assert head == (4 if release_after is not None else 0)
    with witness.read() as (_, rows):
        assert [row.kind for row, _ in rows] == ["capture_contract", *(["receipt"] * 4)]


def test_each_store_write_makes_progress_before_batch_finishes(tmp_path, monkeypatch):
    monkeypatch.setattr(trajectory_writer, "_STALL_SECONDS", 0.4)
    journal = Journal(tmp_path / "shadow", "conversation")
    witness = Journal(tmp_path / "witness", "conversation")
    insert = Journal._insert_batch

    def write(self, db, entries):
        sleep(0.25)
        return insert(self, db, entries)

    with closing(ShadowCapture(journal, witness)) as capture:
        monkeypatch.setattr(Journal, "_insert_batch", write)
        with capture_run(capture, lambda: None, lambda: "finished"):
            pass

    with journal.read() as (head, _):
        assert head == 2
    with witness.read() as (head, _):
        assert head == 3
