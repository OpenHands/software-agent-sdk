import asyncio
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from typing import ClassVar, Self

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
async def test_interrupt_keeps_policy_adjusted_results(
    tmp_path, monkeypatch, workers, order
):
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

    with closing(open_conversation(llm)) as conversation:
        conversation_id = conversation.state.id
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
        finally:
            executor.release.set()
            await run
        await asyncio.wait_for(asyncio.wrap_future(futures[order.index("wait")]), 5)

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
        assert isinstance(wait, AgentErrorEvent) and wait.cancelled is True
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
    uncancelled = AgentErrorEvent.model_validate({**legacy, "cancelled": False})
    assert uncancelled.model_dump(mode="json") == legacy
    cancelled = AgentErrorEvent.model_validate({**legacy, "cancelled": True})
    assert cancelled.model_dump(mode="json")["cancelled"] is True
    assert cancelled.to_llm_message() == error.to_llm_message()
    with pytest.raises(ValidationError, match="valid boolean"):
        AgentErrorEvent.model_validate({**legacy, "cancelled": 1})
