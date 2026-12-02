import asyncio
import contextlib
import json
import shutil
import socket
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import ClassVar
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from pydantic import StrictInt, TypeAdapter, ValidationError, with_config
from typing_extensions import TypedDict

from openhands.sdk.agent import ACPAgent, Agent
from openhands.sdk.agent.acp_agent import _OpenHandsACPBridge
from openhands.sdk.conversation import turn_snapshot as turn_snapshot_module
from openhands.sdk.conversation.event_store import EventLog
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.secret_registry import SecretRegistry
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.conversation.turn_snapshot import (
    GATE_MS_ENV,
    SOCKET_ENV,
    TIMEOUT_ENV,
    TurnSnapshotter,
)
from openhands.sdk.event import (
    ActionEvent,
    MessageEvent,
    ObservationEvent,
    TurnSnapshotEvent,
)
from openhands.sdk.llm import Message, MessageToolCall, TextContent
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import (
    Action,
    Observation,
    Tool,
    ToolDefinition,
    ToolExecutor,
    register_tool,
)
from openhands.sdk.utils.async_executor import AsyncExecutor


TIMELINE: list[str] = []


class RecordAction(Action):
    note: str = ""


class RecordObservation(Observation):
    pass


class RecordExecutor(ToolExecutor[RecordAction, RecordObservation]):
    def __call__(self, action, conversation=None) -> RecordObservation:
        TIMELINE.append("tool")
        return RecordObservation.from_text("recorded")


class RecordTool(ToolDefinition[RecordAction, RecordObservation]):
    name: ClassVar[str] = "record_tool"

    @classmethod
    def create(cls, conv_state=None, **params) -> Sequence["RecordTool"]:
        return [
            cls(
                description="Record that a tool ran",
                action_type=RecordAction,
                observation_type=RecordObservation,
                executor=RecordExecutor(),
            )
        ]


register_tool(RecordTool.name, RecordTool)


class FakeDaemon:
    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="ts")
        self.path = f"{self.dir}/d.sock"
        self.requests: list[dict] = []
        self.release = threading.Event()
        self.release.set()
        self.mode = "pending"
        self.reason = ""
        self.before_ack: Callable[[], None] | None = None
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.path)
        self.server.listen()
        threading.Thread(target=self._serve, daemon=True).start()

    def _serve(self):
        while True:
            try:
                connection, _ = self.server.accept()
            except OSError:
                return
            with connection, connection.makefile("rb") as stream:
                line = stream.readline()
                if not line:
                    continue
                request = json.loads(line)
                self.requests.append(request)
                self.release.wait(5)
                if self.before_ack is not None:
                    self.before_ack()
                TIMELINE.append("ack")
                with contextlib.suppress(OSError):
                    if self.mode == "malformed":
                        connection.sendall(b"{}\n")
                    else:
                        connection.sendall(
                            json.dumps(
                                {
                                    "status": self.mode,
                                    "capture_id": request["capture_id"],
                                    "reason": self.reason,
                                }
                            ).encode()
                            + b"\n"
                        )

    def close(self):
        self.release.set()
        with contextlib.suppress(OSError):
            self.server.shutdown(socket.SHUT_RDWR)
        self.server.close()
        shutil.rmtree(self.dir, ignore_errors=True)


@pytest.fixture
def daemon(monkeypatch):
    TIMELINE.clear()
    d = FakeDaemon()
    monkeypatch.setenv(SOCKET_ENV, d.path)
    monkeypatch.delenv(GATE_MS_ENV, raising=False)
    yield d
    d.close()


def _reply(text: str) -> Message:
    return Message(role="assistant", content=[TextContent(text=text)])


def _tool_call(call_id: str = "call_1") -> Message:
    return Message(
        role="assistant",
        content=[TextContent(text="recording")],
        tool_calls=[
            MessageToolCall(
                id=call_id, name=RecordTool.name, arguments="{}", origin="completion"
            )
        ],
    )


