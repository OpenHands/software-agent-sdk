"""Integration-like tests for conversation lease ownership."""

import asyncio
import json
import signal
import sys
import time
from collections.abc import Sequence
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Self
from uuid import UUID

import pytest
from litellm.types.utils import ChatCompletionMessageToolCall, Function
from pydantic import SecretStr

from openhands.agent_server.conversation_lease import (
    LEASE_FILE_NAME,
    ConversationOwnershipLostError,
)
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.models import StartConversationRequest
from openhands.sdk import LLM, Action, Agent, Observation, Tool
from openhands.sdk.context.view import View, get_observation_dispositions
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import (
    ActionEvent,
    AgentErrorEvent,
    Event,
    MessageEvent,
    ObservationEvent,
    SystemPromptEvent,
)
from openhands.sdk.event.error_classification import FailureKind
from openhands.sdk.llm import Message, MessageToolCall, TextContent
from openhands.sdk.security.confirmation_policy import NeverConfirm
from openhands.sdk.security.risk import SecurityRisk
from openhands.sdk.tool import ToolDefinition, ToolExecutor, register_tool
from openhands.sdk.tool.tool import DeclaredResources
from openhands.sdk.utils.cipher import Cipher
from openhands.sdk.workspace import LocalWorkspace
from openhands.tools.terminal.definition import TerminalAction, TerminalObservation


def _request(workspace_dir: Path) -> StartConversationRequest:
    return StartConversationRequest(
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
    )


def _create_running_terminal_action(tool_call_id: str = "call_1") -> ActionEvent:
    tool_call = MessageToolCall.from_chat_tool_call(
        ChatCompletionMessageToolCall(
            id=tool_call_id,
            type="function",
            function=Function(
                name="terminal",
                arguments='{"command": "sleep 30"}',
            ),
        )
    )
    return ActionEvent(
        thought=[TextContent(text="run sleep")],
        action=TerminalAction(command="sleep 30"),
        tool_name="terminal",
        tool_call_id=tool_call_id,
        tool_call=tool_call,
        llm_response_id="response_1",
        security_risk=SecurityRisk.LOW,
        summary="run sleep",
    )


def _terminal_observation(action: ActionEvent, text: str = "done") -> ObservationEvent:
    return ObservationEvent(
        observation=TerminalObservation.from_text(
            text,
            command="sleep 30",
            exit_code=0,
        ),
        action_id=action.id,
        tool_name="terminal",
        tool_call_id=action.tool_call_id,
    )


def _load_disk_events(conversation_dir: Path) -> list[Event]:
    event_files = sorted(
        (conversation_dir / "events").glob("event-*.json"),
        key=lambda path: int(path.name.split("-")[1]),
    )
    return [Event.model_validate_json(path.read_text()) for path in event_files]


def _expire_lease(conversation_dir: Path) -> None:
    lease_path = conversation_dir / LEASE_FILE_NAME
    payload = json.loads(lease_path.read_text())
    payload["expires_at"] = 0
    lease_path.write_text(json.dumps(payload))


@pytest.mark.asyncio
async def test_live_lease_blocks_split_brain_resume_with_disk_events(tmp_path):
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()

    async with ConversationService(conversations_dir=conversations_dir) as primary:
        conversation_info, _ = await primary.start_conversation(_request(workspace_dir))
        assert primary._event_services is not None
        primary_event_service = primary._event_services[conversation_info.id]
        primary_state = await primary_event_service.get_state()
        conversation_dir = conversations_dir / conversation_info.id.hex

        running_action = _create_running_terminal_action()
        primary_state.events.append(running_action)
        primary_state.execution_status = ConversationExecutionStatus.RUNNING

        assert [
            type(event).__name__ for event in _load_disk_events(conversation_dir)
        ] == [
            "ActionEvent",
            "ConversationStateUpdateEvent",
        ]

        async with ConversationService(
            conversations_dir=conversations_dir
        ) as secondary:
            assert secondary._event_services is not None
            assert conversation_info.id not in secondary._event_services
            primary_state.events.append(_terminal_observation(running_action))

        disk_events = _load_disk_events(conversation_dir)
        assert any(isinstance(event, ObservationEvent) for event in disk_events)
        assert not any(isinstance(event, AgentErrorEvent) for event in disk_events)


