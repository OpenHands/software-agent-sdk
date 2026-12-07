"""Completed tool results survive cancellation, persistence and resume."""

import asyncio
import json
import threading
from collections.abc import Sequence
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from typing import Any, ClassVar, Literal, Self
from uuid import UUID, uuid4

import pytest
from pydantic import PrivateAttr

from openhands.sdk import Action, Agent, Observation, Tool, ToolDefinition
from openhands.sdk.agent import parallel_executor
from openhands.sdk.context.view import View
from openhands.sdk.conversation import LocalConversation
from openhands.sdk.event import ActionEvent, AgentErrorEvent, ObservationEvent
from openhands.sdk.llm import (
    LLM,
    LLMCallContext,
    LLMResponse,
    Message,
    MessageToolCall,
    TextContent,
)
from openhands.sdk.llm.streaming import TokenCallbackType
from openhands.sdk.observability.trajectory_capture import ShadowCapture
from openhands.sdk.observability.trajectory_journal import Journal, digest, encode
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import ToolExecutor, register_tool
from openhands.sdk.tool.tool import DeclaredResources


class ReceiptAction(Action):
    operation: Literal["write", "wait"]
    path: str


class ReceiptObservation(Observation):
    pass


class ReceiptExecutor(ToolExecutor[ReceiptAction, ReceiptObservation]):
    def __init__(self) -> None:
        self.cooperative = True
        self.wait_started = threading.Event()
        self.release = threading.Event()
        self.wait_finished = threading.Event()

    def __call__(self, action: ReceiptAction, conversation=None) -> ReceiptObservation:
        if action.operation == "write":
            Path(action.path).write_text("receipt committed")
            return ReceiptObservation.from_text("Receipt committed successfully")
        self.wait_started.set()
        if not self.release.wait(5):
            raise TimeoutError("test did not release the waiting tool")
        self.wait_finished.set()
        return ReceiptObservation.from_text("Check completed")

    def interrupt(self) -> None:
        if self.cooperative:
            self.release.set()


class ReceiptTool(ToolDefinition[ReceiptAction, ReceiptObservation]):
    executors: ClassVar[dict[str, ReceiptExecutor]] = {}

    @classmethod
    def create(cls, conv_state, **params) -> Sequence[Self]:
        executor = ReceiptExecutor()
        cls.executors[str(conv_state.id)] = executor
        return [
            cls(
                description="Write a receipt or wait for a check.",
                action_type=ReceiptAction,
                observation_type=ReceiptObservation,
                executor=executor,
            )
        ]

    def declared_resources(self, action: Action) -> DeclaredResources:
        return DeclaredResources(keys=(), declared=True)


class RecordingLLM(TestLLM):
    _inputs: list[list[Message]] = PrivateAttr(default_factory=list)

    def completion(
        self,
        messages: list[Message],
        tools: Sequence[ToolDefinition] | None = None,
        add_security_risk_prediction: bool = False,
        on_token: TokenCallbackType | None = None,
        call_context: LLMCallContext | None = None,
        **kwargs: Any,
    ) -> LLMResponse:
        self._inputs.append(messages)
        return super().completion(
            messages,
            tools,
            add_security_risk_prediction,
            on_token,
            call_context,
            **kwargs,
        )

    @property
    def inputs(self) -> list[list[Message]]:
        return self._inputs


@pytest.fixture
def completed_pool_calls(monkeypatch):
    """Observe actual worker completion without timing guesses or fake events."""
    calls: list[Future] = []

    class RecordingPool(ThreadPoolExecutor):
        def submit(self, fn, /, *args, **kwargs):
            future = super().submit(fn, *args, **kwargs)
            calls.append(future)
            return future

    monkeypatch.setattr(parallel_executor, "ThreadPoolExecutor", RecordingPool)
    return calls


