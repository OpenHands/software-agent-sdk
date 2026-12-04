from contextlib import contextmanager
from threading import Event

import pytest

from openhands.sdk.observability import trajectory_writer
from openhands.sdk.observability.trajectory_capture import ShadowCapture
from openhands.sdk.observability.trajectory_journal import Journal, JournalEntry
from openhands.sdk.observability.trajectory_writer import (
    CaptureWrite,
    TrajectoryWriter,
)


@pytest.mark.parametrize("wait", ["submit", "flush", "close"])
def test_stalled_sqlite_write_disables_writer(tmp_path, monkeypatch, wait):
    monkeypatch.setattr(trajectory_writer, "_PENDING_RECORDS", 2)
    monkeypatch.setattr(trajectory_writer, "_WAIT_SECONDS", 0.1)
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
    monkeypatch.setattr(trajectory_writer, "_WAIT_SECONDS", 0.1)
    journal = Journal(tmp_path, "conversation")
    release = Event()
    closing = Event()
    batch_writer = journal.batch_writer

    @contextmanager
    def stall():
        with batch_writer() as write:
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
    with journal.read() as (head, _):
        assert head == 1
