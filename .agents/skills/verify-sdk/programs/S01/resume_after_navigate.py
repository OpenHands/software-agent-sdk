"""Resume a tool call left without a result by navigating back to it.

Usage: resume_after_navigate.py sync|async

The scripted agent calls `think` (call `c1`) and then answers. The program
navigates back to the first user message and takes another branch, then
navigates to the `think` call itself, whose result is not on the active branch
any more, sends a message and runs (`run()` or `arun()`). The agent runs the
pending call first; the program reports the tool calls and tool results the
next LLM request carries.
"""

import asyncio
import sys
from typing import Any

from pydantic import PrivateAttr
from sdk_verify import emit, run_paths

from openhands.sdk import Agent, Conversation
from openhands.sdk.event import ActionEvent, ObservationEvent
from openhands.sdk.llm import Message, MessageToolCall, TextContent
from openhands.sdk.testing import TestLLM


class Recording(TestLLM):
    _requests: list[list[Message]] = PrivateAttr(default_factory=list)

    def completion(self, messages: list[Message], *args: Any, **kwargs: Any):
        self._requests.append(list(messages))
        return super().completion(messages, *args, **kwargs)


def think(call_id: str) -> Message:
    return Message(
        role="assistant",
        content=[TextContent(text="")],
        tool_calls=[
            MessageToolCall(
                id=call_id,
                name="think",
                arguments='{"thought": "x"}',
                origin="completion",
            )
        ],
    )


def say(text: str) -> Message:
    return Message(role="assistant", content=[TextContent(text=text)])


mode = sys.argv[1] if len(sys.argv) > 1 else "sync"
llm = Recording.from_messages([think("c1"), say("first"), say("alt"), say("ok")])
conversation = Conversation(
    agent=Agent(llm=llm, tools=[], include_default_tools=["FinishTool", "ThinkTool"]),
    workspace=str(run_paths()["workspace"]),
    visualizer=None,
)
conversation.send_message("root")
root = conversation.state.events[-1]
conversation.run()
call = next(e for e in conversation.state.events if isinstance(e, ActionEvent))
conversation.navigate_to(root.id)
conversation.send_message("alternative")
conversation.run()
conversation.navigate_to(call.id)
conversation.send_message("resume")
if mode == "async":
    asyncio.run(conversation.arun())
else:
    conversation.run()

last = llm._requests[-1]
with conversation.state:
    branch = conversation.state.active_branch()
emit(
    {
        "mode": mode,
        "status": conversation.state.execution_status.value,
        "requests": len(llm._requests),
        "results_for_c1_in_log": sum(
            1
            for e in conversation.state.events
            if isinstance(e, ObservationEvent) and e.tool_call_id == "c1"
        ),
        "active_branch_has_c1_result": any(
            isinstance(e, ObservationEvent) and e.tool_call_id == "c1" for e in branch
        ),
        "last_request_roles": [m.role for m in last],
        "last_request_calls": [c.id for m in last for c in (m.tool_calls or [])],
        "last_request_results": [m.tool_call_id for m in last if m.role == "tool"],
    }
)
conversation.close()