@pytest.mark.parametrize(
    "workers, order, interrupt, cooperative, block_capture",
    [
        (1, ("write", "wait"), False, True, False),
        (1, ("write", "wait"), True, True, False),
        (2, ("wait", "write"), False, True, False),
        (2, ("wait", "write"), True, True, False),
        (1, ("wait", "write"), True, True, False),
        (2, ("wait", "write"), True, False, False),
        (2, ("wait", "write"), True, False, True),
    ],
    ids=[
        "serial-control",
        "serial-interrupt",
        "parallel-control",
        "parallel-interrupt-out-of-order",
        "interrupt-before-write",
        "parallel-late-result",
        "parallel-completed-before-shadow-write",
    ],
)
async def test_completed_results_survive_interrupt_and_resume(
    tmp_path,
    completed_pool_calls,
    monkeypatch,
    workers,
    order,
    interrupt,
    cooperative,
    block_capture,
):
    register_tool(ReceiptTool.name, ReceiptTool)
    conversation_id = uuid4()
    monkeypatch.setenv(
        "OPENHANDS_NATIVE_TOOL_OUTCOME_COMPATIBLE_IDS", str(conversation_id)
    )
    capture_write_entered = threading.Event()
    release_capture = threading.Event()
    if not cooperative:
        monkeypatch.setenv(
            "OPENHANDS_TRAJECTORY_SHADOW_SPOOL", str(tmp_path / "shadow")
        )
        monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_IDS", str(conversation_id))
    if block_capture:
        append = ShadowCapture.append
        append_result = ShadowCapture.append_tool_result

        def block_write_result(capture, action_id, status, result, **kwargs):
            if result.tool_call_id == "write" and status == "success":
                capture_write_entered.set()
                assert release_capture.wait(5)
            append_result(capture, action_id, status, result, **kwargs)

        def release_after_snapshot(capture, kind, data, **kwargs):
            if kind == "tool_batch_interrupted":
                release_capture.set()
            append(capture, kind, data, **kwargs)

        monkeypatch.setattr(ShadowCapture, "append_tool_result", block_write_result)
        monkeypatch.setattr(ShadowCapture, "append", release_after_snapshot)
    receipt = tmp_path / "receipt.txt"
    llm = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[TextContent(text="Run both tools.")],
                tool_calls=[
                    MessageToolCall(
                        id=op,
                        name=ReceiptTool.name,
                        arguments=json.dumps({"operation": op, "path": str(receipt)}),
                        origin="completion",
                    )
                    for op in order
                ],
            ),
            Message(role="assistant", content=[TextContent(text="Done.")]),
        ]
    )
    conversation = LocalConversation(
        agent=Agent(
            llm=llm, tools=[Tool(name=ReceiptTool.name)], tool_concurrency_limit=workers
        ),
        workspace=str(tmp_path),
        persistence_dir=str(tmp_path / "state"),
        conversation_id=conversation_id,
        visualizer=None,
        delete_on_close=False,
    )
    resumed = None
    run = None
    conversation.send_message("Write a receipt and check it.")
    executor = ReceiptTool.executors[str(conversation.state.id)]
    executor.cooperative = cooperative
    try:
        run = asyncio.create_task(conversation.arun())
        assert await asyncio.to_thread(executor.wait_started.wait, 5)
        write_completed = workers > 1 or order[0] == "write"
        if block_capture:
            assert await asyncio.to_thread(capture_write_entered.wait, 5)
        elif workers > 1:
            # The second submitted call is the write. Await its real thread
            # future, not a flag set inside the tool before it returns.
            await asyncio.wait_for(asyncio.wrap_future(completed_pool_calls[1]), 5)
        if write_completed:
            assert receipt.read_text() == "receipt committed"
        else:
            assert not receipt.exists()
        if interrupt:
            conversation.interrupt()
            conversation.interrupt()
        else:
            executor.release.set()
        await asyncio.wait_for(run, 1)
        if block_capture:
            await asyncio.wait_for(asyncio.wrap_future(completed_pool_calls[1]), 5)
        if not cooperative:
            assert not executor.wait_finished.is_set()
            executor.release.set()
        wait_results = await asyncio.wait_for(
            asyncio.wrap_future(completed_pool_calls[order.index("wait")]), 5
        )
        conversation_id = conversation.state.id
        conversation.close()
        resumed_llm = RecordingLLM.from_messages(
            [
                Message(role="assistant", content=[TextContent(text="Continue.")]),
            ]
        )
        assert isinstance(resumed_llm, RecordingLLM)
        resumed = LocalConversation(
            agent=Agent(
                llm=resumed_llm,
                tools=[Tool(name=ReceiptTool.name)],
                tool_concurrency_limit=workers,
            ),
            workspace=str(tmp_path),
            persistence_dir=str(tmp_path / "state"),
            conversation_id=conversation_id,
            visualizer=None,
            delete_on_close=False,
        )
        results = [
            e
            for e in resumed.state.events
            if isinstance(e, (ObservationEvent, AgentErrorEvent))
        ]
        assert sorted(e.tool_call_id for e in results) == ["wait", "write"]
        write_result = next(e for e in results if e.tool_call_id == "write")
        if write_completed:
            assert isinstance(write_result, ObservationEvent)
            assert list(write_result.observation.to_llm_content) == [
                TextContent(text="Receipt committed successfully")
            ]
        else:
            assert isinstance(write_result, AgentErrorEvent)
            assert write_result.cancelled
            assert not receipt.exists()
        wait_result = next(e for e in results if e.tool_call_id == "wait")
        if isinstance(wait_result, AgentErrorEvent):
            assert wait_result.cancelled
        if not cooperative:
            assert isinstance(wait_result, AgentErrorEvent)
            wait_action = next(
                e
                for e in resumed.state.events
                if isinstance(e, ActionEvent) and e.tool_call_id == "wait"
            )
            with Journal(tmp_path / "shadow", str(conversation_id)).read() as (
                _,
                records,
            ):
                journal = list(records)
            worker_results = {
                row.data["event_id"]: row.data
                for row, _ in journal
                if row.kind == "tool_result"
            }
            assert set(worker_results) == {write_result.id, wait_result.id}
            execution_id = worker_results[write_result.id]["execution_id"]
            assert execution_id is not None
            assert not any(row.kind == "tool_outcome" for row, _ in journal)
            assert {
                row.data["event_id"]: row.data["tool_outcome"]
                for row, _ in journal
                if row.kind == "event" and "tool_outcome" in row.data
            } == {
                write_result.id: {"status": "success", "execution_id": execution_id},
                wait_result.id: {"status": "cancelled", "execution_id": None},
            }
            assert {
                row.data["event_id"]: payloads[row.data["payload_refs"][0]]
                for row, payloads in journal
                if row.kind == "event"
                and row.data["event_id"] in {write_result.id, wait_result.id}
            } == {
                event.id: event.model_dump(mode="json")
                for event in (write_result, wait_result)
            }
            ((late_row, late_payloads),) = [
                (row, payloads)
                for row, payloads in journal
                if row.kind == "tool_late_result"
            ]
            (late_result,) = wait_results
            assert late_row.data["event_id"] == late_result.id
            assert late_row.data["action_id"] == wait_action.id
            assert late_row.data["status"] == "success"
            assert late_payloads[
                late_row.data["payload_refs"][0]
            ] == late_result.model_dump(mode="json")
            (start,) = [
                row
                for row, _ in journal
                if row.kind == "tool_start" and row.data["action_id"] == wait_action.id
            ]
            (interrupt_row,) = [
                row for row, _ in journal if row.kind == "tool_batch_interrupted"
            ]
            (end,) = [row for row, _ in journal if row.kind == "run_end"]
            assert interrupt_row.data["uncertain_action_ids"] == [wait_action.id]
            assert late_row.data["execution_id"] == start.data["execution_id"]
            assert start.run_id == interrupt_row.run_id == end.run_id == late_row.run_id
            assert (
                start.sequence
                < interrupt_row.sequence
                < end.sequence
                < late_row.sequence
            )
        if not interrupt:
            assert [e.tool_call_id for e in results] == list(order)
            assert all(isinstance(e, ObservationEvent) for e in results)
        resumed.send_message("Continue using the previous tool outcomes.")
        await resumed.arun()
        tool_inputs = [m for m in resumed_llm.inputs[0] if m.role == "tool"]
        assert len(tool_inputs) == 2
        assert {m.tool_call_id for m in tool_inputs} == {"wait", "write"}
        if write_completed:
            actual = next(m for m in tool_inputs if m.tool_call_id == "write")
            assert actual.content == [
                TextContent(text="Receipt committed successfully")
            ]
    finally:
        release_capture.set()
        executor.release.set()
        if run is not None:
            await run
        if resumed is not None:
            resumed.close()
        conversation.close()
        ReceiptTool.executors.clear()


