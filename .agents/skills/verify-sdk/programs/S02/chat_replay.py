"""Chat-completions reasoning replay stays on the route that produced it.

An agent turn through a real `LLM` against a local endpoint (route A) returns
reasoning with a terminal call; the program reports what the `ActionEvent`
stored and what the next request to route A echoed, then switches the
conversation's LLM (`conversation.switch_llm`) to the same model on a second
endpoint (route B), back to A, and to A with
`capability_overrides={"send_reasoning_content": False}`, and reports what
each of those requests carried in the assistant turn.

Usage: chat_replay.py openrouter|openrouter-stream|reasoning-content

- openrouter: `openrouter/...` model; the reply carries OpenRouter-shaped
  `reasoning_details` (an encrypted block and a text block).
- openrouter-stream: the same, streamed one detail per delta.
- reasoning-content: `openai/deepseek-reasoner` (a model whose
  `send_reasoning_content` capability is on); the reply carries scalar
  `reasoning_content`.
"""

import sys

from pydantic import SecretStr
from S02.fake_provider import FakeProvider
from sdk_verify import emit, run_paths

from openhands.sdk import LLM, Agent, Conversation, Tool
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.event import ActionEvent
from openhands.tools.terminal import TerminalTool


mode = sys.argv[1]
paths = run_paths()
ECHO = {"command": "echo replay", "summary": "echo", "security_risk": "LOW"}
DETAILS = [
    {
        "type": "reasoning.encrypted",
        "data": "ENC-OR-1",
        "id": "rd-1",
        "format": "openai-responses-v1",
    },
    {"type": "reasoning.text", "text": "plan the echo", "format": "unknown"},
]

if mode == "reasoning-content":
    model = "openai/deepseek-reasoner"
    first = {"text": "Echoing.", "reasoning": "think about echo", "tool": "terminal"}
else:
    model = "openrouter/openai/gpt-oss-120b"
    first = {"text": "Echoing.", "reasoning_details": DETAILS, "tool": "terminal"}
first["args"] = ECHO
stream = mode == "openrouter-stream"


def make(url: str, **extra) -> LLM:
    return LLM(
        model=model,
        base_url=url,
        api_key=SecretStr("sk-test"),
        usage_id="agent",
        num_retries=1,
        stream=stream,
        **extra,
    )


def assistant_turn(body: dict) -> dict:
    """The replayed assistant message that made the terminal call."""
    for message in body.get("messages", []):
        if message.get("role") == "assistant" and message.get("tool_calls"):
            return message
    return {}


def replay_view(body: dict) -> dict:
    turn = assistant_turn(body)
    details = turn.get("reasoning_details")
    return {
        "found": bool(turn),
        "reasoning_details": len(details) if isinstance(details, list) else None,
        "details_data": [d.get("data") for d in details or [] if d.get("data")],
        "reasoning_content": turn.get("reasoning_content"),
    }


# A: first turn + finish; A again later twice (switch back, override off).
script_a = [first, {"finish": "done"}, {"text": "back on A"}, {"text": "off"}]
with FakeProvider(script_a) as a, FakeProvider([{"text": "on B"}]) as b:
    agent = Agent(llm=make(a.url), tools=[Tool(name=TerminalTool.name)])
    conversation = Conversation(
        agent=agent,
        workspace=str(paths["workspace"]),
        visualizer=None,
        token_callbacks=[lambda _chunk: None] if stream else None,
    )
    assert isinstance(conversation, LocalConversation)
    conversation.send_message("Echo replay, then finish.")
    conversation.run()
    same_route = replay_view(a.requests[1]["body"]) if len(a.requests) > 1 else {}

    conversation.switch_llm(make(b.url))
    conversation.send_message("Say something.")
    conversation.run()
    other_route = replay_view(b.requests[0]["body"]) if b.requests else {}

    conversation.switch_llm(make(a.url))
    conversation.send_message("Again.")
    conversation.run()
    back_on_a = replay_view(a.requests[2]["body"]) if len(a.requests) > 2 else {}

    conversation.switch_llm(
        make(a.url, capability_overrides={"send_reasoning_content": False})
    )
    conversation.send_message("Once more.")
    conversation.run()
    capability_off = replay_view(a.requests[3]["body"]) if len(a.requests) > 3 else {}

    events = list(conversation.state.events)
    status = conversation.state.execution_status.value
    conversation.close()

actions = [e for e in events if isinstance(e, ActionEvent)]
action = actions[0] if actions else None
replay = getattr(action, "chat_replay", None)  # absent before #7310
# The event as persisted (and as a client would receive it) carries it too.
dumped = action.model_dump(mode="json") if action else {}
emit(
    {
        "ok": True,
        "mode": mode,
        "execution_status": status,
        "requests_a": len(a.requests),
        "requests_b": len(b.requests),
        "action_tool": action.tool_name if action else None,
        "action_chat_replay": None
        if replay is None
        else {
            "route_len": len(replay.route),
            "reasoning_details": len(replay.reasoning_details),
            "details_data": [
                d.get("data") for d in replay.reasoning_details if d.get("data")
            ],
            "details_text": [
                d.get("text") for d in replay.reasoning_details if d.get("text")
            ],
        },
        "action_reasoning_content": action.reasoning_content if action else None,
        "dumped_has_chat_replay": bool(dumped.get("chat_replay")),
        "same_route": same_route,
        "other_route": other_route,
        "back_on_a": back_on_a,
        "capability_off": capability_off,
    }
)
