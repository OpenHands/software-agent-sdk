import json
from collections.abc import Sequence
from contextlib import closing
from pathlib import Path
from threading import Barrier
from typing import Any, Literal, Self
from uuid import UUID, uuid4

import pytest
from pydantic import PrivateAttr, TypeAdapter

from openhands.sdk import Action, Agent, LocalConversation, Observation, Tool
from openhands.sdk.context.view import View
from openhands.sdk.event import ActionEvent, AgentErrorEvent, Event, ObservationEvent
from openhands.sdk.llm import (
    LLMCallContext,
    LLMResponse,
    Message,
    MessageToolCall,
    TextContent,
)
from openhands.sdk.llm.streaming import TokenCallbackType
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import ToolDefinition, ToolExecutor, register_tool
from openhands.sdk.tool.tool import DeclaredResources


class OwnershipAction(Action):
    outcome: Literal["success", "error"]


class OwnershipObservation(Observation):
    pass


class OwnershipExecutor(ToolExecutor[OwnershipAction, OwnershipObservation]):
    def __init__(self, barrier: Barrier | None) -> None:
        self.barrier = barrier

    def __call__(
        self, action: OwnershipAction, conversation=None
    ) -> OwnershipObservation:
        if self.barrier is not None:
            self.barrier.wait(timeout=5)
        if action.outcome == "error":
            raise ValueError("fixture worker error")
        return OwnershipObservation.from_text("fixture worker success")


class OwnershipTool(ToolDefinition[OwnershipAction, OwnershipObservation]):
    @classmethod
    def create(cls, conv_state, parallel: bool = False, **params) -> Sequence[Self]:
        return [
            cls(
                description="Return the requested fixture outcome.",
                action_type=OwnershipAction,
                observation_type=OwnershipObservation,
                executor=OwnershipExecutor(Barrier(2) if parallel else None),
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
    def tool_messages(self) -> list[Message]:
        return [message for message in self._inputs[-1] if message.role == "tool"]


def _open_conversation(
    workspace: Path,
    llm: RecordingLLM,
    conversation_id: UUID | None = None,
    *,
    parallel: bool = False,
) -> LocalConversation:
    register_tool(OwnershipTool.name, OwnershipTool)
    return LocalConversation(
        Agent(
            llm=llm,
            tools=[Tool(name=OwnershipTool.name, params={"parallel": parallel})],
            tool_concurrency_limit=2,
        ),
        workspace=workspace,
        persistence_dir=workspace / "state",
        conversation_id=conversation_id,
        visualizer=None,
        delete_on_close=False,
        max_iteration_per_run=2,
    )


def _call_tools(*outcomes: str) -> Message:
    return Message(
        role="assistant",
        content=[],
        tool_calls=[
            MessageToolCall(
                id="shared-provider-id",
                name=OwnershipTool.name,
                arguments=json.dumps({"outcome": outcome}),
                origin="completion",
            )
            for outcome in outcomes
        ],
    )


def _recording_llm(*messages: Message) -> RecordingLLM:
    llm = RecordingLLM.from_messages(
        [*messages, Message(role="assistant", content=[TextContent(text="Done.")])]
    )
    assert isinstance(llm, RecordingLLM)
    return llm


@pytest.mark.parametrize("outcomes", [("error", "success"), ("success", "error")])
@pytest.mark.parametrize("emit_fields", [False, True])
async def test_parallel_reused_provider_id_survives_reload(
    tmp_path, monkeypatch, outcomes, emit_fields
):
    conversation_id = uuid4()
    compatible_ids = str(uuid4())
    if emit_fields:
        compatible_ids += f", {conversation_id}"
    monkeypatch.setenv("OPENHANDS_NATIVE_TOOL_OUTCOME_COMPATIBLE_IDS", compatible_ids)
    llm = _recording_llm(_call_tools(*outcomes))
    with closing(
        _open_conversation(tmp_path, llm, conversation_id, parallel=True)
    ) as original:
        original.send_message("Run both fixture outcomes.")
        await original.arun()
        replies = llm.tool_messages
        assert [reply.tool_call_id for reply in replies] == ["shared-provider-id"] * 2
        for outcome, reply in zip(outcomes, replies, strict=True):
            assert f"fixture worker {outcome}" in reply.model_dump_json()
        (error,) = [
            event
            for event in original.state.events
            if isinstance(event, AgentErrorEvent)
        ]
        assert error.action_id is not None
        assert ("action_id" in error.model_dump(mode="json")) is emit_fields
        (wire_error,) = TypeAdapter(list[Event]).dump_python([error], mode="json")
        assert ("action_id" in wire_error) is emit_fields
        recorder_error = error.model_dump(
            mode="json", context={"include_native_tool_outcome_fields": True}
        )
        assert recorder_error["action_id"] == error.action_id

    event_dir = tmp_path / "state" / conversation_id.hex / "events"
    events_before_resume = {
        path: path.read_bytes() for path in event_dir.glob("event-*.json")
    }
    (raw_error,) = [
        event
        for raw in events_before_resume.values()
        if (event := json.loads(raw))["kind"] == "AgentErrorEvent"
    ]
    assert ("action_id" in raw_error) is emit_fields

    resumed_llm = _recording_llm()
    monkeypatch.delenv("OPENHANDS_NATIVE_TOOL_OUTCOME_COMPATIBLE_IDS")
    with closing(_open_conversation(tmp_path, resumed_llm, conversation_id)) as resumed:
        resumed.send_message("Describe both outcomes.")
        await resumed.arun()
        events = resumed.state.active_branch()
        assert resumed.state.get_unmatched_actions(events) == []
        (error,) = [event for event in events if isinstance(event, AgentErrorEvent)]
        assert ("action_id" in error.model_dump(mode="json")) is emit_fields
        assert all(
            path.read_bytes() == raw for path, raw in events_before_resume.items()
        )
        if not emit_fields:
            assert error.action_id is None
            assert resumed_llm.tool_messages == []
            return

        assert resumed_llm.tool_messages == replies
        view = View.from_events(events)
        actions = {
            event.id: event for event in view.events if isinstance(event, ActionEvent)
        }
        (result,) = [
            event for event in view.events if isinstance(event, ObservationEvent)
        ]
        assert error.action_id is not None
        assert {error.action_id, result.action_id} == actions.keys()
        failed_action = actions[error.action_id].action
        assert isinstance(failed_action, OwnershipAction)
        assert failed_action.outcome == "error"


def test_legacy_validation_error_and_reused_id_survive_reload(tmp_path):
    llm = _recording_llm(
        _call_tools("invalid"),
        Message(role="assistant", content=[TextContent(text="Try again.")]),
        _call_tools("success"),
    )
    with closing(_open_conversation(tmp_path, llm)) as original:
        conversation_id = original.state.id
        original.send_message("Run with invalid arguments.")
        original.run()
        original.send_message("Retry with valid arguments.")
        original.run()

    event_dir = tmp_path / "state" / conversation_id.hex / "events"
    (payload,) = [
        payload
        for path in event_dir.glob("event-*.json")
        if (payload := json.loads(path.read_text()))["kind"] == "AgentErrorEvent"
    ]
    assert "action_id" not in payload

    resumed_llm = _recording_llm()
    with closing(_open_conversation(tmp_path, resumed_llm, conversation_id)) as resumed:
        resumed.send_message("Describe both outcomes.")
        resumed.run()
        first, second = resumed_llm.tool_messages
        assert first.tool_call_id == second.tool_call_id == "shared-provider-id"
        assert "Error validating tool" in first.model_dump_json()
        assert second.content == [TextContent(text="fixture worker success")]
