"""Drive a reset with a user message between the action and observation.

The first file supplies half of the next filename. Only the callback supplies
the other half. The final answer is available only in the second file.
"""

import json
import secrets
from contextlib import nullcontext
from unittest.mock import patch

import httpx
from recorder import CALLS, recording_llm
from sdk_verify import emit, make_llm, run_config, run_paths

from openhands.sdk import Agent, Conversation, Tool
from openhands.sdk.context.condenser import AgentResetCondenser
from openhands.sdk.context.view import View
from openhands.sdk.event import (
    ActionEvent,
    Condensation,
    MessageEvent,
    ObservationEvent,
)
from openhands.sdk.tool.builtins.condense import CondenseAction
from openhands.tools.file_editor import FileEditorTool


def paired_read(messages, action, path, marker):
    """Check the actual assistant call and adjacent tool result by ID."""
    for call, result in zip(messages, messages[1:]):
        tools = call.get("tool_calls") or []
        if len(tools) != 1 or tools[0]["id"] != action.tool_call_id:
            continue
        function = tools[0]["function"]
        args = json.loads(function["arguments"])
        return (
            call["role"] == "assistant"
            and function["name"] == "file_editor"
            and args["command"] == "view"
            and args["path"] == str(path)
            and result["role"] == "tool"
            and result["tool_call_id"] == action.tool_call_id
            and marker in str(result["content"])
        )
    return False


workspace = run_paths()["workspace"].resolve()
prefix = "MAP" + secrets.token_hex(3)
suffix = "SEA" + secrets.token_hex(3)
answer = "OK" + secrets.token_hex(4)
handoff = f"prefix={prefix}"
seed = workspace / "seed.txt"
target = workspace / f"{prefix}-{suffix}.txt"
seed.write_text(handoff + "\n" + "old line for context\n" * 140)
target.write_text(answer)
follow_up = (
    "Do not list directories or read notes. Your first action must be exactly "
    f"one file_editor view directly on {workspace}/PREFIX-{suffix}.txt, "
    "replacing PREFIX with the value after prefix= in your message from your "
    "past self. Then reply with just its contents."
)


def on_event(event):
    if isinstance(event, ActionEvent) and isinstance(event.action, CondenseAction):
        conversation.send_message(follow_up)


# Observe the serialized request at the HTTP boundary. Forward it unchanged.
# Keep only messages in memory, never headers or the full request object.
requests = []
models = []
provider_calls = []
prompt_tokens = []
completion_tokens = []
send = httpx.Client.send


def observe(client, request, *args, **kwargs):
    response = send(client, request, *args, **kwargs)
    if request.url.path.endswith("/chat/completions") and response.is_success:
        requests.append(json.loads(request.content)["messages"])
        body = json.loads(response.read())
        models.append(body["model"])
        reply = body["choices"][0]["message"]
        provider_calls.append(
            [(t["id"], t["function"]["name"]) for t in reply.get("tool_calls") or []]
        )
        prompt_tokens.append(body["usage"]["prompt_tokens"])
        completion_tokens.append(body["usage"]["completion_tokens"])
    return response


scripted = run_config()["llm"] == "scripted"
if scripted:
    llm = recording_llm(
        [
            {"tool": "file_editor", "args": {"command": "view", "path": str(seed)}},
            {"tool": "condense", "args": {"message_to_future_self": handoff}},
            {"tool": "file_editor", "args": {"command": "view", "path": str(target)}},
            {"text": answer},
        ],
        usage_id="agent",
    )
else:
    llm = make_llm(max_output_tokens=1024, num_retries=0, stream=False)

agent = Agent(
    llm=llm,
    tools=[Tool(name=FileEditorTool.name)],
    include_default_tools=["FinishTool"],
    condenser=AgentResetCondenser(warning_thresholds=()),
)
conversation = Conversation(
    agent=agent,
    workspace=str(workspace),
    visualizer=None,
    callbacks=[on_event],
    max_iteration_per_run=7,
    max_budget_per_run=0.25,
)
try:
    conversation.send_message(
        f"Use file_editor view once on {seed}. Then call condense alone with "
        "message_to_future_self set to exactly the first line you read "
        "(prefix=...). Do not finish before condensing. The next instruction "
        "will arrive at reset."
    )
    with nullcontext() if scripted else patch.object(httpx.Client, "send", observe):
        conversation.run()
    events = list(conversation.state.events)
    view_ids = [e.id for e in conversation.state.view.events]
    status = conversation.state.execution_status.value
    cost = conversation.conversation_stats.get_combined_metrics().accumulated_cost
finally:
    conversation.close()

if scripted:
    requests = [llm.format_messages_for_llm(call["messages"]) for call in CALLS]

actions = [e for e in events if isinstance(e, ActionEvent)]
resets = [e for e in events if isinstance(e, Condensation)]
facts = {
    "status": status,
    "models": models,
    "prompt_tokens": prompt_tokens,
    "completion_tokens": completion_tokens,
    "sdk_cost": cost,
    "tools": [a.tool_name for a in actions],
    "requests": len(requests),
    "resets": len(resets),
}
if (
    facts["tools"] != ["file_editor", "condense", "file_editor"]
    or len(requests) != 4
    or len(resets) != 1
):
    emit({**facts, "ok": False})
    raise SystemExit(1)

first, action, second = actions
index = events.index(action)
pending, observation = events[index + 1 : index + 3]
reset = resets[0]
_, before, after, final = requests
fresh = json.dumps(after)
user_text = json.dumps([m["content"] for m in after if m["role"] == "user"])
facts.update(
    event_order=[e.kind for e in events[index : events.index(second) + 1]],
    after_roles=[m["role"] for m in after],
    target=target.name,
    ordered=(
        isinstance(pending, MessageEvent)
        and pending.source == "user"
        and pending.llm_message.content[0].text == follow_up
        and isinstance(observation, ObservationEvent)
        and observation.action_id == action.id
        and not observation.observation.is_error
        and events.index(observation) < events.index(reset) < events.index(second)
        and pending.id not in reset.forgotten_event_ids
        and pending.id in view_ids
    ),
    before_pair=paired_read(before, first, seed, handoff),
    after_pair=paired_read(final, second, target, answer),
    discarded=(
        {first.id, action.id, observation.id} <= reset.forgotten_event_ids
        and "old line for context" in json.dumps(before)
        and "old line for context" not in fresh
        and "seed.txt" not in fresh
        and first.tool_call_id not in fresh
        and action.tool_call_id not in fresh
    ),
    system_first=after[0]["role"] == "system",
    exact_handoff=(
        action.action.message_to_future_self == handoff
        and fresh.count(handoff) == 1
        and 0 <= user_text.find(handoff) < user_text.find(follow_up)
    ),
    pending_copies=fresh.count(follow_up),
    answered=answer not in fresh
    and any(
        isinstance(e, MessageEvent)
        and e.source == "agent"
        and answer in e.llm_message.content[0].text
        for e in events[events.index(second) + 1 :]
    ),
    replay_matches=[e.id for e in View.from_events(events).events] == view_ids,
)
if not scripted:
    facts["deepseek"] = all("deepseek" in name.lower() for name in models)
    facts["provider_calls_match"] = provider_calls == [
        [(a.tool_call_id, a.tool_name)] for a in actions
    ] + [[]]
    facts["shrank"] = prompt_tokens[2] < prompt_tokens[1]
emit(facts)
