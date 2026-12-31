"""Condensation runs in the conversation's run loop, not in Agent.step().

modes:
  size      a view past the condenser's max_size: a direct agent.step() sends
            it whole (no Condensation); conversation.run() condenses first
  overflow  the agent LLM raises LLMContextWindowExceedError: a direct
            agent.step()/astep() raises it (no CondensationRequest);
            conversation.run() turns it into a request and finishes
"""

import asyncio
import sys

from S06.recorder import CALLS, recording_llm
from sdk_verify import emit, make_llm, run_paths, script_messages

from openhands.sdk import Agent, Conversation
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from openhands.sdk.event import Condensation, CondensationRequest, MessageEvent
from openhands.sdk.llm.exceptions import LLMContextWindowExceedError
from openhands.sdk.testing import TestLLM


mode = sys.argv[1]
WORKSPACE = str(run_paths()["workspace"])
out: dict = {"ok": True, "mode": mode}


def count(conversation, kind) -> int:
    return sum(isinstance(e, kind) for e in conversation.state.events)


def notes_sent(call) -> int:
    text = " ".join(
        c.text for m in call["messages"] for c in m.content if hasattr(c, "text")
    )
    return sum(f"note {i}" in text for i in range(8))


def summarizer():
    return make_llm([{"text": "Summary of earlier work."}] * 4, usage_id="condenser")


if mode == "size":
    llm = recording_llm([{"text": "direct reply"}, {"finish": "done"}])
    agent = Agent(
        llm=llm,
        tools=[],
        condenser=LLMSummarizingCondenser(llm=summarizer(), max_size=6, keep_first=1),
    )
    conversation = Conversation(agent=agent, workspace=WORKSPACE, visualizer=None)
    for i in range(8):
        conversation.send_message(f"note {i}")
    out["view_len_before"] = len(conversation.state.view)
    out["agent_view_is_state_view"] = conversation.agent_view is conversation.state.view
    emitted: list = []
    with conversation.state:
        agent.step(conversation, on_event=emitted.append)
    out["direct_emitted"] = [type(e).__name__ for e in emitted]
    out["direct_llm_calls"] = len(CALLS)
    out["direct_notes_sent"] = notes_sent(CALLS[0]) if CALLS else 0
    out["direct_condensations"] = count(conversation, Condensation)
    conversation.send_message("one more")
    conversation.run()
    out["run_condensations"] = count(conversation, Condensation)
    out["run_status"] = conversation.state.execution_status.value
    out["run_notes_sent"] = notes_sent(CALLS[-1])
    out["run_summary_sent"] = "Summary of earlier work." in str(CALLS[-1]["messages"])
    conversation.close()

elif mode == "overflow":

    def overflow_agent():
        llm = TestLLM.from_messages(
            [LLMContextWindowExceedError("context too long")]
            + script_messages([{"finish": "fits now"}]),
            usage_id="agent",
        )
        return Agent(
            llm=llm,
            tools=[],
            condenser=LLMSummarizingCondenser(
                llm=summarizer(), max_size=40, keep_first=1
            ),
        )

    for label, use_async in (("step", False), ("astep", True)):
        agent = overflow_agent()
        conversation = Conversation(agent=agent, workspace=WORKSPACE, visualizer=None)
        conversation.send_message("Long task.")
        emitted: list = []
        try:
            with conversation.state:
                if use_async:
                    asyncio.run(agent.astep(conversation, on_event=emitted.append))
                else:
                    agent.step(conversation, on_event=emitted.append)
            raised = None
        except Exception as exc:  # report, the recipe judges
            raised = type(exc).__name__
        out[f"{label}_raised"] = raised
        out[f"{label}_emitted"] = [type(e).__name__ for e in emitted]
        out[f"{label}_requests"] = count(conversation, CondensationRequest)
        conversation.close()

    agent = overflow_agent()
    conversation = Conversation(agent=agent, workspace=WORKSPACE, visualizer=None)
    conversation.send_message("Long task.")
    conversation.run()
    out["run_status"] = conversation.state.execution_status.value
    out["run_requests"] = count(conversation, CondensationRequest)
    out["run_condensations"] = count(conversation, Condensation)
    out["run_finish_messages"] = count(conversation, MessageEvent)
    conversation.close()

emit(out)