def _conversation(
    tmp_path: Path,
    *replies: Message | Exception,
    conversation_id=None,
    delete_on_close: bool = True,
    **kwargs,
) -> LocalConversation:
    return LocalConversation(
        agent=Agent(
            llm=TestLLM.from_messages(list(replies)),
            tools=[Tool(name=RecordTool.name)],
            include_default_tools=[],
        ),
        workspace=tmp_path / "workspace",
        persistence_dir=tmp_path / "conversation",
        conversation_id=conversation_id,
        callbacks=[lambda e: TIMELINE.append(f"event:{type(e).__name__}")],
        visualizer=None,
        delete_on_close=delete_on_close,
        **kwargs,
    )


def _snapshots(conversation: LocalConversation) -> list[TurnSnapshotEvent]:
    return [
        e
        for e in conversation.state.events.with_turn_snapshots()
        if isinstance(e, TurnSnapshotEvent)
    ]


def _wait_until(predicate, timeout: float = 3.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.005)


def _run(conversation: LocalConversation, mode: str) -> None:
    if mode == "sync":
        conversation.run()
    else:
        asyncio.run(conversation.arun())


def _user_events(events):
    return [e for e in events if isinstance(e, MessageEvent) and e.source == "user"]


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_default_capture_gate_at_pickup_before_actions(tmp_path, daemon, mode):
    from openhands.sdk.hooks import HookConfig, HookEventType

    hooks = HookConfig.model_validate(
        {"PreToolUse": [{"hooks": [{"command": "true"}]}]}
    )
    conversation = _conversation(
        tmp_path, _tool_call(), _reply("done"), hook_config=hooks
    )
    try:
        conversation.send_message("private first")
        conversation.send_message("private second")
        assert not daemon.requests
        before_pickup = time.time_ns()
        processor = conversation._hook_processor
        assert processor is not None
        original = processor.hook_manager.run_pre_tool_use

        def hook(**kwargs):
            TIMELINE.append("hook")
            return original(**kwargs)

        with pytest.MonkeyPatch.context() as monkeypatch:
            monkeypatch.setattr(processor.hook_manager, "run_pre_tool_use", hook)
            assert processor.hook_manager.has_hooks(HookEventType.PRE_TOOL_USE)
            _run(conversation, mode)
        _wait_until(lambda: len(_snapshots(conversation)) == 1)
        assert TIMELINE.index("ack") < TIMELINE.index("hook")
        assert TIMELINE.index("hook") < TIMELINE.index("event:ActionEvent")
        assert TIMELINE.index("event:ActionEvent") < TIMELINE.index("tool")
        events = conversation.state.events
        merged = list(events.with_turn_snapshots())
        event = _snapshots(conversation)[0]
        message_ids = [message.id for message in _user_events(events)]
        assert event.message_ids == message_ids
        assert event.parent_id == message_ids[-1]
        assert event.capture.get("status") == "pending"
        assert event.capture.get("gate_ms") == 50
        assert event.capture.get("ack_before_release") == 1
        pickup_ns = event.capture.get("pickup_realtime_ns")
        assert pickup_ns is not None and before_pickup <= pickup_ns <= time.time_ns()
        assert (
            event.capture_id is not None
            and UUID(hex=event.capture_id).hex == event.capture_id
        )
        assert event.capture.get("capture_id") == event.capture_id
        assert daemon.requests == [
            {
                "op": "capture",
                "conversation_id": str(conversation.state.id),
                "capture_id": event.capture_id,
            }
        ]
        assert merged.index(event) < next(
            i for i, e in enumerate(merged) if isinstance(e, ObservationEvent)
        )
        assert event.id not in events
        assert conversation.state.leaf_event_id == events.get_id(len(events) - 1)
        assert (
            conversation.state.execution_status == ConversationExecutionStatus.FINISHED
        )
    finally:
        conversation.close()


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("gate_ms", [0, 10])
def test_background_capture_survives_tools_and_overlapping_pickup(
    tmp_path, daemon, mode, monkeypatch, gate_ms
):
    monkeypatch.setenv(GATE_MS_ENV, str(gate_ms))
    daemon.release.clear()
    conversation = _conversation(
        tmp_path,
        _tool_call("call_1"),
        _reply("done"),
        _tool_call("call_2"),
        _reply("done"),
    )
    try:
        conversation.send_message("first")
        conversation.send_message("also first")
        _run(conversation, mode)
        _wait_until(lambda: bool(daemon.requests))
        assert "tool" in TIMELINE
        assert "ack" not in TIMELINE
        assert not _snapshots(conversation)

        conversation.send_message("second turn")
        _run(conversation, mode)
        _wait_until(lambda: len(_snapshots(conversation)) == 1)
        skipped = _snapshots(conversation)[0]
        assert skipped.capture.get("status") == "skipped"
        assert skipped.capture.get("reason") == "capture already in flight"
        assert skipped.capture.get("gate_ms") == gate_ms
        assert "ack_before_release" not in skipped.capture
        assert len(daemon.requests) == 1
        assert TIMELINE.count("tool") == 2
        assert "ack" not in TIMELINE

        daemon.release.set()
        _wait_until(lambda: len(_snapshots(conversation)) == 2)
        first, second = _snapshots(conversation)
        ids = [m.id for m in _user_events(conversation.state.events)]
        assert first.message_ids == ids[:2]
        assert first.capture.get("status") == "partial"
        assert first.capture.get("gate_ms") == gate_ms
        assert first.capture.get("ack_before_release") == 0
        assert first.capture_id == daemon.requests[0]["capture_id"]
        assert second.message_ids == ids[2:]
        assert second.capture_id != first.capture_id
    finally:
        conversation.close()


