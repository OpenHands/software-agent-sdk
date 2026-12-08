import asyncio
import contextlib
import json
import shutil
import socket
import tempfile
import threading
import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import ClassVar
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from pydantic import ValidationError

from openhands.sdk.agent import ACPAgent, Agent
from openhands.sdk.agent.acp_agent import _OpenHandsACPBridge
from openhands.sdk.conversation import turn_pickup as turn_pickup_module
from openhands.sdk.conversation.event_store import EventLog
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.conversation.turn_pickup import (
    MAX_HOOK_SECONDS,
    SOCKET_ENV,
    TIMEOUT_ENV,
    TurnPickupHook,
)
from openhands.sdk.event import (
    ActionEvent,
    MessageEvent,
    ObservationEvent,
    TurnPickupEvent,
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


class FakeEndpoint:
    def __init__(self):
        self.dir = tempfile.mkdtemp(prefix="rv-pickup-")
        self.path = f"{self.dir}/d.sock"
        self.requests: list[dict] = []
        self.finished: list[dict] = []
        self.release = threading.Event()
        self.release.set()
        self.mode = "acknowledged"
        self.reason = ""
        self.response_id: str | None = None
        self.receipt: dict[str, object] = {"label": "ready", "count": 1, "ok": True}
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
                if request.get("op") == "turn_finished":
                    self.finished.append(request)
                    with contextlib.suppress(OSError):
                        connection.sendall(b'{"status":"acknowledged"}\n')
                    continue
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
                                    "pickup_id": self.response_id
                                    or request["pickup_id"],
                                    "receipt": {**self.receipt, "detail": self.reason},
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
def endpoint(monkeypatch):
    TIMELINE.clear()
    d = FakeEndpoint()
    monkeypatch.setenv(SOCKET_ENV, d.path)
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


def _pickups(conversation: LocalConversation) -> list[TurnPickupEvent]:
    return [
        e
        for e in conversation.state.events.with_turn_pickups()
        if isinstance(e, TurnPickupEvent)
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
def test_pickup_links_queued_messages_without_changing_tool_order(
    tmp_path, endpoint, mode
):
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
        assert not endpoint.requests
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
        _wait_until(lambda: len(_pickups(conversation)) == 1)
        assert TIMELINE.index("hook") < TIMELINE.index("event:ActionEvent")
        assert TIMELINE.index("event:ActionEvent") < TIMELINE.index("tool")
        events = conversation.state.events
        merged = list(events.with_turn_pickups())
        event = _pickups(conversation)[0]
        message_ids = [message.id for message in _user_events(events)]
        assert event.message_ids == message_ids
        assert event.parent_id == message_ids[-1]
        assert event.status == "acknowledged"
        assert event.wait_ms is None and event.ack_before_release is None
        pickup_ns = event.pickup_realtime_ns
        assert pickup_ns is not None and before_pickup <= pickup_ns <= time.time_ns()
        assert UUID(hex=event.pickup_id).hex == event.pickup_id
        assert event.receipt == {**endpoint.receipt, "detail": ""}
        assert endpoint.requests == [
            {
                "op": "turn_pickup",
                "conversation_id": str(conversation.state.id),
                "pickup_id": event.pickup_id,
                "message_ids": message_ids,
                "pickup_realtime_ns": pickup_ns,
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
def test_background_pickup_survives_tools_and_overlapping_pickup(
    tmp_path, endpoint, mode
):
    endpoint.release.clear()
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
        _wait_until(lambda: bool(endpoint.requests))
        assert "tool" in TIMELINE
        assert "ack" not in TIMELINE
        assert not _pickups(conversation)

        conversation.send_message("second turn")
        _run(conversation, mode)
        _wait_until(lambda: len(_pickups(conversation)) == 1)
        skipped = _pickups(conversation)[0]
        assert skipped.status == "skipped"
        assert skipped.reason == "hook already in flight"
        assert len(endpoint.requests) == 1
        assert TIMELINE.count("tool") == 2
        assert "ack" not in TIMELINE

        endpoint.release.set()
        _wait_until(lambda: len(_pickups(conversation)) == 2)
        first, second = _pickups(conversation)
        ids = [m.id for m in _user_events(conversation.state.events)]
        assert first.message_ids == ids[:2]
        assert first.status == "acknowledged"
        assert first.pickup_id == endpoint.requests[0]["pickup_id"]
        assert second.message_ids == ids[2:]
        assert second.pickup_id != first.pickup_id
    finally:
        conversation.close()


def test_new_pickup_does_not_wait_on_preceding_text_turn(tmp_path, endpoint):
    endpoint.release.clear()
    conversation = _conversation(
        tmp_path, _reply("first"), _tool_call(), _reply("done")
    )
    try:
        conversation.send_message("text only")
        conversation.run()
        _wait_until(lambda: bool(endpoint.requests))

        conversation.send_message("run tool")
        conversation.run()
        assert "tool" in TIMELINE
        assert "ack" not in TIMELINE

        endpoint.release.set()
        _wait_until(lambda: len(_pickups(conversation)) == 2)
        _, second = _pickups(conversation)
        assert second.reason == "hook already in flight"
    finally:
        conversation.close()


@pytest.mark.parametrize("original", ["A", "C"])
def test_tool_mutates_before_hook_response(tmp_path, endpoint, monkeypatch, original):
    endpoint.release.clear()
    marker = tmp_path / "workspace" / "marker"
    marker.parent.mkdir()
    marker.write_text(original)
    sampled = []
    endpoint.before_ack = lambda: sampled.append(marker.read_text())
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
        endpoint.release.set()
        _wait_until(lambda: bool(_pickups(conversation)))
        assert sampled == ["B"]
        pickup = _pickups(conversation)[0]
        assert pickup.pickup_realtime_ns is not None and pickup.pickup_realtime_ns > 0
        assert pickup.pickup_id == endpoint.requests[0]["pickup_id"]
        assert pickup.status == "acknowledged"
        assert pickup.receipt == {**endpoint.receipt, "detail": ""}
    finally:
        conversation.close()


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_nonresponsive_peer_times_out_without_delaying_tools(
    tmp_path, endpoint, mode, monkeypatch
):
    monkeypatch.setenv(TIMEOUT_ENV, "0.2")
    endpoint.release.clear()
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
                assert not _pickups(conversation)
                _wait_until(lambda: len(_pickups(conversation)) == 1)
        endpoint.release.set()
        _wait_until(lambda: len(_pickups(conversation)) == 3)
        assert [e.status for e in _pickups(conversation)] == [
            "error",
            "skipped",
            "skipped",
        ]
        assert _pickups(conversation)[0].reason == ("hook deadline exceeded")
        assert [e.message_ids for e in _pickups(conversation)] == [
            [m.id] for m in _user_events(conversation.state.events)
        ]
        assert len(endpoint.requests) == 1
    finally:
        conversation.close()


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_slow_pickup_metadata_does_not_delay_tool_or_close(
    tmp_path, endpoint, mode, monkeypatch
):
    storing = threading.Event()
    finish = threading.Event()
    original = EventLog.record_turn_pickup

    def store(events, seq, event):
        storing.set()
        finish.wait(3)
        original(events, seq, event)

    monkeypatch.setattr(EventLog, "record_turn_pickup", store)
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


def test_failed_pickup_append_does_not_move_head_or_break_run(
    tmp_path, endpoint, monkeypatch
):
    def fail(*_):
        raise OSError("metadata store failed")

    monkeypatch.setattr(EventLog, "record_turn_pickup", fail)
    conversation = _conversation(tmp_path, _tool_call(), _reply("done"))
    try:
        conversation.send_message("run tool")
        conversation.run()
        assert "tool" in TIMELINE
        assert not _pickups(conversation)
        assert isinstance(conversation.state.active_branch()[-1], MessageEvent)
        assert (
            conversation.state.execution_status == ConversationExecutionStatus.FINISHED
        )
    finally:
        conversation.close()


def test_egress_does_not_report_abandoned_messages(tmp_path, endpoint):
    conversation = _conversation(tmp_path, _reply("done"))
    try:
        conversation.send_message("abandoned")
        orphan = _user_events(conversation.state.events)[0]
        conversation.navigate_to(orphan.parent_id)
        conversation.send_message("active")
        conversation.run()
        _wait_until(lambda: len(_pickups(conversation)) == 1)
        active = _user_events(conversation.state.events)[1]
        assert _pickups(conversation)[0].message_ids == [active.id]
    finally:
        conversation.close()


@pytest.mark.parametrize("mode", ["sync", "async"])
async def test_acp_pickups_only_the_prompt_sent(tmp_path, endpoint, mode, monkeypatch):
    endpoint.release.clear()
    endpoint.mode = "acknowledged"
    endpoint.reason = "provider detail"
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
        endpoint.release.set()
        _wait_until(lambda: bool(_pickups(conversation)))
        event = _pickups(conversation)[0]
        assert event.message_ids == [expected.id]
        assert event.status == "acknowledged"
        assert event.receipt["detail"] == "provider detail"
        assert len(endpoint.requests) == 1
    finally:
        conversation.close()


def test_restart_uses_only_provably_queued_messages(tmp_path, endpoint):
    conversation_id = uuid4()
    before = _conversation(
        tmp_path, _reply("done"), conversation_id=conversation_id, delete_on_close=False
    )
    before.send_message("first")
    before.run()
    _wait_until(lambda: len(_pickups(before)) == 1)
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
        _wait_until(lambda: len(_pickups(second)) == 2)
        assert [e.message_ids for e in _pickups(second)] == [
            [m.id] for m in _user_events(second.state.events)
        ]
        assert len(endpoint.requests) == 2
    finally:
        second.close()


@pytest.mark.parametrize(
    "invalid_reply",
    [{"response_id": "wrong"}, {"receipt": {"nested": {}}}, {"reason": "x" * 4096}],
)
def test_unusable_hook_responses_fail_open(endpoint, invalid_reply):
    for key, value in invalid_reply.items():
        setattr(endpoint, key, value)
    results = []
    hook = TurnPickupHook(endpoint.path)
    pickup = hook.start(str(uuid4()), ["message"], time.time_ns(), results.append)
    assert pickup is not None
    _wait_until(lambda: bool(results))
    assert results == [
        {
            "pickup_id": pickup.id,
            "status": "error",
            "reason": "hook request failed",
        }
    ]


def test_provider_details_are_masked_in_persisted_receipt(tmp_path, endpoint):
    endpoint.reason = "detail: private-value"
    conversation = _conversation(
        tmp_path, _reply("done"), secrets={"TEST_TOKEN": "private-value"}
    )
    try:
        conversation.send_message("run")
        conversation.run()
        _wait_until(lambda: bool(_pickups(conversation)))
        event = _pickups(conversation)[0]
        assert event.receipt["detail"] == "detail: <secret-hidden>"
        assert event.pickup_id == endpoint.requests[0]["pickup_id"]
    finally:
        conversation.close()


@pytest.mark.parametrize("status", ["malformed", "error"])
def test_bad_reply_settles_and_trips_shared_cooldown(endpoint, status):
    endpoint.mode = status
    results = []
    conversation_id = str(uuid4())
    snap = TurnPickupHook(endpoint.path, timeout=1)
    pickup = snap.start(conversation_id, ["message"], time.time_ns(), results.append)
    assert pickup is not None
    _wait_until(lambda: bool(results))
    assert results[0]["status"] == "error"
    assert (
        TurnPickupHook(endpoint.path).start(
            conversation_id, ["message"], time.time_ns(), results.append
        )
        is None
    )
    _wait_until(lambda: len(results) == 2)
    assert results[1]["status"] == "skipped"
    assert len(endpoint.requests) == 1


def test_recovery_probe_and_busy_reply_are_fail_open(endpoint, monkeypatch):
    monkeypatch.setattr(turn_pickup_module, "RETRY_SECONDS", 0)
    snap = TurnPickupHook(endpoint.path)
    conversation_id = str(uuid4())
    results = []

    def request(mode, reason=""):
        endpoint.mode = mode
        endpoint.reason = reason
        pickup = snap.start(
            conversation_id, ["message"], time.time_ns(), results.append
        )
        assert pickup is not None
        return pickup

    request("error")
    _wait_until(lambda: len(results) == 1 and not snap._endpoint.active)
    request("skipped", "busy")
    _wait_until(lambda: len(results) == 2 and not snap._endpoint.active)
    assert results[1]["receipt"]["detail"] == "busy"

    endpoint.release.clear()
    request("acknowledged")
    endpoint.release.set()
    _wait_until(lambda: len(results) == 3 and not snap._endpoint.active)
    assert results[2]["status"] == "acknowledged"


def test_healthy_busy_reply_does_not_open_cooldown(endpoint):
    endpoint.mode = "skipped"
    endpoint.reason = "busy"
    snap = TurnPickupHook(endpoint.path)
    conversation_id = str(uuid4())
    results = []
    assert (
        snap.start(conversation_id, ["message"], time.time_ns(), results.append)
        is not None
    )
    _wait_until(lambda: bool(results) and not snap._endpoint.active)
    assert results[0]["receipt"]["detail"] == "busy"
    endpoint.release.clear()
    next_pickup = snap.start(
        conversation_id, ["message"], time.time_ns(), results.append
    )
    assert next_pickup is not None


def test_timely_reply_survives_slow_settlement(endpoint, monkeypatch):
    cls = turn_pickup_module.TurnPickup
    exchange = cls._exchange

    def exchange_then_expire(pickup, socket_path, request):
        result = exchange(pickup, socket_path, request)
        pickup.deadline = 0
        return result

    monkeypatch.setattr(cls, "_exchange", exchange_then_expire)
    results = []
    hook = TurnPickupHook(endpoint.path)
    hook.start(str(uuid4()), ["message"], time.time_ns(), results.append)
    _wait_until(lambda: bool(results))
    assert results[0]["status"] == "acknowledged"
    assert hook._endpoint.retry_at == 0


def test_nested_conversation_does_not_notify_pickup_hook(tmp_path, endpoint):
    conversation = _conversation(tmp_path, _reply("done"), _enable_turn_pickup=False)
    try:
        conversation.send_message("delegated instruction")
        conversation.run()
        assert conversation._turn_pickup_hook is None
        assert not endpoint.requests and not _pickups(conversation)
        assert not endpoint.finished
    finally:
        conversation.close()


@pytest.mark.parametrize("mode", ["sync", "async"])
def test_each_run_reports_turn_finished(tmp_path, endpoint, mode):
    conversation = _conversation(tmp_path, _reply("first"), _reply("second"))
    try:
        expected = {"op": "turn_finished", "conversation_id": str(conversation.id)}
        for count in (1, 2):
            conversation.send_message(f"turn {count}")
            _run(conversation, mode)
            _wait_until(lambda: len(endpoint.finished) == count)
        assert endpoint.finished == [expected, expected]
    finally:
        conversation.close()


def test_unreachable_provider_does_not_delay_finished_run(tmp_path, monkeypatch):
    monkeypatch.setenv(SOCKET_ENV, str(tmp_path / "missing.sock"))
    conversation = _conversation(tmp_path, _reply("done"))
    try:
        conversation.send_message("go")
        started = time.monotonic()
        conversation.run()
        assert time.monotonic() - started < MAX_HOOK_SECONDS
    finally:
        conversation.close()


def test_deadline_is_absolute_and_late_reply_is_ignored(endpoint):
    endpoint.release.clear()
    results = []
    snap = TurnPickupHook(endpoint.path, timeout=0.07)
    pickup = snap.start(str(uuid4()), ["message"], time.time_ns(), results.append)
    assert pickup is not None
    _wait_until(lambda: bool(endpoint.requests))
    _wait_until(lambda: not snap._endpoint.active)
    endpoint.release.set()
    _wait_until(lambda: "ack" in TIMELINE)
    _wait_until(lambda: bool(results))
    assert [r["status"] for r in results] == ["error"]


def _hold_pickup_after_recording_action(tmp_path, endpoint):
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
    endpoint.release.clear()
    conversation.send_message("pickup another pickup")
    conversation.run()
    _wait_until(lambda: bool(endpoint.requests))
    return conversation


def test_concurrent_requests_have_bounded_admission_and_skipped_receipts(endpoint):
    endpoint.release.clear()
    hook = TurnPickupHook(endpoint.path)
    results = []
    pickup = hook.start(str(uuid4()), ["message"], time.time_ns(), results.append)
    assert pickup is not None
    _wait_until(lambda: bool(endpoint.requests))
    threads = [
        threading.Thread(
            target=hook.start,
            args=(str(uuid4()), ["message"], time.time_ns(), results.append),
        )
        for _ in range(10)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=1)
    _wait_until(lambda: len(results) == len(threads))
    assert {r["reason"] for r in results} == {"hook already in flight"}
    assert len(endpoint.requests) == 1
    pickup.abandon("test complete")


@pytest.mark.parametrize("invalid", ["bogus", "inf", "nan", "0", "-1"])
def test_bad_timeout_disables_pickup_opt_in(endpoint, monkeypatch, invalid):
    monkeypatch.setenv(TIMEOUT_ENV, invalid)
    assert TurnPickupHook.from_env() is None


def test_close_cancels_pending_background_pickup(tmp_path, endpoint):
    endpoint.release.clear()
    conversation = _conversation(
        tmp_path, _tool_call(), _reply("done"), delete_on_close=False
    )
    try:
        conversation.send_message("first")
        conversation.run()
        _wait_until(lambda: bool(endpoint.requests))
        assert "tool" in TIMELINE
        assert not _pickups(conversation)
        conversation.close()
        _wait_until(lambda: bool(_pickups(conversation)))
        assert _pickups(conversation)[0].reason == "conversation closed"
        hook = TurnPickupHook(endpoint.path)
        _wait_until(lambda: not hook._endpoint.active)
        assert (
            hook.start(str(uuid4()), ["message"], time.time_ns(), lambda _: None)
            is not None
        )
    finally:
        conversation.close()


def test_pickup_requires_socket(monkeypatch):
    monkeypatch.delenv(SOCKET_ENV, raising=False)
    assert TurnPickupHook.from_env() is None


@pytest.mark.parametrize("archive", ["current", "legacy-sidecar", "legacy-numbered"])
def test_resume_only_notifies_unrecorded_queued_pickups(tmp_path, endpoint, archive):
    conversation_id = uuid4()
    conversation = _conversation(
        tmp_path, conversation_id=conversation_id, delete_on_close=False
    )
    conversation.send_message("already picked up")
    consumed = _user_events(conversation.state.events)[0]
    prior = TurnPickupEvent(
        parent_id=consumed.id,
        pickup_id=uuid4().hex,
        message_ids=[consumed.id],
        pickup_realtime_ns=1,
        wait_ms=50,
        status="acknowledged",
    )
    events = conversation.state.events
    if archive == "current":
        events.record_turn_pickup(events.get_seq(-1), prior)
    else:
        legacy = json.dumps(
            {
                "id": prior.id,
                "timestamp": prior.timestamp,
                "kind": "TurnSnapshotEvent",
                "source": "environment",
                "parent_id": consumed.id,
                "message_ids": [consumed.id],
                "capture": {"capture_id": prior.pickup_id, "status": "ready"},
            }
        )
        if archive == "legacy-numbered":
            with conversation.state:
                conversation._on_event(prior)
            path = events._path(len(events) - 1)
        else:
            path = f"events/turn-snapshots/{events.get_seq(-1):05d}-{prior.id}.json"
        events._fs.write(path, legacy)
    conversation.send_message("queued before resume")
    queued = _user_events(events)[1]
    conversation.close()

    reopened = _conversation(
        tmp_path, _reply("done"), conversation_id=conversation_id, delete_on_close=False
    )
    try:
        reopened.run()
        _wait_until(lambda: len(_pickups(reopened)) == 2)
        first, second = _pickups(reopened)
        assert first.id == prior.id and first.pickup_id == prior.pickup_id
        assert first.message_ids == [consumed.id]
        if archive == "current":
            assert first.wait_ms == 50
        else:
            assert first.wait_ms is None and first.pickup_realtime_ns is None
            assert first.receipt == {"capture_id": prior.pickup_id, "status": "ready"}
        assert second.message_ids == [queued.id]
        assert [request["message_ids"] for request in endpoint.requests] == [
            [queued.id]
        ]
    finally:
        reopened.close()


@pytest.mark.parametrize("invalid", [True, False, -1, 2, 0.0, "1"])
def test_pickup_receipt_rejects_non_binary_ordering(invalid):
    with pytest.raises(ValidationError, match="ack_before_release"):
        TurnPickupEvent.model_validate(
            {
                "pickup_id": "pickup",
                "message_ids": ["message"],
                "status": "acknowledged",
                "ack_before_release": invalid,
            }
        )