def test_reused_tool_id_keeps_both_results_after_cold_resume(tmp_path):
    register_tool(ReceiptTool.name, ReceiptTool)
    llm = TestLLM.from_messages(
        [
            message
            for operation in ("invalid", "write")
            for message in (
                Message(
                    role="assistant",
                    content=[],
                    tool_calls=[
                        MessageToolCall(
                            id="reused-id",
                            name=ReceiptTool.name,
                            arguments=json.dumps(
                                {
                                    "operation": operation,
                                    "path": str(tmp_path / "receipt"),
                                }
                            ),
                            origin="completion",
                        )
                    ],
                ),
                Message(role="assistant", content=[TextContent(text="Turn finished.")]),
            )
        ]
    )

    def conversation(llm: LLM, conversation_id: UUID | None = None):
        return LocalConversation(
            Agent(llm=llm, tools=[Tool(name=ReceiptTool.name)]),
            workspace=tmp_path,
            persistence_dir=tmp_path / "state",
            conversation_id=conversation_id,
            visualizer=None,
            delete_on_close=False,
        )

    with closing(conversation(llm)) as original:
        original.send_message("Run the first call.")
        original.run()
        original.send_message("Retry the call with valid arguments.")
        original.run()
        conversation_id = original.state.id

    resumed_llm = RecordingLLM.from_messages(
        [Message(role="assistant", content=[TextContent(text="Confirmed.")])]
    )
    assert isinstance(resumed_llm, RecordingLLM)
    with closing(conversation(resumed_llm, conversation_id)) as resumed:
        resumed.send_message("Describe both outcomes.")
        resumed.run()

    results = [message for message in resumed_llm.inputs[0] if message.role == "tool"]
    assert [message.tool_call_id for message in results] == ["reused-id", "reused-id"]
    assert "Error validating tool" in results[0].model_dump_json()
    assert results[1].content == [TextContent(text="Receipt committed successfully")]


