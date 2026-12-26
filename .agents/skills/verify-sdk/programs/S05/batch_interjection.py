"""A user message sent from a callback while a parallel tool batch runs.

Usage: batch_interjection.py

The scripted agent's first response asks for two `think` calls at once. A
callback sends a user message when it sees the first call's `ActionEvent`
(between the calls) and another when it sees the first `ObservationEvent`
(between the results), so both land inside the batch in the event log. The
program reports the order the log keeps and the messages of the next LLM
request: the assistant turn with both calls, then both tool results, then the
user's words.
"""

from typing import Any

from pydantic import PrivateAttr
from sdk_verify import emit, run_paths, script_messages

from openhands.sdk import Agent, Conversation
from openhands.sdk.event import ActionEvent, MessageEvent, ObservationEvent
from openhands.sdk.llm import Message
from openhands.sdk.testing import TestLLM


class Recording(TestLLM):
    _requests: list[list[Message]] = PrivateAttr(default_factory=list)

    def completion(self, messages: list[Message], *args: Any, **kwargs: Any):
        self._requests.append(list(messages))
        return super().completion(messages, *args, **kwargs)


script = [
    {
        "tools": [
            {"tool": "think", "args": {"thought": "first"}},
            {"tool": "think", "args": {"thought": "second"}},
        ]
    },
    {"finish": "done"},
]
llm = Recording.from_messages(script_messages(script), usage_id="agent")
paths = run_paths()
sent: list[str] = []
conversation: Any = None


def interject(event: Any) -> None:
    if isinstance(event, ActionEvent) and "between calls" not in sent:
        sent.append("between calls")
        conversation.send_message("between calls")
    elif isinstance(event, ObservationEvent) and "between results" not in sent:
        sent.append("between results")
        conversation.send_message("between results")


conversation = Conversation(
    agent=Agent(llm=llm, tools=[], include_default_tools=["FinishTool", "ThinkTool"]),
    workspace=str(paths["workspace"]),
    callbacks=[interject],
    visualizer=None,
)
conversation.send_message("start")
conversation.run()

log = []
for event in conversation.state.events:
    if isinstance(event, ActionEvent):
        log.append(f"action:{event.tool_call_id}")
    elif isinstance(event, ObservationEvent):
        log.append(f"result:{event.tool_call_id}")
    elif isinstance(event, MessageEvent) and event.source == "user":
        log.append("user:" + "".join(c.text for c in event.llm_message.content))

second = llm._requests[1] if len(llm._requests) > 1 else []
roles = [m.role for m in second]
first_assistant = roles.index("assistant") if "assistant" in roles else -1
after = second[first_assistant:] if first_assistant >= 0 else []
emit(
    {
        "status": conversation.state.execution_status.value,
        "requests": len(llm._requests),
        "log": log,
        "request_roles": roles,
        "after_batch_roles": [m.role for m in after],
        "batch_calls": [c.id for c in (after[0].tool_calls or [])] if after else [],
        "tool_results": [m.tool_call_id for m in after if m.role == "tool"],
        "last_user_texts": [
            c.text for c in (after[-1].content if after else []) if hasattr(c, "text")
        ],
    }
)
conversation.close()
