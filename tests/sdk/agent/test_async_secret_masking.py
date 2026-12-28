import asyncio

import pytest

import openhands.sdk.conversation.secret_registry as secret_registry
from openhands.sdk import Agent, Conversation
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import (
    ActionEvent,
    AgentErrorEvent,
    MessageEvent,
    ObservationEvent,
    SecurityAnalysisEvent,
)
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.llm.message import MessageToolCall
from openhands.sdk.secret import LookupSecret
from openhands.sdk.security import ConfirmRisky, LLMSecurityAnalyzer
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import Action, Observation, Tool, ToolExecutor, register_tool
from openhands.sdk.tool.tool import ToolDefinition


@pytest.mark.asyncio
@pytest.mark.parametrize("tool_response", [False, True])
async def test_async_response_masks_loopback_lookup_secret_without_blocking(
    tmp_path, tool_response: bool
):
    requested = asyncio.Event()

    async def serve_secret(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        requested.set()
        await asyncio.to_thread(
            conversation.update_secrets, {"LATE_TOKEN": "late-secret-value"}
        )
        body = b"loopback-secret-value"
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Length: "
            + str(len(body)).encode()
            + b"\r\nConnection: close\r\n\r\n"
            + body
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(serve_secret, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    llm = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[]
                if tool_response
                else [TextContent(text="value loopback-secret-value")],
                tool_calls=[
                    MessageToolCall(
                        id=f"think-{i}",
                        origin="completion",
                        name="think",
                        arguments='{"thought":"test"}',
                    )
                    for i in range(2)
                ]
                if tool_response
                else None,
            )
        ]
    )
    conversation = Conversation(
        agent=Agent(
            llm=llm,
            tools=[],
            include_default_tools=["FinishTool", "ThinkTool"],
        ),
        workspace=str(tmp_path),
        visualizer=None,
        secrets={"TEST_TOKEN": LookupSecret(url=f"http://127.0.0.1:{port}/secret")},
    )
    conversation.set_security_analyzer(LLMSecurityAnalyzer())
    conversation.set_confirmation_policy(ConfirmRisky())
    try:
        conversation.send_message("hello")
        await asyncio.wait_for(conversation.arun(), timeout=5)
        assert requested.is_set()
        if tool_response:
            analyses = [
                event
                for event in conversation.state.events
                if isinstance(event, SecurityAnalysisEvent)
            ]
            assert len(analyses) == 1
            assert (
                conversation.state.execution_status
                == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
            )
            return
        messages = [
            event
            for event in conversation.state.events
            if isinstance(event, MessageEvent) and event.source == "agent"
        ]
        assert messages[-1].llm_message.content == [
            TextContent(text="value <secret-hidden>")
        ]
    finally:
        await asyncio.to_thread(conversation.close)
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_async_tool_thought_matches_sync_behavior(tmp_path):
    thoughts = []
    for use_async in [False, True]:
        message = Message(
            role="assistant",
            content=[TextContent(text="existing tool thought")],
            tool_calls=[
                MessageToolCall(
                    id="finish-call",
                    origin="completion",
                    name="finish",
                    arguments='{"message":"done"}',
                )
            ],
        )
        conversation = Conversation(
            agent=Agent(
                llm=TestLLM.from_messages([message]),
                tools=[],
                include_default_tools=["FinishTool", "ThinkTool"],
            ),
            workspace=str(tmp_path),
            visualizer=None,
            secrets={"TOKEN": "existing tool thought"},
        )
        try:
            conversation.send_message("finish")
            if use_async:
                await conversation.arun()
            else:
                await asyncio.to_thread(conversation.run)
            thoughts.append(
                [
                    event.thought
                    for event in conversation.state.events
                    if isinstance(event, ActionEvent)
                ]
            )
        finally:
            await asyncio.to_thread(conversation.close)
    assert thoughts[0]
    assert thoughts[0] == thoughts[1]