@pytest.mark.asyncio
async def test_expired_lease_takeover_fences_stale_writer_with_disk_events(tmp_path):
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()

    async with ConversationService(conversations_dir=conversations_dir) as primary:
        conversation_info, _ = await primary.start_conversation(_request(workspace_dir))
        assert primary._event_services is not None
        primary_event_service = primary._event_services[conversation_info.id]
        primary_state = await primary_event_service.get_state()
        conversation_dir = conversations_dir / conversation_info.id.hex

        running_action = _create_running_terminal_action()
        primary_state.events.append(running_action)
        primary_state.execution_status = ConversationExecutionStatus.RUNNING
        _expire_lease(conversation_dir)

        async with ConversationService(
            conversations_dir=conversations_dir
        ) as secondary:
            assert secondary._event_services is not None
            assert conversation_info.id in secondary._event_services

            disk_events = _load_disk_events(conversation_dir)
            assert any(isinstance(event, AgentErrorEvent) for event in disk_events)

            with pytest.raises(ConversationOwnershipLostError):
                primary_state.events.append(
                    _terminal_observation(running_action, "late result")
                )

            with pytest.raises(ConversationOwnershipLostError):
                primary_state.execution_status = ConversationExecutionStatus.ERROR


@pytest.mark.asyncio
@pytest.mark.parametrize("with_completed_sibling", [False, True])
@pytest.mark.parametrize("compatible_reader", [False, True], ids=["legacy", "typed"])
async def test_crash_recovery_error_is_on_active_branch_for_next_turn(
    tmp_path, monkeypatch, with_completed_sibling: bool, compatible_reader: bool
):
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()

    async with ConversationService(conversations_dir=conversations_dir) as primary:
        conversation_info, _ = await primary.start_conversation(_request(workspace_dir))
        assert primary._event_services is not None
        event_service = primary._event_services[conversation_info.id]
        state = await event_service.get_state()
        conversation = event_service._conversation
        assert conversation is not None
        conversation_dir = conversations_dir / conversation_info.id.hex

        # Establish a realistic active branch before the in-flight action.
        system_prompt = SystemPromptEvent(
            system_prompt=TextContent(text="You are a coding agent."), tools=[]
        )
        conversation._on_event(system_prompt)
        user_message = MessageEvent(
            source="user",
            llm_message=Message(
                role="user", content=[TextContent(text="run the command")]
            ),
        )
        conversation._on_event(user_message)
        stale_leaf = state.leaf_event_id
        assert stale_leaf == user_message.id

        running_action = _create_running_terminal_action("chatcmpl-tool-crash-recovery")
        conversation._on_event(running_action)
        state.execution_status = ConversationExecutionStatus.RUNNING
        assert state.leaf_event_id == running_action.id
        sibling_result = None
        if with_completed_sibling:
            sibling = _create_running_terminal_action(
                running_action.tool_call_id
            ).model_copy(update={"thought": []})
            conversation._on_event(sibling)
            sibling_result = _terminal_observation(sibling, "sibling completed")
            conversation._on_event(sibling_result)

        # Reproduce the crash window: the action event file exists, while the
        # base snapshot still points at the preceding user message.
        base_state_path = conversation_dir / "base_state.json"
        base_state = json.loads(base_state_path.read_text())
        base_state["leaf_event_id"] = stale_leaf
        base_state_path.write_text(json.dumps(base_state))
        _expire_lease(conversation_dir)

        outcome_gate = "OPENHANDS_NATIVE_TOOL_OUTCOME_COMPATIBLE_IDS"
        if compatible_reader:
            monkeypatch.setenv(outcome_gate, str(conversation_info.id))
        else:
            monkeypatch.delenv(outcome_gate, raising=False)

        async with ConversationService(
            conversations_dir=conversations_dir
        ) as secondary:
            assert secondary._event_services is not None
            recovered = secondary._event_services[conversation_info.id]
            recovered_state = await recovered.get_state()

            disk_events = _load_disk_events(conversation_dir)
            recovery_error = next(
                event for event in disk_events if isinstance(event, AgentErrorEvent)
            )
            assert recovery_error.tool_call_id == running_action.tool_call_id
            assert recovery_error.action_id == (
                running_action.id if compatible_reader else None
            )
            assert recovery_error.recovery_reason == "server_restart"
            assert recovery_error.classification is not None
            assert recovery_error.classification.kind == FailureKind.INTERNAL
            assert recovery_error.classification.retryable is False
            assert not recovered_state.get_unmatched_actions(
                recovered_state.active_branch()
            )
            assert recovery_error.id in {
                event.id for event in recovered_state.view.events
            }

            # Resume exactly as a follow-up automation does.
            await recovered.send_message(
                Message(
                    role="user",
                    content=[TextContent(text="continue after the restart")],
                ),
                run=False,
            )

            late_result = _terminal_observation(running_action, "late completion")
            recovered.get_conversation()._on_event(late_result)
            event_files = list((conversation_dir / "events").glob("event-*.json"))
            original_bytes = {path: path.read_bytes() for path in event_files}
            disk_events = _load_disk_events(conversation_dir)

            dispositions = get_observation_dispositions(disk_events)

            recovery_disposition = next(
                disposition
                for disposition in dispositions
                if disposition.canonical_event_id == recovery_error.id
            )
            exact_owner = compatible_reader or sibling_result is None
            assert recovery_disposition.out_of_view_event_ids == (
                (late_result.id,) if exact_owner else ()
            )
            view_ids = {event.id for event in View.from_events(disk_events).events}
            assert (recovery_error.id in view_ids) is exact_owner
            assert (late_result.id in view_ids) is not exact_owner
            if sibling_result is not None:
                assert sibling_result.id in view_ids
                assert sibling_result.id in {
                    event.id for event in recovered_state.view.events
                }
            assert {path: path.read_bytes() for path in event_files} == original_bytes

            # Must not raise: the next turn/condenser needs a valid tool-call
            # boundary in the active branch.
            recovered_state.view.manipulation_indices


