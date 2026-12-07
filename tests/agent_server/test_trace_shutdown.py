import asyncio
import os
import signal
import subprocess
import sys
import threading
from textwrap import dedent
from time import sleep
from uuid import uuid4

import httpx
import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.trace import ProxyTracerProvider

from openhands.agent_server.api import api_lifespan, create_app
from openhands.agent_server.config import Config
from openhands.agent_server.conversation_registry import ConversationRegistry
from openhands.agent_server.init_router import InitRequest
from openhands.agent_server.server_context import server_context_of
from openhands.sdk.observability import trajectory_writer
from openhands.sdk.observability.trajectory_journal import JournalEntry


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


@pytest.mark.parametrize("deferred", [False, True])
async def test_lifespan_bounds_owned_trajectory_writes_before_registry_shutdown(
    monkeypatch, tmp_path, deferred
):
    first_id, other_id = uuid4(), uuid4()
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_IDS", f"{first_id},{other_id}")
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_SPOOL", str(tmp_path / "shadow"))
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / "settings"))
    monkeypatch.setattr(trajectory_writer, "_BATCH_RECORDS", 1)
    monkeypatch.setattr(trajectory_writer, "_CLOSE_WAIT_SECONDS", 0.3)

    def app_at(name, deferred_init=False):
        return create_app(
            Config(
                deferred_init=deferred_init,
                conversations_path=tmp_path / name / "conversations",
                bash_events_dir=tmp_path / name / "bash",
                enable_vscode=False,
                preload_tools=False,
            )
        )

    async def open_capture(app, conversation_id):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.post(
                "/api/conversations",
                json={
                    "conversation_id": str(conversation_id),
                    "agent_settings": {
                        "agent_kind": "openhands",
                        "llm": {"model": "gpt-4o-mini"},
                        "tools": [],
                    },
                    "workspace": {"working_dir": str(tmp_path)},
                    "autotitle": False,
                },
            )
            response.raise_for_status()
        service = server_context_of(app).conversation_service
        assert service is not None
        event_service = await service.get_event_service(conversation_id)
        assert event_service is not None
        capture = event_service.get_conversation()._trajectory
        assert capture is not None
        return capture._writer

    first_registry = None
    results = []
    shutdown = ConversationRegistry.shutdown

    async def drain_registry(registry):
        if registry is first_registry:
            results.extend(
                await asyncio.gather(
                    asyncio.to_thread(first_writer.flush),
                    asyncio.to_thread(other_writer.flush),
                )
            )
        await shutdown(registry)

    monkeypatch.setattr(ConversationRegistry, "shutdown", drain_registry)
    first, other = app_at("first", deferred), app_at("other")
    async with api_lifespan(other):
        other_writer = await open_capture(other, other_id)
        async with api_lifespan(first):
            if deferred:
                await first.state.init_service.initialize(InitRequest())
            first_writer = await open_capture(first, first_id)
            first_registry = server_context_of(first).conversation_registry
            write = trajectory_writer.JournalSessions.write

            def slow_write(sessions, journal, entries):
                if entries:
                    sleep(0.06)
                write(sessions, journal, entries)

            monkeypatch.setattr(trajectory_writer.JournalSessions, "write", slow_write)
            for writer in (first_writer, other_writer):
                for _ in range(16):
                    writer.submit(
                        trajectory_writer.CaptureWrite(
                            JournalEntry.prepare("event", {}), None
                        )
                    )

    assert results == [False, True]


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