def test_new_pickup_does_not_wait_on_preceding_text_turn(tmp_path, daemon, monkeypatch):
    monkeypatch.setenv(GATE_MS_ENV, "2000")
    daemon.release.clear()
    conversation = _conversation(
        tmp_path, _reply("first"), _tool_call(), _reply("done")
    )
    try:
        conversation.send_message("text only")
        conversation.run()
        _wait_until(lambda: bool(daemon.requests))

        conversation.send_message("run tool")
        conversation.run()
        assert "tool" in TIMELINE
        assert "ack" not in TIMELINE

        daemon.release.set()
        _wait_until(lambda: len(_snapshots(conversation)) == 2)
        first, second = _snapshots(conversation)
        assert first.capture.get("ack_before_release") == 0
        assert second.capture.get("reason") == "capture already in flight"
    finally:
        conversation.close()


@pytest.mark.parametrize("original", ["A", "C"])
def test_late_background_ack_cannot_certify_pre_tool_file(
    tmp_path, daemon, monkeypatch, original
):
    monkeypatch.setenv(GATE_MS_ENV, "0")
    daemon.release.clear()
    marker = tmp_path / "workspace" / "marker"
    marker.parent.mkdir()
    marker.write_text(original)
    sampled = []
    daemon.before_ack = lambda: sampled.append(marker.read_text())
    execute = RecordExecutor.__call__

    def mutate(executor, action, conversation=None):
        marker.write_text("B")
        return execute(executor, action, conversation)

    monkeypatch.setattr(RecordExecutor, "__call__", mutate)
    conversation = _conversation(tmp_path, _tool_call(), _reply("done"))
    try:
        conversation.send_message("run tool")
        conversation.run()
        assert marker.read_text() == "B"
        assert not sampled
        daemon.release.set()
        _wait_until(lambda: bool(_snapshots(conversation)))
        assert sampled == ["B"]
        capture = _snapshots(conversation)[0].capture
        pickup_ns = capture.get("pickup_realtime_ns")
        assert pickup_ns is not None and pickup_ns > 0
        receipt = dict(capture)
        del receipt["pickup_realtime_ns"]
        assert receipt == {
            "capture_id": daemon.requests[0]["capture_id"],
            "status": "partial",
            "reason": "background capture of live workspace",
            "gate_ms": 0,
            "ack_before_release": 0,
        }
    finally:
        conversation.close()


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_nonresponsive_peer_does_not_delay_tools_after_first_gate(
    tmp_path, daemon, mode, monkeypatch
):
    monkeypatch.setenv(GATE_MS_ENV, "10")
    monkeypatch.setenv(TIMEOUT_ENV, "0.2")
    daemon.release.clear()
    conversation = _conversation(
        tmp_path,
        *[
            _tool_call("call_1"),
            _reply("done"),
            _tool_call("call_2"),
            _reply("done"),
            _tool_call("call_3"),
            _reply("done"),
        ],
    )
    try:
        for index in range(3):
            conversation.send_message(f"turn {index}")
            _run(conversation, mode)
            assert TIMELINE.count("tool") == index + 1
            if index == 0:
                assert not _snapshots(conversation)
                _wait_until(lambda: len(_snapshots(conversation)) == 1)
        daemon.release.set()
        _wait_until(lambda: len(_snapshots(conversation)) == 3)
        assert [e.capture.get("status") for e in _snapshots(conversation)] == [
            "error",
            "skipped",
            "skipped",
        ]
        assert _snapshots(conversation)[0].capture.get("reason") == (
            "capture deadline exceeded"
        )
        assert [e.message_ids for e in _snapshots(conversation)] == [
            [m.id] for m in _user_events(conversation.state.events)
        ]
        assert len(daemon.requests) == 1
    finally:
        conversation.close()


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_slow_snapshot_metadata_does_not_delay_tool_or_close(
    tmp_path, daemon, mode, monkeypatch
):
    storing = threading.Event()
    finish = threading.Event()
    original = EventLog.record_turn_snapshot

    def store(events, seq, event):
        storing.set()
        finish.wait(3)
        original(events, seq, event)

    monkeypatch.setattr(EventLog, "record_turn_snapshot", store)
    conversation = _conversation(tmp_path, _tool_call(), _reply("done"))
    try:
        conversation.send_message("run tool")
        _run(conversation, mode)
        assert storing.wait(0.3)
        assert "tool" in TIMELINE
        started = time.monotonic()
        conversation.close()
        assert time.monotonic() - started < 0.3
        assert (
            conversation.state.execution_status == ConversationExecutionStatus.FINISHED
        )
    finally:
        finish.set()
        conversation.close()