class RestartBatchAction(Action):
    index: int


class RestartBatchObservation(Observation):
    pass


class RestartBatchExecutor(ToolExecutor[RestartBatchAction, RestartBatchObservation]):
    def __init__(self, path: Path) -> None:
        self.path = path

    def __call__(
        self, action: RestartBatchAction, conversation=None
    ) -> RestartBatchObservation:
        with (self.path / f"tool-{action.index}.log").open("a") as log:
            log.write("executed\n")
        until = time.monotonic() + 30
        while not (self.path / "release").exists() and time.monotonic() < until:
            time.sleep(0.02)
        return RestartBatchObservation.from_text("Done")


class RestartBatchTool(ToolDefinition[RestartBatchAction, RestartBatchObservation]):
    @classmethod
    def create(cls, conv_state, path: str) -> Sequence[Self]:
        return [
            cls(
                description="Record a tool execution and wait for release.",
                action_type=RestartBatchAction,
                observation_type=RestartBatchObservation,
                executor=RestartBatchExecutor(Path(path)),
            )
        ]

    def declared_resources(self, action: Action) -> DeclaredResources:
        return DeclaredResources(keys=(), declared=True)


async def _start_crash_batch(
    conversations_dir: Path, workspace_dir: Path, provider_url: str, workers: int
) -> None:
    register_tool(RestartBatchTool.name, RestartBatchTool)
    request = StartConversationRequest(
        agent=Agent(
            llm=LLM(
                model="openai/gpt-4o-mini",
                api_key=SecretStr("test"),
                base_url=provider_url,
                usage_id="agent",
            ),
            tools=[
                Tool(name=RestartBatchTool.name, params={"path": str(workspace_dir)})
            ],
            tool_concurrency_limit=workers,
        ),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
        autotitle=False,
    )
    async with ConversationService(
        conversations_dir=conversations_dir, cipher=Cipher("restart-batch-test")
    ) as service:
        info, _ = await service.start_conversation(request)
        assert service._event_services is not None
        events = service._event_services[info.id]
        (workspace_dir / "conversation-id").write_text(info.id.hex)
        await events.send_message(
            Message(role="user", content=[TextContent(text="Run all three tools.")]),
            run=True,
        )
        await events.wait_for_run_completion(timeout=30)