@pytest.mark.parametrize("failed_operation", ["write", "wait"])
async def test_parallel_error_and_success_keep_their_native_actions(
    tmp_path, monkeypatch, failed_operation
):
    calls = []

    def fixture_outcome(self, action, conversation=None):
        calls.append(action.operation)
        if action.operation == failed_operation:
            raise ValueError("fixture error")
        return ReceiptObservation.from_text("fixture success")

    monkeypatch.setattr(ReceiptExecutor, "__call__", fixture_outcome)
    register_tool(ReceiptTool.name, ReceiptTool)
    batch = [
        MessageToolCall(
            id="shared",
            name=ReceiptTool.name,
            arguments=json.dumps({"operation": operation, "path": "unused"}),
            origin="completion",
        )
        for operation in ("write", "wait")
    ]
    llm = RecordingLLM.from_messages(
        [
            Message(role="assistant", content=[], tool_calls=batch),
            Message(role="assistant", content=[TextContent(text="Done.")]),
        ]
    )
    agent = Agent(
        llm=llm, tools=[Tool(name=ReceiptTool.name)], tool_concurrency_limit=2
    )
    conversation_id = uuid4()
    monkeypatch.setenv(
        "OPENHANDS_NATIVE_TOOL_OUTCOME_COMPATIBLE_IDS", str(conversation_id)
    )

    def open_conversation(conversation_id: UUID | None = None):
        return LocalConversation(
            agent,
            conversation_id=conversation_id,
            workspace=tmp_path,
            persistence_dir=tmp_path / "state",
            visualizer=None,
            delete_on_close=False,
            max_iteration_per_run=2,
        )

    with closing(open_conversation(conversation_id)) as conversation:
        conversation.send_message("Check both fixture outcomes.")
        await conversation.arun()
        assert sorted(calls) == ["wait", "write"]
        assert isinstance(llm, RecordingLLM)
        replies = [message for message in llm.inputs[-1] if message.role == "tool"]
        for operation, reply in zip(("write", "wait"), replies, strict=True):
            assert reply.tool_call_id == "shared"
            text = (
                "fixture error" if operation == failed_operation else "fixture success"
            )
            assert text in reply.model_dump_json()

    with closing(open_conversation(conversation_id)) as reopened:
        events = list(reopened.state.events)
        assert not reopened.state.get_unmatched_actions(events)
        view = View.from_events(events)
        actions = {
            event.id: event for event in events if isinstance(event, ActionEvent)
        }
        assert len(actions) == 2
        (error,) = [
            event for event in view.events if isinstance(event, AgentErrorEvent)
        ]
        (result,) = [
            event for event in view.events if isinstance(event, ObservationEvent)
        ]
        assert error.action_id is not None
        assert {error.action_id, result.action_id} == actions.keys()
        failed_action = actions[error.action_id].action
        assert isinstance(failed_action, ReceiptAction)
        assert failed_action.operation == failed_operation
        assert "fixture error" in error.error
        assert not error.cancelled
        assert isinstance(result.observation, ReceiptObservation)
        assert result.observation.to_llm_content[0] == TextContent(
            text="fixture success"
        )