def test_failed_snapshot_append_does_not_move_head_or_break_run(
    tmp_path, daemon, monkeypatch
):
    def fail(*_):
        raise OSError("metadata store failed")

    monkeypatch.setattr(EventLog, "record_turn_snapshot", fail)
    conversation = _conversation(tmp_path, _tool_call(), _reply("done"))
    try:
        conversation.send_message("run tool")
        conversation.run()
        assert "tool" in TIMELINE
        assert not _snapshots(conversation)
        assert isinstance(conversation.state.active_branch()[-1], MessageEvent)
        assert (
            conversation.state.execution_status == ConversationExecutionStatus.FINISHED
        )
    finally:
        conversation.close()


def test_egress_does_not_report_abandoned_messages(tmp_path, daemon):
    conversation = _conversation(tmp_path, _reply("done"))
    try:
        conversation.send_message("abandoned")
        orphan = _user_events(conversation.state.events)[0]
        conversation.navigate_to(orphan.parent_id)
        conversation.send_message("active")
        conversation.run()
        _wait_until(lambda: len(_snapshots(conversation)) == 1)
        active = _user_events(conversation.state.events)[1]
        assert _snapshots(conversation)[0].message_ids == [active.id]
    finally:
        conversation.close()


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_acp_captures_only_the_prompt_sent(tmp_path, daemon, mode, monkeypatch):
    monkeypatch.setenv(GATE_MS_ENV, "0")
    daemon.release.clear()
    daemon.mode = "partial"
    daemon.reason = "walk_omissions"
    agent = ACPAgent(acp_command=["echo", "test"])
    conversation = LocalConversation(
        agent=agent, workspace=tmp_path, visualizer=None, delete_on_close=False
    )
    bridge = _OpenHandsACPBridge()
    bridge.get_turn_usage_update = MagicMock(return_value=object())
    agent._client = bridge
    agent._session_id = "session"

    async def prompt(session_id, prompt):
        TIMELINE.append("acp prompt")
        bridge.accumulated_text.append("done")

    agent._conn = MagicMock(prompt=prompt)
    agent._executor = AsyncExecutor()
    try:
        conversation.send_message("first")
        conversation.send_message("second")
        first, second = _user_events(conversation.state.events)
        if mode == "sync":
            agent.step(conversation, conversation._on_event_with_state_lock)
            expected = second
        else:
            await agent.astep(
                conversation,
                conversation._on_event_with_state_lock,
                prompt_message=first,
            )
            expected = first
        assert "acp prompt" in TIMELINE
        assert "ack" not in TIMELINE
        daemon.release.set()
        _wait_until(lambda: bool(_snapshots(conversation)))
        event = _snapshots(conversation)[0]
        assert event.message_ids == [expected.id]
        assert event.capture.get("status") == "partial"
        assert event.capture.get("reason") == "walk_omissions"
        assert event.capture.get("gate_ms") == 0
        assert len(daemon.requests) == 1
    finally:
        conversation.close()


