"""Inject a user message inside a synthetic async Chat Completions transport.

The hook receives serialized requests. It never forwards them to the network.
"""

import asyncio
import json
import sys
from unittest.mock import patch

import httpx
from pydantic import SecretStr
from sdk_verify import emit, run_paths

from openhands.sdk import LLM, Agent, Conversation
from openhands.sdk.context.condenser import AgentResetCondenser
from openhands.sdk.context.condenser.agent_reset_condenser import AGENT_RESET_NOTICE
from openhands.sdk.event import (
    ActionEvent,
    Condensation,
    MessageEvent,
    ObservationEvent,
)


batch = sys.argv[1:] == ["batch"]
first = "Request A: reply ALPHA."
follow_up = "Request B: reply BRAVO493."
handoff = "Continue from checkpoint 949."
requests = []
paired_batches = []


def tool(call_id, name, **args):
    return {
        "id": call_id,
        "type": "function",
        "function": {"name": name, "arguments": json.dumps(args)},
    }


def require_pairs(messages, ids):
    """Reject split turns, missing or extra results, and mismatched call IDs."""
    calls = [i for i, m in enumerate(messages) if m.get("tool_calls")]
    results = [i for i, m in enumerate(messages) if m["role"] == "tool"]
    if not ids and not calls and not results:
        return
    if not ids or len(calls) != 1:
        raise ValueError("Expected one assistant tool batch")
    start = calls[0]
    assistant = messages[start]
    if (
        assistant["role"] != "assistant"
        or [t["id"] for t in assistant["tool_calls"]] != ids
    ):
        raise ValueError("Unexpected assistant batch")
    if (
        results != list(range(start + 1, start + 1 + len(ids)))
        or [messages[i]["tool_call_id"] for i in results] != ids
    ):
        raise ValueError("Expected one adjacent result per tool call")


def on_event(event):
    if batch and isinstance(event, ActionEvent) and event.tool_call_id == "left":
        conversation.send_message(follow_up)


async def respond(_client, request, **_kwargs):
    if request.url.host != "fixture.invalid":
        raise ValueError("Unexpected provider")
    messages = json.loads(request.content)["messages"]
    text = json.dumps(messages)
    requests.append(text)
    turn = len(requests)
    if batch:
        expected = {2: ["left", "right"], 4: ["after"]}.get(turn, [])
        try:
            require_pairs(messages, expected)
        except ValueError as error:
            # The provider client wraps transport exceptions as connection errors.
            print(f"Request {turn}: {error}", file=sys.stderr)
            raise
        if expected:
            paired_batches.append(expected)
    if turn == 1 and batch:
        reply = {
            "content": None,
            "tool_calls": [
                tool("left", "think", thought="alpha left"),
                tool("right", "think", thought="alpha right"),
            ],
        }
    elif turn == 1:
        # Hold A's response until B has been persisted on another thread.
        await asyncio.to_thread(conversation.send_message, follow_up)
        reply = {"content": "ALPHA"}
    elif turn == 2:
        if batch and follow_up not in str(messages[-1]["content"]):
            raise ValueError("Expected the queued input after the tool results")
        reply = {
            "content": None,
            "tool_calls": [tool("reset", "condense", message_to_future_self=handoff)],
        }
    elif batch and turn == 3:
        marker = "BRAVO493" if follow_up in text else "missing"
        reply = {
            "content": None,
            "tool_calls": [tool("after", "think", thought=marker)],
        }
    elif turn == (4 if batch else 3):
        reply = {"content": "BRAVO493" if follow_up in text else "No pending request."}
    else:
        raise ValueError("Unexpected request after the final answer")

    return httpx.Response(
        200,
        request=request,
        json={
            "id": f"chatcmpl-test-{turn}",
            "object": "chat.completion",
            "created": 1700000000,
            "model": "gpt-4o",
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", **reply},
                    "finish_reason": "tool_calls"
                    if reply.get("tool_calls")
                    else "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 10,
                "total_tokens": 110,
            },
        },
    )


paths = run_paths()
agent = Agent(
    llm=LLM(
        model="openai/gpt-4o",
        base_url="https://fixture.invalid/v1",
        api_key=SecretStr("synthetic"),
        num_retries=0,
        stream=False,
        usage_id="agent",
    ),
    tools=[],
    include_default_tools=["FinishTool", "ThinkTool"],
    condenser=AgentResetCondenser(warning_thresholds=()),
)


def open_conversation(conversation_id=None):
    return Conversation(
        agent=agent,
        workspace=str(paths["workspace"]),
        persistence_dir=str(paths["conversations"]),
        conversation_id=conversation_id,
        callbacks=[on_event],
        visualizer=None,
        max_iteration_per_run=6,
    )


conversation = open_conversation()
try:
    conversation.send_message(first)
    with patch.object(httpx.AsyncClient, "send", respond):
        asyncio.run(conversation.arun())
    status = conversation.state.execution_status.value
    conversation_id = conversation.state.id
    view_ids = [e.id for e in conversation.state.view.events]
finally:
    conversation.close()

reopened = open_conversation(conversation_id)
try:
    events = list(reopened.state.events)
    rebuilt = [e.id for e in reopened.state.view.events]
finally:
    reopened.close()

initial, deciding, fresh = requests[:3]
messages = [e for e in events if isinstance(e, MessageEvent)]
actions = [e for e in events if isinstance(e, ActionEvent)]
results = [e for e in events if isinstance(e, ObservationEvent)]
(reset,) = [e for e in events if isinstance(e, Condensation)]
if batch:
    a, b, answer_b = messages
    left, right, action, after = actions
    one, two, result, last = results
    sequence = [
        a,
        left,
        b,
        right,
        one,
        two,
        action,
        result,
        reset,
        after,
        last,
        answer_b,
    ]
    preceding_ok = (
        left.llm_response_id == right.llm_response_id
        and after.action.thought == "BRAVO493"
        and "alpha left" not in fresh
        and "alpha right" not in fresh
    )
else:
    a, b, answer_a, answer_b = messages
    (action,) = actions
    (result,) = results
    sequence = [a, b, answer_a, action, result, reset, answer_b]
    preceding_ok = answer_a.llm_message.content[0].text == "ALPHA"
emit(
    {
        "status": status,
        "ordered": (
            sequence == sorted(sequence, key=events.index)
            and b.source == "user"
            and b.llm_message.content[0].text == follow_up
            and preceding_ok
            and action.tool_name == "condense"
            and action.action.message_to_future_self == handoff
            and [r.action_id for r in results] == [a.id for a in actions]
            and not any(r.observation.is_error for r in results)
        ),
        "paired_batches": len(paired_batches),
        "first_saw_a_only": first in initial and follow_up not in initial,
        "deciding_copies": deciding.count(follow_up),
        "pending_copies": fresh.count(follow_up),
        "reset": (
            fresh.count(AGENT_RESET_NOTICE) == 1
            and fresh.count(handoff) == 1
            and first not in fresh
            and b.id not in reset.forgotten_event_ids
        ),
        "answered": answer_b.llm_message.content[0].text == "BRAVO493",
        "reopened": rebuilt == view_ids and rebuilt.count(b.id) == 1,
    }
)