@pytest.mark.parametrize(
    ("capture", "rollout", "compatible", "compatible_fork"),
    [
        (False, None, False, False),
        (True, "{fork_id}", False, True),
        (True, "{conversation_id}", True, False),
        (True, " * ", True, True),
        (False, "*,{fork_id}", False, True),
    ],
    ids=["ordinary", "shadow-only", "compatible", "all", "mixed-wildcard"],
)
async def test_native_tool_outcome_projection_from_live_interrupt(
    tmp_path, monkeypatch, capture, rollout, compatible, compatible_fork
):
    register_tool(ReceiptTool.name, ReceiptTool)
    conversation_id, fork_id = uuid4(), uuid4()
    fields = {"action_id", "cancelled"}
    gate = "OPENHANDS_NATIVE_TOOL_OUTCOME_COMPATIBLE_IDS"
    if rollout is None:
        monkeypatch.delenv(gate, raising=False)
    else:
        monkeypatch.setenv(
            gate, rollout.format(conversation_id=conversation_id, fork_id=fork_id)
        )
    shadow = tmp_path / "shadow"
    witness = tmp_path / "witness"
    if capture:
        monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_SPOOL", str(shadow))
        monkeypatch.setenv("OPENHANDS_TRAJECTORY_WITNESS_SPOOL", str(witness))
        monkeypatch.setenv(
            "OPENHANDS_TRAJECTORY_SHADOW_IDS", f"{conversation_id},{fork_id}"
        )

    persistence = tmp_path / "state"

    def saved_event(cid, event_id):
        (path,) = (persistence / cid.hex / "events").glob(f"event-*-{event_id}.json")
        return path.read_bytes()

    callbacks = []

    def on_event(event):
        if isinstance(event, AgentErrorEvent):
            callbacks.append(event.model_dump(mode="json", exclude_none=True))
            assert callbacks[-1] == json.loads(saved_event(conversation_id, event.id))

    llm = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[],
                tool_calls=[
                    MessageToolCall(
                        id="wait",
                        name=ReceiptTool.name,
                        arguments=json.dumps({"operation": "wait", "path": "unused"}),
                        origin="completion",
                    )
                ],
            )
        ]
    )
    with closing(
        LocalConversation(
            Agent(llm=llm, tools=[Tool(name=ReceiptTool.name)]),
            workspace=tmp_path,
            persistence_dir=persistence,
            conversation_id=conversation_id,
            callbacks=[on_event],
            visualizer=None,
            delete_on_close=False,
        )
    ) as conversation:
        conversation.send_message("Wait for the result.")
        executor = ReceiptTool.executors[str(conversation_id)]
        task = asyncio.create_task(conversation.arun())
        try:
            assert await asyncio.to_thread(executor.wait_started.wait, 5)
            conversation.interrupt()
            await asyncio.wait_for(task, 5)
        finally:
            executor.release.set()
        (error,) = [
            event
            for event in conversation.state.events
            if isinstance(event, AgentErrorEvent)
        ]
        assert error.action_id is not None and error.cancelled
        assert fields.intersection(callbacks[0]) == (fields if compatible else set())
        original = saved_event(conversation_id, error.id)
        with closing(conversation.fork(conversation_id=fork_id)) as fork:
            persisted_fork = json.loads(saved_event(fork_id, error.id))
            assert fields.intersection(persisted_fork) == (
                fields if compatible and compatible_fork else set()
            )
            assert not fork.state.get_unmatched_actions(fork.state.active_branch())
        assert saved_event(conversation_id, error.id) == original

    if capture:
        for cid in (conversation_id, fork_id):
            with Journal(shadow, str(cid)).read() as (_, records):
                rows = list(records)
            (payload,) = [
                payloads[record.data["payload_refs"][0]]
                for record, payloads in rows
                if record.kind == "event" and record.data["event_id"] == error.id
            ]
            if cid == conversation_id or compatible:
                assert payload["action_id"] == error.action_id and payload["cancelled"]
            else:
                assert fields.isdisjoint(payload)
            assert not any(record.kind == "capture_gap" for record, _ in rows)
            with Journal(witness, str(cid)).read() as (_, records):
                (observed,) = [
                    record.data["sha256"]
                    for record, _ in records
                    if record.kind == "native_event"
                    and record.data["event_id"] == error.id
                ]
            assert observed == digest(encode(payload))

    monkeypatch.delenv(gate, raising=False)
    with closing(
        LocalConversation(
            agent=None,
            workspace=tmp_path,
            persistence_dir=persistence,
            conversation_id=conversation_id,
            visualizer=None,
            delete_on_close=False,
        )
    ) as reopened:
        assert not reopened.state.get_unmatched_actions(reopened.state.active_branch())
        assert saved_event(conversation_id, error.id) == original
