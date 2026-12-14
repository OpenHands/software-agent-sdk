"""Inject a user message inside a synthetic async Chat Completions transport.

The hook receives serialized requests. It never forwards them to the network.
"""

import asyncio
import json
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


first = "Request A: reply ALPHA."
follow_up = "Request B: reply BRAVO493."
handoff = "Continue from checkpoint 949."
requests = []


async def respond(_client, request, **_kwargs):
    if request.url.host != "fixture.invalid":
        raise ValueError("Unexpected provider")
    messages = json.loads(request.content)["messages"]
    text = json.dumps(messages)
    requests.append(text)
    turn = len(requests)
    if turn == 1:
        # Hold A's response until B has been persisted on another thread.
        await asyncio.to_thread(conversation.send_message, follow_up)
        reply = {"content": "ALPHA"}
    elif turn == 2:
        # Seeing B in this request is not an answer. Reset without mentioning B.
        reply = {
            "content": None,
            "tool_calls": [
                {
                    "id": "reset",
                    "type": "function",
                    "function": {
                        "name": "condense",
                        "arguments": json.dumps({"message_to_future_self": handoff}),
                    },
                }
            ],
        }
    elif turn == 3:
        reply = {"content": "BRAVO493" if follow_up in text else "No pending request."}
    else:
        raise ValueError("Expected exactly three requests")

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
                    "finish_reason": "tool_calls" if turn == 2 else "stop",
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
    include_default_tools=["FinishTool"],
    condenser=AgentResetCondenser(warning_thresholds=()),
)


def open_conversation(conversation_id=None):
    return Conversation(
        agent=agent,
        workspace=str(paths["workspace"]),
        persistence_dir=str(paths["conversations"]),
        conversation_id=conversation_id,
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

initial, deciding, fresh = requests
a, b, answer_a, answer_b = [e for e in events if isinstance(e, MessageEvent)]
(action,) = [e for e in events if isinstance(e, ActionEvent)]
(result,) = [e for e in events if isinstance(e, ObservationEvent)]
(reset,) = [e for e in events if isinstance(e, Condensation)]
sequence = [a, b, answer_a, action, result, reset, answer_b]
emit(
    {
        "status": status,
        "ordered": (
            sequence == sorted(sequence, key=events.index)
            and b.source == "user"
            and b.llm_message.content[0].text == follow_up
            and answer_a.llm_message.content[0].text == "ALPHA"
            and action.tool_name == "condense"
            and action.action.message_to_future_self == handoff
            and result.action_id == action.id
            and not result.observation.is_error
        ),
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