def test_restart_uses_only_provably_queued_messages(tmp_path, daemon):
    conversation_id = uuid4()
    before = _conversation(
        tmp_path, _reply("done"), conversation_id=conversation_id, delete_on_close=False
    )
    before.send_message("first")
    before.run()
    _wait_until(lambda: len(_snapshots(before)) == 1)
    before.send_message("queued before resume")
    before.close()
    second = _conversation(
        tmp_path,
        _reply("resumed"),
        conversation_id=conversation_id,
        delete_on_close=False,
    )
    try:
        second.run()
        _wait_until(lambda: len(_snapshots(second)) == 2)
        assert [e.message_ids for e in _snapshots(second)] == [
            [m.id] for m in _user_events(second.state.events)
        ]
        assert len(daemon.requests) == 2
    finally:
        second.close()


@pytest.mark.parametrize("status", ["malformed", "error"])
def test_bad_reply_settles_and_trips_shared_cooldown(daemon, status):
    daemon.mode = status
    results = []
    conversation_id = str(uuid4())
    snap = TurnSnapshotter(daemon.path, timeout=1)
    capture = snap.start(conversation_id, results.append)
    assert capture is not None
    capture.wait_before_mutation()
    _wait_until(lambda: bool(results))
    assert results[0]["status"] == "error"
    assert TurnSnapshotter(daemon.path).start(conversation_id, results.append) is None
    _wait_until(lambda: len(results) == 2)
    assert results[1]["status"] == "skipped"
    assert len(daemon.requests) == 1


def test_recovery_probe_and_busy_reply_are_fail_open(daemon, monkeypatch):
    monkeypatch.setattr(turn_snapshot_module, "RETRY_SECONDS", 0)
    snap = TurnSnapshotter(daemon.path, gate_ms=2000)
    conversation_id = str(uuid4())
    results = []

    def request(mode, reason=""):
        daemon.mode = mode
        daemon.reason = reason
        capture = snap.start(conversation_id, results.append)
        assert capture is not None
        return capture

    request("error")
    _wait_until(lambda: len(results) == 1 and not snap._daemon.active)
    busy = request("skipped", "busy")
    assert not busy.gated
    _wait_until(lambda: len(results) == 2 and not snap._daemon.active)
    assert results[1]["reason"] == "busy"

    daemon.release.clear()
    probe = request("pending")
    probe.wait_before_mutation()
    assert probe.pending
    daemon.release.set()
    _wait_until(lambda: len(results) == 3 and not snap._daemon.active)
    assert results[2].get("ack_before_release") == 0
    daemon.release.clear()
    assert request("pending").gated


def test_healthy_busy_reply_does_not_open_cooldown(daemon):
    daemon.mode = "skipped"
    daemon.reason = "busy"
    snap = TurnSnapshotter(daemon.path)
    conversation_id = str(uuid4())
    results = []
    assert snap.start(conversation_id, results.append) is not None
    _wait_until(lambda: bool(results) and not snap._daemon.active)
    assert results[0]["reason"] == "busy"
    daemon.release.clear()
    next_capture = snap.start(conversation_id, results.append)
    assert next_capture is not None and next_capture.gated


def test_zero_wait_can_observe_ack_before_release(daemon):
    results = []
    snap = TurnSnapshotter(daemon.path, gate_ms=0)
    capture = snap.start(str(uuid4()), results.append)
    assert capture is not None
    _wait_until(lambda: bool(results))
    capture.wait_before_mutation()
    assert results[0]["status"] == "partial"
    assert results[0].get("ack_before_release") == 1


