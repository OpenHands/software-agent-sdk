"""Exercise crash recovery with real subprocesses and an external SQLite ledger."""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import ClassVar

import pytest
from pydantic import Field
from rich.text import Text

from openhands.sdk import Agent, LocalConversation, Message, TextContent, Tool
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import ActionEvent, AgentErrorEvent
from openhands.sdk.event.conversation_state import ConversationStateUpdateEvent
from openhands.sdk.llm import MessageToolCall
from openhands.sdk.security.confirmation_policy import AlwaysConfirm
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool import (
    Action,
    Observation,
    ToolDefinition,
    ToolExecutor,
    register_tool,
)


class _SideEffectAction(Action):
    key: str = Field(description="Operation key")


class _SideEffectObservation(Observation):
    msg: str

    @property
    def visualize(self) -> Text:
        return Text(self.msg)


class _SideEffectExecutor(ToolExecutor[_SideEffectAction, _SideEffectObservation]):
    def __call__(
        self, action: _SideEffectAction, conversation=None
    ) -> _SideEffectObservation:
        if action.key == "charge":
            with sqlite3.connect(os.environ["CRASH_TEST_LEDGER"]) as db:
                db.execute("INSERT INTO writes VALUES (?)", (action.key,))
            if os.environ["CRASH_TEST_PHASE"] == "crash":
                os._exit(137)
        return _SideEffectObservation(msg=f"done:{action.key}")


class SideEffectTool(ToolDefinition[_SideEffectAction, _SideEffectObservation]):
    name: ClassVar[str] = "crash_test_side_effect"

    @classmethod
    def create(cls, conv_state=None, **params) -> Sequence[SideEffectTool]:
        return [
            cls(
                description="Test external write",
                action_type=_SideEffectAction,
                observation_type=_SideEffectObservation,
                executor=_SideEffectExecutor(),
            )
        ]


register_tool(SideEffectTool.name, SideEffectTool)


def _make_agent(keys: list[str]) -> Agent:
    messages: list[Message | Exception] = []
    if keys:
        messages.append(
            Message(
                role="assistant",
                content=[TextContent(text="Calling tools")],
                tool_calls=[
                    MessageToolCall(
                        id=f"call_{key}",
                        name=SideEffectTool.name,
                        arguments=json.dumps({"key": key}),
                        origin="completion",
                    )
                    for key in keys
                ],
            )
        )
    messages.append(Message(role="assistant", content=[TextContent(text="Done.")]))
    return Agent(
        llm=TestLLM.from_messages(messages, usage_id="crash_test"),
        tools=[Tool(name=SideEffectTool.name)],
        system_prompt="Test agent.",
    )


def _crash_worker() -> None:
    root = Path(os.environ["CRASH_TEST_ROOT"])
    keys = json.loads(os.environ["CRASH_TEST_KEYS"])
    phase = os.environ["CRASH_TEST_PHASE"]
    conversation = LocalConversation(
        agent=_make_agent(keys if phase == "crash" else []),
        workspace=root / "workspace",
        persistence_dir=root / "persist",
        conversation_id=uuid.UUID(os.environ["CRASH_TEST_ID"]),
        visualizer=None,
        stuck_detection=False,
    )
    if phase == "crash":
        if os.environ["CRASH_TEST_CONFIRM"] == "true":
            conversation.set_confirmation_policy(AlwaysConfirm())
        conversation.send_message("Run the operations")

    async def run() -> None:
        if os.environ["CRASH_TEST_ASYNC"] == "true":
            await conversation.arun()
        else:
            conversation.run()

    asyncio.run(run())
    if phase == "crash":
        assert (
            conversation.state.execution_status
            == ConversationExecutionStatus.WAITING_FOR_CONFIRMATION
        )
        asyncio.run(run())

    branch = conversation.state.active_branch()
    print(
        json.dumps(
            {
                "actions": [
                    event.tool_call_id
                    for event in branch
                    if isinstance(event, ActionEvent)
                ],
                "errors": [
                    event.tool_call_id
                    for event in branch
                    if isinstance(event, AgentErrorEvent)
                ],
                "status": conversation.state.execution_status.value,
            }
        )
    )
    conversation.close()


