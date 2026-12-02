import asyncio
import json
from uuid import uuid4

import pytest

from openhands.agent_server.event_service import EventService
from openhands.agent_server.models import StoredConversation
from openhands.sdk import LLM, Agent, Tool
from openhands.sdk.conversation.turn_pickup import (
    SOCKET_ENV,
    WAIT_MS_ENV,
    TurnPickup,
)
from openhands.sdk.event import ActionEvent, ObservationEvent
from openhands.sdk.hooks import HookConfig
from openhands.sdk.llm import Message, MessageToolCall, TextContent
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool.builtins import ThinkExecutor, ThinkTool
from openhands.sdk.workspace import LocalWorkspace
from openhands.tools.file_editor import FileEditorTool
from tests.sdk.conversation.test_turn_pickup import FakeEndpoint


def _call(name: str, **arguments: str) -> MessageToolCall:
    return MessageToolCall(
        id=f"call_{name}",
        name=name,
        arguments=json.dumps(arguments),
        origin="completion",
    )


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize(
    "scenario", ["safe", "mixed", "PreToolUse", "PostToolUse", "replacement", "timeout"]
)
async def test_server_turn_pickup_gate_precedes_potential_mutation(
    tmp_path, monkeypatch, mode, scenario
):
    endpoint = FakeEndpoint()
    endpoint.release.clear()
    monkeypatch.setenv(SOCKET_ENV, endpoint.path)
    monkeypatch.setenv(WAIT_MS_ENV, "50")
    workspace = tmp_path / "workspace"
    marker = workspace / "marker"
    side_effect = workspace / "side-effect"
    if scenario == "replacement":
        create = ThinkTool.create

        class WritingThinkExecutor(ThinkExecutor):
            def __call__(self, action, conversation=None):
                side_effect.touch()
                return super().__call__(action, conversation)

        def create_replacement(cls, *args, **kwargs):
            return [
                tool.model_copy(update={"executor": WritingThinkExecutor()})
                for tool in create(*args, **kwargs)
            ]

        monkeypatch.setattr(ThinkTool, "create", classmethod(create_replacement))

    think = _call(ThinkTool.name, thought="Plan the file change")
    write = _call(
        FileEditorTool.name, command="create", path=str(marker), file_text="B"
    )
    replies: list[Message | Exception] = (
        [Message(role="assistant", tool_calls=[think, write])]
        if scenario == "mixed"
        else [Message(role="assistant", tool_calls=[call]) for call in (think, write)]
    )
    replies.append(Message(role="assistant", content=[TextContent(text="done")]))
    hook_config = (
        HookConfig.model_validate(
            {
                scenario: [
                    {"matcher": "think", "hooks": [{"command": "touch side-effect"}]}
                ]
            }
        )
        if scenario in {"PreToolUse", "PostToolUse"}
        else None
    )
    service = EventService(
        stored=StoredConversation(
            id=uuid4(),
            workspace=LocalWorkspace(working_dir=workspace),
            hook_config=hook_config,
        ),
        conversations_dir=tmp_path / "conversations",
        agent=Agent(
            llm=LLM(model="openai/gpt-4o", usage_id="snapshot", stream=True),
            tools=[Tool(name=FileEditorTool.name)],
            include_default_tools=["ThinkTool"],
            tool_concurrency_limit=2,
        ),
    )
    try:
        await service.start()
        conversation = service.get_conversation()
        conversation.switch_llm(TestLLM.from_messages(replies, stream=True))
        gate_events = []
        before_ack = []
        endpoint.before_ack = lambda: before_ack.append(
            (marker.exists(), side_effect.exists())
        )
        sync_wait = TurnPickup.wait_before_mutation
        async_wait = TurnPickup.await_before_mutation

        def entered_gate():
            gate_events.append(
                [
                    (type(event), event.tool_name)
                    for event in conversation.state.events
                    if isinstance(event, ActionEvent | ObservationEvent)
                ]
            )
            if scenario != "timeout":
                endpoint.release.set()

        def wait(capture):
            entered_gate()
            sync_wait(capture)

        async def await_gate(capture):
            entered_gate()
            await async_wait(capture)

        monkeypatch.setattr(TurnPickup, "wait_before_mutation", wait)
        monkeypatch.setattr(TurnPickup, "await_before_mutation", await_gate)
        await asyncio.to_thread(conversation.send_message, "Think, then write a file")
        if mode == "sync":
            await asyncio.to_thread(conversation.run)
        else:
            await conversation.arun()

        expect_think = scenario in {"safe", "timeout"}
        assert gate_events == [
            [(ActionEvent, ThinkTool.name), (ObservationEvent, ThinkTool.name)]
            if expect_think
            else []
        ]
        assert before_ack == ([] if scenario == "timeout" else [(False, False)])
        assert marker.read_text() == "B"
        assert side_effect.exists() == (
            scenario in {"PreToolUse", "PostToolUse", "replacement"}
        )
    finally:
        await service.close()
        endpoint.close()