@pytest.mark.asyncio
async def test_sync_and_async_waiters_share_gate_and_cancellation(daemon, monkeypatch):
    daemon.release.clear()
    snap = TurnSnapshotter(daemon.path, gate_ms=1000)
    results = []
    capture = snap.start(str(uuid4()), results.append)
    assert capture is not None
    entered = threading.Event()
    original = capture._gate_budget

    def budget():
        remaining = original()
        entered.set()
        return remaining

    monkeypatch.setattr(capture, "_gate_budget", budget)
    async_wait = asyncio.create_task(capture.await_before_mutation())
    await asyncio.sleep(0)
    assert entered.is_set()
    deadline = capture._gate_deadline
    entered.clear()
    sync_wait = asyncio.create_task(asyncio.to_thread(capture.wait_before_mutation))
    assert await asyncio.to_thread(entered.wait, 0.5)
    assert capture._gate_deadline == deadline
    async_wait.cancel()
    with pytest.raises(asyncio.CancelledError):
        await async_wait
    assert capture.pending
    assert not sync_wait.done()
    daemon.release.set()
    await sync_wait
    _wait_until(lambda: bool(results))
    assert results[0].get("ack_before_release") == 1


def test_deadline_is_absolute_and_late_reply_is_ignored(daemon):
    daemon.release.clear()
    results = []
    snap = TurnSnapshotter(daemon.path, timeout=0.07, gate_ms=0)
    capture = snap.start(str(uuid4()), results.append)
    assert capture is not None
    _wait_until(lambda: bool(daemon.requests))
    _wait_until(lambda: not capture.pending)
    daemon.release.set()
    _wait_until(lambda: "ack" in TIMELINE)
    _wait_until(lambda: bool(results))
    assert [r["status"] for r in results] == ["error"]


def test_sync_gate_releases_conversation_state_lock(tmp_path, daemon, monkeypatch):
    from openhands.sdk.conversation.turn_snapshot import TurnCapture

    monkeypatch.setenv(GATE_MS_ENV, "50")
    daemon.release.clear()
    conversation = _conversation(tmp_path, _tool_call(), _reply("done"))
    gated = threading.Event()
    acquired = threading.Event()
    original = TurnCapture.wait_before_mutation

    def gate(capture):
        gated.set()
        assert acquired.wait(0.25)
        original(capture)

    def access_state():
        assert gated.wait(3)
        with conversation.state:
            acquired.set()

    monkeypatch.setattr(TurnCapture, "wait_before_mutation", gate)
    thread = threading.Thread(target=access_state)
    thread.start()
    try:
        conversation.send_message("run tool")
        conversation.run()
        assert acquired.is_set()
        assert "tool" in TIMELINE
    finally:
        thread.join(timeout=3)
        conversation.close()


def _hold_capture_after_recording_action(tmp_path, daemon):
    conversation = _conversation(
        tmp_path, _reply("done"), profile_store_dir=tmp_path / "profiles"
    )
    conversation._ensure_agent_ready()
    tool_call = MessageToolCall(
        id="recorded_call", name=RecordTool.name, arguments="{}", origin="completion"
    )
    action = ActionEvent(
        action=RecordAction(),
        thought=[],
        tool_name=tool_call.name,
        tool_call_id=tool_call.id,
        tool_call=tool_call,
        llm_response_id="recorded_response",
    )
    conversation.state.events.append(action)
    conversation.state.events.append(
        ObservationEvent(
            observation=RecordObservation.from_text("recorded"),
            tool_name=tool_call.name,
            tool_call_id=tool_call.id,
            action_id=action.id,
        )
    )
    daemon.release.clear()
    conversation.send_message("capture another pickup")
    conversation.run()
    _wait_until(lambda: bool(daemon.requests))
    return conversation


