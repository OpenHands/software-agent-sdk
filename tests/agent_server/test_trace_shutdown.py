import os
import signal
import subprocess
import sys
import threading
from textwrap import dedent

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import ProxyTracerProvider

from openhands.agent_server.api import api_lifespan, create_app
from openhands.agent_server.config import Config


@pytest.mark.skipif(os.name != "posix", reason="Requires POSIX signal delivery")
@pytest.mark.parametrize("embedded", [False, True])
def test_sigterm_bounds_writer_flush_while_main_thread_waits(tmp_path, embedded):
    script = dedent("""
        import os
        import signal
        import sys
        from math import inf
        from pathlib import Path
        from threading import Event, Thread, Timer
        from time import sleep

        from uvicorn import Config

        from openhands.agent_server.__main__ import LoggingServer
        from openhands.sdk.conversation.fifo_lock import FIFOLock
        from openhands.sdk.observability import trajectory_writer as writer
        from openhands.sdk.observability.trajectory_journal import Journal, JournalEntry

        writer._BATCH_RECORDS = 1
        writer._CLOSE_WAIT_SECONDS = 0.3
        journal = Journal(Path(sys.argv[1]), "conversation")

        def write(sessions, writes):
            sleep(0.08)
            sessions.write(journal, [entry.shadow for entry in writes])

        state = FIFOLock()
        locked = Event()
        flushed = []

        def flush():
            with state:
                locked.set()
                flushed.append(capture.flush())

        embedded = sys.argv[2] == "True"
        signals = []
        if embedded:
            signal.signal(signal.SIGTERM, lambda sig, frame: signals.append(sig))
            LoggingServer(Config("unused")).handle_exit(signal.SIGTERM, None)
            assert writer.TrajectoryWriter(write).shutdown_deadline == inf

        server = LoggingServer(Config("unused"))
        with server.capture_signals():
            capture = writer.TrajectoryWriter(write)
            for _ in range(24):
                capture.submit(
                    writer.CaptureWrite(JournalEntry.prepare("event", {}), None)
                )
            Thread(target=flush, daemon=True).start()
            assert locked.wait(2)
            Timer(0.1, os.kill, args=(os.getpid(), signal.SIGTERM)).start()
            with state:
                assert flushed == [False], flushed
            deadline = capture.shutdown_deadline
            os.kill(os.getpid(), signal.SIGTERM)
            assert capture.begin_shutdown() == deadline
            assert server.should_exit and not server.force_exit
            print("shutdown verified", flush=True)

        assert signals == [signal.SIGTERM, signal.SIGTERM]
        assert capture.shutdown_deadline == deadline
        with LoggingServer(Config("unused")).capture_signals():
            assert writer.TrajectoryWriter(write).shutdown_deadline == inf
        """)
    result = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path), str(embedded)],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == (0 if embedded else -signal.SIGTERM), result.stderr
    assert "shutdown verified" in result.stdout


@pytest.mark.parametrize("outcome", [True, False, RuntimeError("exporter unavailable")])
@pytest.mark.parametrize("body_error", [False, True])
async def test_trace_flush_is_bounded_off_loop_and_best_effort(
    monkeypatch, tmp_path, caplog, outcome, body_error
):
    provider = TracerProvider(shutdown_on_exit=False)
    calls = []
    loop_thread = threading.get_ident()

    def flush(timeout_millis):
        calls.append((timeout_millis, threading.get_ident()))
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(provider, "force_flush", flush)
    monkeypatch.setattr("opentelemetry.trace.get_tracer_provider", lambda: provider)
    app = create_app(
        Config(
            deferred_init=True,
            conversations_path=tmp_path / "conversations",
            bash_events_dir=tmp_path / "bash",
            enable_vscode=False,
            preload_tools=False,
        )
    )
    try:
        if body_error:
            with pytest.raises(RuntimeError, match="application failure"):
                async with api_lifespan(app):
                    raise RuntimeError("application failure")
        else:
            async with api_lifespan(app):
                pass
        assert len(calls) == 1
        assert calls[0][0] == 5000
        assert calls[0][1] != loop_thread
        if outcome is False:
            assert "trace flush timed out" in caplog.text
        elif isinstance(outcome, Exception):
            assert "trace flush failed" in caplog.text
    finally:
        provider.shutdown()


async def test_no_flush_when_tracing_is_not_configured(monkeypatch, tmp_path):
    monkeypatch.setattr(
        "opentelemetry.trace.get_tracer_provider", lambda: ProxyTracerProvider()
    )
    flushed = []
    monkeypatch.setattr(
        TracerProvider, "force_flush", lambda self, *a, **k: flushed.append(1)
    )
    app = create_app(
        Config(
            deferred_init=True,
            conversations_path=tmp_path / "conversations",
            bash_events_dir=tmp_path / "bash",
            enable_vscode=False,
            preload_tools=False,
        )
    )
    async with api_lifespan(app):
        pass
    assert flushed == []