@pytest.fixture
def crash_batch_provider():
    requests = []

    class Provider(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(payload["messages"])
            message = {"role": "assistant", "content": "Continued."}
            if len(requests) == 1:
                message = {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": f"call_{i}",
                            "type": "function",
                            "function": {
                                "name": RestartBatchTool.name,
                                "arguments": json.dumps({"index": i}),
                            },
                        }
                        for i in range(1, 4)
                    ],
                }
            body = json.dumps(
                {
                    "id": f"chatcmpl-restart-{len(requests)}",
                    "object": "chat.completion",
                    "created": int(time.time()),
                    "model": "gpt-4o-mini",
                    "choices": [
                        {
                            "index": 0,
                            "message": message,
                            "finish_reason": "tool_calls"
                            if "tool_calls" in message
                            else "stop",
                        },
                    ],
                    "usage": {
                        "prompt_tokens": 10,
                        "completion_tokens": 5,
                        "total_tokens": 15,
                    },
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", requests
        finally:
            server.shutdown()
            thread.join()


@pytest.mark.skipif(sys.platform == "win32", reason="requires SIGKILL")
@pytest.mark.parametrize("workers, saved_batch_head", [(1, False), (3, True)])
async def test_killed_tool_batch_resumes_before_fresh_user_input(
    tmp_path, crash_batch_provider, workers: int, saved_batch_head: bool
):
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    provider_url, requests = crash_batch_provider
    # Start with a fresh import path even if earlier tests loaded browser_use.
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "tests.cross.test_conversation_lease_behavior",
        str(conversations_dir),
        str(workspace_dir),
        provider_url,
        str(workers),
        cwd=Path(__file__).resolve().parents[2],
    )
    try:
        async with asyncio.timeout(30):
            while len(list(workspace_dir.glob("tool-*.log"))) < workers:
                assert process.returncode is None, "Tool batch worker exited early"
                await asyncio.sleep(0.02)
    finally:
        if process.returncode is None:
            process.kill()
        await asyncio.wait_for(process.wait(), timeout=10)
    assert process.returncode == -signal.SIGKILL
    conversation_id = UUID(hex=(workspace_dir / "conversation-id").read_text())
    conversation_dir = conversations_dir / conversation_id.hex
    actions = [
        event
        for event in _load_disk_events(conversation_dir)
        if isinstance(event, ActionEvent)
    ]
    assert [action.tool_call_id for action in actions] == ["call_1", "call_2", "call_3"]
    base_state_path = conversation_dir / "base_state.json"
    base_state = json.loads(base_state_path.read_text())
    assert base_state["execution_status"] == "running"
    if saved_batch_head:
        base_state["leaf_event_id"] = actions[-1].id
        base_state_path.write_text(json.dumps(base_state))
    _expire_lease(conversation_dir)
    (workspace_dir / "release").touch()
    tool_logs = {
        path.name: path.read_text() for path in workspace_dir.glob("tool-*.log")
    }

    register_tool(RestartBatchTool.name, RestartBatchTool)
    async with ConversationService(
        conversations_dir=conversations_dir, cipher=Cipher("restart-batch-test")
    ) as service:
        assert service._event_services is not None
        recovered = service._event_services[conversation_id]
        await recovered.send_message(
            Message(
                role="user", content=[TextContent(text="Continue after the restart.")]
            ),
            run=True,
        )
        assert await recovered.wait_for_run_completion(timeout=15) == (
            ConversationExecutionStatus.FINISHED
        )
        state = await recovered.get_state()
        branch = state.active_branch()

    assert len(requests) == 2
    messages = requests[-1]
    assert [message["role"] for message in messages] == [
        "system",
        "user",
        "assistant",
        "tool",
        "tool",
        "tool",
        "user",
    ]
    call_ids = [call["id"] for call in messages[2]["tool_calls"]]
    assert call_ids == ["call_1", "call_2", "call_3"]
    assert [message["tool_call_id"] for message in messages[3:6]] == call_ids
    assert "Continue after the restart." in str(messages[-1]["content"])
    assert state.view.events == View.from_events(branch).events
    assert state.get_unmatched_actions(branch) == []
    assert {
        path.name: path.read_text() for path in workspace_dir.glob("tool-*.log")
    } == tool_logs
    errors = [event for event in branch if isinstance(event, AgentErrorEvent)]
    assert [(error.action_id, error.tool_call_id) for error in errors] == [
        (action.id, action.tool_call_id) for action in actions
    ]
    assert all(error.recovery_reason == "server_restart" for error in errors)


if __name__ == "__main__":
    conversations, workspace, provider, worker_count = sys.argv[1:]
    asyncio.run(
        _start_crash_batch(
            Path(conversations), Path(workspace), provider, int(worker_count)
        )
    )