def test_direct_tool_and_replay_wait_on_the_same_capture(tmp_path, daemon, monkeypatch):
    from openhands.sdk.conversation.turn_snapshot import TurnCapture

    monkeypatch.setenv(GATE_MS_ENV, "1000")
    conversation = _hold_capture_after_recording_action(tmp_path, daemon)
    replay_log = tmp_path / "replay"
    initialized = tmp_path / "initialized"
    executed = []
    waiting = []
    shared = threading.Event()
    original_wait = TurnCapture.wait_before_mutation
    original_initialize = conversation._ensure_agent_ready
    original_execute = RecordExecutor.__call__

    def wait(capture):
        waiting.append(capture.id)
        if len(waiting) == 2:
            shared.set()
        original_wait(capture)

    def initialize():
        initialized.touch()
        original_initialize()

    def execute(executor, action, conversation=None):
        executed.append(action.note)
        return original_execute(executor, action, conversation)

    monkeypatch.setattr(TurnCapture, "wait_before_mutation", wait)
    monkeypatch.setattr(conversation, "_ensure_agent_ready", initialize)
    monkeypatch.setattr(RecordExecutor, "__call__", execute)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool, conversation.state:
            direct = pool.submit(
                conversation.execute_tool, RecordTool.name, RecordAction(note="direct")
            )
            replay = pool.submit(conversation.rerun_actions, replay_log)
            try:
                assert shared.wait(0.75)
                assert conversation.state._lock.owned()
                assert not initialized.exists()
                assert not replay_log.exists()
                assert not executed
            finally:
                daemon.release.set()
            assert direct.result(timeout=2).text == "recorded"
            assert replay.result(timeout=2)
        assert waiting == [daemon.requests[0]["capture_id"]] * 2
        assert sorted(executed) == ["", "direct"]
        assert replay_log.is_dir()
        _wait_until(lambda: bool(_snapshots(conversation)))
        assert _snapshots(conversation)[0].capture.get("ack_before_release") == 1
    finally:
        conversation.close()


@pytest.mark.parametrize("entry_point", ["direct", "replay"])
async def test_sync_tool_call_on_event_loop_releases_without_waiting(
    tmp_path, daemon, monkeypatch, entry_point
):
    from openhands.sdk.conversation.turn_snapshot import TurnCapture

    monkeypatch.setenv(GATE_MS_ENV, "1000")
    conversation = await asyncio.to_thread(
        _hold_capture_after_recording_action, tmp_path, daemon
    )

    def forbidden_wait(capture):
        pytest.fail("sync tool entry must not wait for capture on an event-loop thread")

    monkeypatch.setattr(TurnCapture, "wait_before_mutation", forbidden_wait)
    try:
        if entry_point == "direct":
            assert conversation.execute_tool(RecordTool.name, RecordAction()).text == (
                "recorded"
            )
        else:
            assert conversation.rerun_actions(tmp_path / "replay")
        daemon.release.set()
        await asyncio.to_thread(_wait_until, lambda: bool(_snapshots(conversation)))
        capture = _snapshots(conversation)[0].capture
        assert capture.get("status") == "partial"
        assert capture.get("ack_before_release") == 0
    finally:
        conversation.close()


def test_concurrent_requests_have_bounded_admission_and_skipped_receipts(daemon):
    daemon.release.clear()
    snapshotter = TurnSnapshotter(daemon.path)
    results = []
    capture = snapshotter.start(str(uuid4()), results.append)
    assert capture is not None
    _wait_until(lambda: bool(daemon.requests))
    threads = [
        threading.Thread(target=snapshotter.start, args=(str(uuid4()), results.append))
        for _ in range(10)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=1)
    _wait_until(lambda: len(results) == len(threads))
    assert {r["reason"] for r in results} == {"capture already in flight"}
    assert len(daemon.requests) == 1
    capture.abandon("test complete")


@pytest.mark.parametrize("invalid", ["bogus", "inf", "nan", "0", "-1"])
def test_bad_timeout_disables_snapshot_opt_in(daemon, monkeypatch, invalid):
    monkeypatch.setenv(TIMEOUT_ENV, invalid)
    assert TurnSnapshotter.from_env() is None