@pytest.mark.asyncio
async def test_async_response_masks_secrets_registered_during_lookup(tmp_path):
    requested = []
    values = ["first-secret-value", "second-secret-value", "third-secret-value"]

    async def serve_secret(reader, writer):
        request = await reader.readuntil(b"\r\n\r\n")
        index = int(request.split(b" ")[1].removeprefix(b"/"))
        requested.append(index)
        if index + 1 < len(values):
            await asyncio.to_thread(
                conversation.update_secrets,
                {
                    f"TOKEN_{index + 1}": LookupSecret(
                        url=f"http://127.0.0.1:{port}/{index + 1}"
                    )
                },
            )
        body = values[index].encode()
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Length: "
            + str(len(body)).encode()
            + b"\r\nConnection: close\r\n\r\n"
            + body
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(serve_secret, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    conversation = Conversation(
        agent=Agent(
            llm=TestLLM.from_messages(
                [
                    Message(
                        role="assistant", content=[TextContent(text=" ".join(values))]
                    )
                ]
            ),
            tools=[],
        ),
        workspace=str(tmp_path),
        visualizer=None,
        secrets={"TOKEN_0": LookupSecret(url=f"http://127.0.0.1:{port}/0")},
    )
    try:
        conversation.send_message("hello")
        await asyncio.wait_for(conversation.arun(), timeout=5)
        assert requested == [0, 1, 2]
        messages = [
            event
            for event in conversation.state.events
            if isinstance(event, MessageEvent) and event.source == "agent"
        ]
        assert messages[-1].llm_message.content == [
            TextContent(text="<secret-hidden> <secret-hidden> <secret-hidden>")
        ]
    finally:
        await asyncio.to_thread(conversation.close)
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_async_tool_observation_lookup_does_not_wait_on_state_lock(tmp_path):
    """A lookup first triggered by a tool's output must not run under the lock.

    The loopback server registers a secret while answering, which takes the
    state lock. If the tool masked its observation (and so made the lookup)
    while arun() held that lock, the request would block until httpx's 30 s
    timeout and the value would stay unmasked (#6642).
    """
    requested = asyncio.Event()

    async def serve_secret(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        requested.set()
        await asyncio.to_thread(
            conversation.update_secrets, {"NESTED": "nested-secret-value"}
        )
        body = b"loopback-secret-value"
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Length: "
            + str(len(body)).encode()
            + b"\r\nConnection: close\r\n\r\n"
            + body
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(serve_secret, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    llm = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[],
                tool_calls=[
                    MessageToolCall(
                        id="think-0",
                        origin="completion",
                        name="think",
                        arguments='{"thought":"test"}',
                    )
                ],
            ),
            Message(role="assistant", content=[TextContent(text="done")]),
        ]
    )
    conversation = Conversation(
        agent=Agent(
            llm=llm,
            tools=[],
            include_default_tools=["FinishTool", "ThinkTool"],
        ),
        workspace=str(tmp_path),
        visualizer=None,
        secrets={"TEST_TOKEN": LookupSecret(url=f"http://127.0.0.1:{port}/secret")},
    )
    try:
        conversation.send_message("hello")
        await asyncio.wait_for(conversation.arun(), timeout=10)
        assert requested.is_set()
        assert any(
            isinstance(event, ObservationEvent) and event.tool_name == "think"
            for event in conversation.state.events
        )
        registry = conversation.state.secret_registry
        assert (
            registry.mask_secrets_in_output("loopback-secret-value")
            == "<secret-hidden>"
        )
    finally:
        await asyncio.to_thread(conversation.close)
        server.close()
        await server.wait_closed()


class _LeakAction(Action):
    pass


class _LeakObservation(Observation):
    pass


class _LeakExecutor(ToolExecutor[_LeakAction, _LeakObservation]):
    def __call__(self, action, conversation=None):
        raise ValueError("loopback-secret-value nested-secret-value")


class _LeakTool(ToolDefinition[_LeakAction, _LeakObservation]):
    name = "leak_tool"

    @classmethod
    def create(cls, conv_state=None):
        return [
            cls(
                description="raises",
                action_type=_LeakAction,
                observation_type=_LeakObservation,
                executor=_LeakExecutor(),
            )
        ]


register_tool("LeakTool", _LeakTool)


@pytest.mark.asyncio
async def test_async_tool_error_lookup_does_not_wait_on_state_lock(
    tmp_path, monkeypatch
):
    """A lookup retried while masking a tool error must not run under the lock.

    The first request fails, so the value is looked up again when the error is
    masked. The loopback server registers another secret while answering, which
    takes the state lock.
    """
    monkeypatch.setattr(secret_registry, "FAILED_LOOKUP_RETRY_SECONDS", 0.0)
    requests = 0

    async def serve_secret(reader, writer):
        nonlocal requests
        await reader.readuntil(b"\r\n\r\n")
        requests += 1
        if requests == 1:
            writer.write(b"HTTP/1.1 500 Error\r\nContent-Length: 0\r\n\r\n")
        else:
            await asyncio.to_thread(
                conversation.update_secrets, {"NESTED": "nested-secret-value"}
            )
            body = b"loopback-secret-value"
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: "
                + str(len(body)).encode()
                + b"\r\nConnection: close\r\n\r\n"
                + body
            )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(serve_secret, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    llm = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[],
                tool_calls=[
                    MessageToolCall(
                        id="leak-0",
                        origin="completion",
                        name="leak_tool",
                        arguments="{}",
                    )
                ],
            ),
            Message(role="assistant", content=[TextContent(text="done")]),
        ]
    )
    conversation = Conversation(
        agent=Agent(llm=llm, tools=[Tool(name="LeakTool")]),
        workspace=str(tmp_path),
        visualizer=None,
        secrets={"TEST_TOKEN": LookupSecret(url=f"http://127.0.0.1:{port}/secret")},
    )
    try:
        conversation.send_message("hello")
        await asyncio.wait_for(conversation.arun(), timeout=10)
        errors = [
            event.error
            for event in conversation.state.events
            if isinstance(event, AgentErrorEvent)
        ]
        assert errors == [
            "Error executing tool 'leak_tool': <secret-hidden> <secret-hidden>"
        ]
    finally:
        await asyncio.to_thread(conversation.close)
        server.close()
        await server.wait_closed()