@pytest.mark.parametrize("confirm", [False, True], ids=["never", "always"])
@pytest.mark.parametrize("async_run", [False, True], ids=["run", "arun"])
@pytest.mark.parametrize("parallel", [False, True], ids=["single", "batch"])
def test_crash_resume_keeps_actions_without_reexecuting(
    tmp_path: Path, confirm: bool, async_run: bool, parallel: bool
) -> None:
    """Kill after committing a write, before the action's result is persisted."""
    (tmp_path / "workspace").mkdir()
    ledger = tmp_path / "ledger.db"
    with sqlite3.connect(ledger) as db:
        db.execute("CREATE TABLE writes (key TEXT)")
    keys = ["lookup", "charge"] if parallel else ["charge"]
    env = {
        **os.environ,
        "CRASH_TEST_ROOT": str(tmp_path),
        "CRASH_TEST_LEDGER": str(ledger),
        "CRASH_TEST_ID": str(uuid.uuid4()),
        "CRASH_TEST_KEYS": json.dumps(keys),
        "CRASH_TEST_CONFIRM": str(confirm).lower(),
        "CRASH_TEST_ASYNC": str(async_run).lower(),
        "OPENHANDS_SUPPRESS_BANNER": "1",
        "OH_PERSISTENCE_DIR": str(tmp_path / "user-state"),
    }
    command = [
        sys.executable,
        "-c",
        "from tests.sdk.conversation.local.test_crash_resume_recovery "
        "import _crash_worker; _crash_worker()",
    ]
    crash = subprocess.run(
        command,
        env={**env, "CRASH_TEST_PHASE": "crash"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert crash.returncode == 137, crash.stderr
    with sqlite3.connect(ledger) as db:
        assert db.execute("SELECT COUNT(*) FROM writes").fetchone()[0] == 1

    resume = subprocess.run(
        command,
        env={**env, "CRASH_TEST_PHASE": "resume"},
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert resume.returncode == 0, resume.stderr
    with sqlite3.connect(ledger) as db:
        assert db.execute("SELECT COUNT(*) FROM writes").fetchone()[0] == 1
    result = json.loads(resume.stdout.strip().splitlines()[-1])
    expected = [f"call_{key}" for key in keys]
    assert result["actions"] == expected
    assert result["errors"] == expected
    assert result["status"] == ConversationExecutionStatus.FINISHED.value


def test_resume_does_not_restore_an_action_from_an_abandoned_branch(
    tmp_path: Path,
) -> None:
    conversation_id = uuid.uuid4()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    conversation = LocalConversation(
        agent=_make_agent(["charge"]),
        workspace=workspace,
        persistence_dir=tmp_path / "persist",
        conversation_id=conversation_id,
        visualizer=None,
        stuck_detection=False,
    )
    conversation.set_confirmation_policy(AlwaysConfirm())
    conversation.send_message("Run the operation")
    conversation.run()
    action = conversation.state.waiting_actions()[0]
    conversation.navigate_to(action.parent_id)
    conversation.send_message("Continue without the abandoned operation")
    latest_message_id = conversation.state.leaf_event_id
    with conversation._state:
        conversation._state.transition(ConversationExecutionStatus.RUNNING, "crash")

    resumed = LocalConversation(
        agent=_make_agent([]),
        workspace=workspace,
        persistence_dir=tmp_path / "persist",
        conversation_id=conversation_id,
        visualizer=None,
        stuck_detection=False,
    )
    resumed.run()
    branch = resumed.state.active_branch()
    assert latest_message_id in {event.id for event in branch}
    assert action.id not in {event.id for event in branch}
    assert not any(isinstance(event, AgentErrorEvent) for event in branch)
    resumed.close()
    conversation.close()


def test_resume_keeps_state_updates_out_of_the_recovered_branch(tmp_path: Path) -> None:
    conversation_id = uuid.uuid4()
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    conversation = LocalConversation(
        agent=_make_agent(["lookup"]),
        workspace=workspace,
        persistence_dir=tmp_path / "persist",
        conversation_id=conversation_id,
        visualizer=None,
        stuck_detection=False,
    )
    conversation.set_confirmation_policy(AlwaysConfirm())
    conversation.send_message("Run the operation")
    conversation.run()
    action = conversation.state.waiting_actions()[0]
    with conversation._state:
        conversation._state.transition(ConversationExecutionStatus.RUNNING, "crash")
        conversation._state.append_event(
            ConversationStateUpdateEvent(key="execution_status", value="running")
        )

    resumed = LocalConversation(
        agent=_make_agent([]),
        workspace=workspace,
        persistence_dir=tmp_path / "persist",
        conversation_id=conversation_id,
        visualizer=None,
        stuck_detection=False,
    )
    resumed.run()
    branch = resumed.state.active_branch()
    assert action.id in {event.id for event in branch}
    assert [
        event.tool_call_id for event in branch if isinstance(event, AgentErrorEvent)
    ] == [action.tool_call_id]
    assert not any(isinstance(event, ConversationStateUpdateEvent) for event in branch)
    resumed.close()
    conversation.close()
