"""Stop hooks must not block the event loop or hold the state lock in ``arun()``.

Regression: ``arun()`` ran the (synchronous, subprocess-based) Stop hook inline on
the event loop while holding the conversation state lock. A slow Stop hook froze
the whole agent-server -- ``/alive``, websockets and every other conversation --
until the hook exited, so Kubernetes killed the pod as unresponsive.
"""

import asyncio
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import SecretStr

from openhands.sdk.agent import Agent
from openhands.sdk.conversation import LocalConversation
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.event import MessageEvent
from openhands.sdk.hooks.config import HookConfig
from openhands.sdk.llm import LLM
from tests.command_utils import python_command


HOOK_SECONDS = 1.0


def _stop_hook_command(started: Path, *, deny_first: bool = False) -> str:
    """Touch ``started``, sleep, then allow (or deny the first call only)."""
    deny = (
        "first = not Path(str(p) + '.done').exists(); "
        "Path(str(p) + '.done').touch(); "
        "print(json.dumps({'decision': 'deny', 'additionalContext': 'Fix it'} "
        "if first else {'decision': 'allow'})); "
        "sys.exit(2 if first else 0)"
        if deny_first
        else "print(json.dumps({'decision': 'allow'}))"
    )
    return python_command(
        "import json, sys, time; from pathlib import Path; "
        f"p = Path({str(started)!r}); p.touch(); "
        f"time.sleep({HOOK_SECONDS}); {deny}"
    )


def _make_conversation(tmp_path: Path, command: str) -> LocalConversation:
    hook_config = HookConfig.from_dict(
        {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": command}]}]}}
    )
    agent = Agent(llm=LLM(model="test-model", api_key=SecretStr("k")), tools=[])
    conversation = LocalConversation(
        agent=agent,
        workspace=tmp_path,
        hook_config=hook_config,
        visualizer=None,
        max_iteration_per_run=10,
    )
    conversation.send_message("Hello")
    return conversation


@pytest.fixture
def astep_calls():
    """Replace the LLM step with one that finishes at once; yields a call counter."""
    calls = {"count": 0}

    async def finishing_astep(self, conversation, on_event, on_token=None):
        calls["count"] += 1
        conversation.state.execution_status = ConversationExecutionStatus.FINISHED

    with patch.object(Agent, "astep", finishing_astep):
        yield calls


async def _wait_for(path: Path, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} never appeared"
        await asyncio.sleep(0.02)


async def _max_loop_stall(stop: asyncio.Event) -> float:
    worst, last = 0.0, time.monotonic()
    while not stop.is_set():
        await asyncio.sleep(0.02)
        now = time.monotonic()
        worst, last = max(worst, now - last), now
    return worst


async def test_stop_hook_does_not_block_event_loop(tmp_path, astep_calls):
    started = tmp_path / "started"
    conversation = _make_conversation(tmp_path, _stop_hook_command(started))

    stop = asyncio.Event()
    probe = asyncio.create_task(_max_loop_stall(stop))
    await conversation.arun()
    stop.set()
    worst_stall = await probe
    conversation.close()

    assert started.exists()
    assert worst_stall < HOOK_SECONDS / 2


async def test_state_lock_is_free_while_stop_hook_runs(tmp_path, astep_calls):
    started = tmp_path / "started"
    conversation = _make_conversation(tmp_path, _stop_hook_command(started))
    lock = conversation._state._lock
    acquired: list[bool] = []

    def acquire_once_hook_is_running() -> None:
        # A plain thread: it must not depend on the event loop being responsive.
        while not started.exists():
            time.sleep(0.01)
        got = lock.acquire(blocking=True, timeout=HOOK_SECONDS / 4)
        if got:
            lock.release()
        acquired.append(got)

    thread = threading.Thread(target=acquire_once_hook_is_running)
    thread.start()
    await conversation.arun()
    thread.join()
    conversation.close()

    assert acquired == [True]


async def test_stop_hook_denial_in_arun_injects_feedback_and_continues(
    tmp_path, astep_calls
):
    started = tmp_path / "started"
    conversation = _make_conversation(
        tmp_path, _stop_hook_command(started, deny_first=True)
    )

    await conversation.arun()

    feedback = [
        event
        for event in conversation.state.events
        if isinstance(event, MessageEvent)
        and event.source == "environment"
        and "Fix it" in str(event.llm_message.content)
    ]
    conversation.close()

    assert astep_calls["count"] == 2
    assert len(feedback) == 1
    assert conversation.state.execution_status == ConversationExecutionStatus.FINISHED


async def test_message_sent_during_stop_hook_is_not_dropped(tmp_path, astep_calls):
    started = tmp_path / "started"
    conversation = _make_conversation(tmp_path, _stop_hook_command(started))

    run = asyncio.create_task(conversation.arun())
    await _wait_for(started)
    await asyncio.to_thread(conversation.send_message, "One more thing")
    await run
    conversation.close()

    # The allowing hook result is stale once a new user message arrived, so the
    # agent must take another step for it instead of ending the run.
    assert astep_calls["count"] == 2


async def test_arun_without_stop_hooks_is_unchanged(tmp_path, astep_calls):
    agent = Agent(llm=LLM(model="test-model", api_key=SecretStr("k")), tools=[])
    conversation = LocalConversation(
        agent=agent, workspace=tmp_path, visualizer=None, max_iteration_per_run=10
    )
    conversation.send_message("Hello")

    await conversation.arun()
    conversation.close()

    assert astep_calls["count"] == 1