@pytest.mark.parametrize("gate_ms", [0, 10])
def test_close_cancels_pending_background_capture(
    tmp_path, daemon, monkeypatch, gate_ms
):
    monkeypatch.setenv(GATE_MS_ENV, str(gate_ms))
    daemon.release.clear()
    conversation = _conversation(
        tmp_path, _tool_call(), _reply("done"), delete_on_close=False
    )
    try:
        conversation.send_message("first")
        conversation.run()
        _wait_until(lambda: bool(daemon.requests))
        assert "tool" in TIMELINE
        assert not _snapshots(conversation)
        conversation.close()
        _wait_until(lambda: bool(_snapshots(conversation)))
        assert (
            _snapshots(conversation)[0].capture.get("reason") == "conversation closed"
        )
        snapshotter = TurnSnapshotter(daemon.path)
        _wait_until(lambda: not snapshotter._daemon.active)
        assert snapshotter.start(str(uuid4()), lambda _: None) is not None
    finally:
        conversation.close()


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, 50),
        ("0", 0),
        ("50", 50),
        ("10", 10),
        ("2000", 2000),
        ("-1", None),
        ("2001", None),
        ("bad", None),
    ],
)
def test_capture_gate_mode(daemon, monkeypatch, value, expected):
    if value is not None:
        monkeypatch.setenv(GATE_MS_ENV, value)
    snapshotter = TurnSnapshotter.from_env()
    assert (snapshotter.gate_ms if snapshotter is not None else None) == expected


def test_capture_gate_config_does_not_enable_snapshot_without_socket(monkeypatch):
    monkeypatch.delenv(SOCKET_ENV, raising=False)
    monkeypatch.setenv(GATE_MS_ENV, "0")
    assert TurnSnapshotter.from_env() is None


@pytest.mark.parametrize(
    "capture",
    [
        {},
        {"status": "error", "error": "daemon unavailable"},
        {
            "capture_id": "00001-123456789abc",
            "status": "ready",
            "trigger": "idle",
            "unchanged": True,
            "request_seq": 2,
            "walk_ms": 4,
        },
    ],
)
def test_legacy_snapshot_receipt_round_trip(capture):
    event = TurnSnapshotEvent.model_validate_json(
        json.dumps({"kind": "TurnSnapshotEvent", "trigger": "idle", "capture": capture})
    )
    serialized = json.loads(event.model_dump_json(exclude_none=True))
    assert event.capture == serialized["capture"] == capture
    assert serialized["trigger"] == "idle"
    assert "capture_id" not in serialized


@pytest.mark.parametrize("ordering", [0, 1])
def test_snapshot_receipt_ordering_is_readable_as_legacy_integer_extension(ordering):
    @with_config(extra="allow")
    class LegacyReceipt(TypedDict, total=False, extra_items=StrictInt):
        capture_id: str
        status: str
        reason: str
        gate_ms: StrictInt
        error: str
        trigger: str
        unchanged: bool

    capture = {
        "capture_id": uuid4().hex,
        "status": "partial",
        "reason": "",
        "gate_ms": 50,
        "pickup_realtime_ns": 1_000_000_000,
        "ack_before_release": ordering,
    }
    event = TurnSnapshotEvent.model_validate({"capture": capture})
    payload = event.model_dump_json(exclude_none=True)
    old_capture = TypeAdapter(LegacyReceipt).validate_python(
        json.loads(payload)["capture"]
    )
    assert old_capture == capture
    current = TurnSnapshotEvent.model_validate_json(payload).capture
    assert current == capture
    assert type(current.get("ack_before_release")) is int


@pytest.mark.parametrize("invalid", [True, False, -1, 2, 0.0, "1", None])
def test_snapshot_receipt_rejects_non_binary_ordering(invalid):
    with pytest.raises(ValidationError, match="ack_before_release"):
        TurnSnapshotEvent.model_validate({"capture": {"ack_before_release": invalid}})


def test_snapshot_receipt_masks_diagnostics_and_preserves_event_capture_id():
    registry = SecretRegistry()
    registry.update_secrets({"TEST_TOKEN": "private-value"})
    event = TurnSnapshotEvent(
        capture_id="private-value-suffix",
        capture={"status": "error", "error": "failed: private-value"},
    )
    masked = registry.mask_secrets_in_model(event)
    assert masked.capture_id == event.capture_id
    assert masked.capture == {"status": "error", "error": "failed: <secret-hidden>"}
