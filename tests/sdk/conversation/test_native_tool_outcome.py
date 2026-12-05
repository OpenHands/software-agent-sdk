import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from typing import ClassVar, Self
from uuid import uuid4

import pytest
from pydantic import ValidationError

from openhands.sdk import Action, Agent, Observation, Tool, ToolDefinition
from openhands.sdk.agent import parallel_executor
from openhands.sdk.conversation import LocalConversation
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import AgentErrorEvent, InterruptEvent, ObservationEvent
from openhands.sdk.llm import Message, MessageToolCall, TextContent
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import ToolExecutor, register_tool
from openhands.sdk.tool.tool import DeclaredResources


class OutcomeAction(Action):
    operation: str


class OutcomeObservation(Observation):
    pass


class OutcomeExecutor(ToolExecutor[OutcomeAction, OutcomeObservation]):
    def __init__(self) -> None:
        self.started_waiting = threading.Event()
        self.interrupted = threading.Event()
        self.release = threading.Event()

    def __call__(self, action: OutcomeAction, conversation=None) -> OutcomeObservation:
        if action.operation == "wait":
            self.started_waiting.set()
            if not self.release.wait(10):
                raise TimeoutError("test did not release tool worker")
        return OutcomeObservation.from_text(action.operation)

    def interrupt(self) -> None:
        self.interrupted.set()


class OutcomeTool(ToolDefinition[OutcomeAction, OutcomeObservation]):
    ends_turn: ClassVar[bool] = True

    @classmethod
    def create(cls, conv_state, **params) -> list[Self]:
        return [
            cls(
                description="Produce an outcome or wait for release.",
                action_type=OutcomeAction,
                observation_type=OutcomeObservation,
                executor=OutcomeExecutor(),
            )
        ]

    def declared_resources(self, action: Action) -> DeclaredResources:
        return DeclaredResources(keys=(), declared=True)


@pytest.mark.parametrize(
    "workers, order",
    [(1, ("first", "second", "wait")), (3, ("wait", "first", "second"))],
    ids=["serial", "parallel"],
)
@pytest.mark.parametrize("emit_fields", [False, True])
async def test_interrupt_keeps_policy_adjusted_results(
    tmp_path, monkeypatch, workers, order, emit_fields
):
    conversation_id = uuid4()
    if emit_fields:
        monkeypatch.setenv(
            "OPENHANDS_NATIVE_TOOL_OUTCOME_COMPATIBLE_IDS", str(conversation_id)
        )
    futures = []

    class ObservedPool(ThreadPoolExecutor):
        def submit(self, fn, /, *args, **kwargs):
            future = super().submit(fn, *args, **kwargs)
            futures.append(future)
            return future

    monkeypatch.setattr(parallel_executor, "ThreadPoolExecutor", ObservedPool)
    register_tool(OutcomeTool.name, OutcomeTool)
    llm = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[],
                tool_calls=[
                    MessageToolCall(
                        id=operation,
                        name=OutcomeTool.name,
                        arguments=json.dumps({"operation": operation}),
                        origin="completion",
                    )
                    for operation in order
                ],
            )
        ]
    )

    def open_conversation(llm, conversation_id=None):
        return LocalConversation(
            agent=Agent(
                llm=llm,
                tools=[Tool(name=OutcomeTool.name)],
                tool_concurrency_limit=workers,
            ),
            workspace=tmp_path,
            persistence_dir=tmp_path / "state",
            conversation_id=conversation_id,
            visualizer=None,
            delete_on_close=False,
        )

    with closing(open_conversation(llm, conversation_id)) as conversation:
        conversation.send_message("Run the tools.")
        executor = conversation.agent.tools_map[OutcomeTool.name].executor
        assert isinstance(executor, OutcomeExecutor)
        run = asyncio.create_task(conversation.arun())
        try:
            assert await asyncio.to_thread(executor.started_waiting.wait, 5)
            await asyncio.wait_for(
                asyncio.wrap_future(futures[order.index("first")]), 5
            )
            second = await asyncio.wait_for(
                asyncio.wrap_future(futures[order.index("second")]), 5
            )
            assert len(second) == 1
            assert isinstance(second[0], ObservationEvent)
            assert not second[0].observation.is_error

            conversation.interrupt()
            await asyncio.wait_for(run, 5)
            assert (
                conversation.state.execution_status
                == ConversationExecutionStatus.PAUSED
            )
            assert executor.interrupted.is_set()
            assert not futures[order.index("wait")].done()
            assert isinstance(list(conversation.state.events)[-1], InterruptEvent)
            (cancelled,) = [
                event
                for event in conversation.state.events
                if isinstance(event, AgentErrorEvent)
            ]
            assert cancelled.cancelled is True
            assert ("cancelled" in cancelled.model_dump(mode="json")) is emit_fields
        finally:
            executor.release.set()
            await run
        await asyncio.wait_for(asyncio.wrap_future(futures[order.index("wait")]), 5)

    event_dir = tmp_path / "state" / conversation_id.hex / "events"
    (raw_error,) = [
        raw
        for path in event_dir.glob("event-*.json")
        if (raw := json.loads(path.read_text()))["kind"] == "AgentErrorEvent"
    ]
    assert ("cancelled" in raw_error) is emit_fields
    monkeypatch.delenv("OPENHANDS_NATIVE_TOOL_OUTCOME_COMPATIBLE_IDS", raising=False)
    resumed_llm = TestLLM.from_messages(
        [Message(role="assistant", content=[TextContent(text="Done.")])]
    )
    with closing(open_conversation(resumed_llm, conversation_id)) as resumed:
        events = resumed.state.active_branch()
        assert not resumed.state.get_unmatched_actions(events)
        outcomes = [
            event
            for event in events
            if isinstance(event, (ObservationEvent, AgentErrorEvent))
        ]
        assert len(outcomes) == 3
        by_id = {event.tool_call_id: event for event in outcomes}
        first, second, wait = (by_id[name] for name in ("first", "second", "wait"))
        assert isinstance(first, ObservationEvent) and not first.observation.is_error
        assert isinstance(second, ObservationEvent) and second.observation.is_error
        assert isinstance(wait, AgentErrorEvent) and wait.cancelled is emit_fields
        resumed.send_message("Continue after the interruption.")
        await resumed.arun()
        assert resumed.state.execution_status == ConversationExecutionStatus.FINISHED


def test_cancellation_depends_on_event_field():
    error = AgentErrorEvent(
        error="Tool call cancelled by interrupt.",
        tool_name="example",
        tool_call_id="call-1",
    )
    legacy = error.model_dump(mode="json")
    assert "cancelled" not in legacy
    assert AgentErrorEvent.model_validate(legacy).cancelled is False
    assert error._with_legacy_tool_outcome_shape() is error
    uncancelled = AgentErrorEvent.model_validate({**legacy, "cancelled": False})
    assert uncancelled.model_dump(mode="json") == legacy
    assert uncancelled._with_legacy_tool_outcome_shape() is uncancelled
    cancelled = AgentErrorEvent.model_validate({**legacy, "cancelled": True})
    assert cancelled.model_dump(mode="json")["cancelled"] is True
    assert cancelled.to_llm_message() == error.to_llm_message()
    projected = cancelled._with_legacy_tool_outcome_shape()
    assert projected.cancelled is True
    assert projected.model_dump(mode="json") == legacy
    with pytest.raises(ValidationError, match="valid boolean"):
        AgentErrorEvent.model_validate({**legacy, "cancelled": 1})
