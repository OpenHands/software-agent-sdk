"""Token condensation right after a new, long user message.

Usage: new_user_message.py

A conversation with no tools and `LLMSummarizingCondenser(max_size=100,
keep_first=2)` has a short first task and three answered turns with long
agent replies. Then a long new user message, with a head and a tail marker,
is sent and `run()` is called. `max_tokens` is set from the token counts of
the same scripted conversation (measured first without a condenser, the way
the condenser counts them) so that the history alone fits, the history plus
the new message does not, and the protected prefix (system prompt and first
task) plus the new message is over half of `max_tokens`. The program reports
the token counts, the `Condensation` recorded after the new message (whether
it forgot that message, its `summary_offset`), whether the new message is in
the view afterwards, whether its markers reached the next agent LLM request
and the summary request, and how the run ended. Scripted: no model call is
made.
"""

from recorder import calls, recording_llm, text
from sdk_verify import emit, run_paths

from openhands.sdk import Agent, Conversation
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from openhands.sdk.context.condenser.utils import get_total_token_count
from openhands.sdk.event import Condensation, MessageEvent


paths = run_paths()
FIRST = "INITIAL-TASK: keep the release notes tidy."
TURNS = [f"Turn {i}: what changed in module {i}?" for i in range(3)]
REPLIES = [
    f"Module {i} changed. " + "The parser was refactored. " * 150 for i in range(3)
]
NEW = (
    "NEW-REQUEST-HEAD: please also update the changelog. "
    + "Check every entry against the commits. " * 300
    + "NEW-REQUEST-TAIL."
)
HEAD, TAIL = "NEW-REQUEST-HEAD", "NEW-REQUEST-TAIL"


def build(usage_id: str, condenser=None):
    llm = recording_llm(
        [{"text": r} for r in REPLIES] + [{"text": "Changelog updated."}],
        usage_id=usage_id,
    )
    conversation = Conversation(
        agent=Agent(llm=llm, condenser=condenser, tools=[]),
        workspace=str(paths["workspace"]),
        persistence_dir=str(paths["conversations"]),
        max_iteration_per_run=6,
        visualizer=None,
    )
    conversation.send_message(FIRST)
    for turn in TURNS:
        conversation.send_message(turn)
        conversation.run()
    return llm, conversation


# Measure the same conversation without a condenser.
probe_llm, probe = build("probe")
prefix_tokens = get_total_token_count(probe.state.view.events[:2], probe_llm)
history_tokens = get_total_token_count(probe.state.view.events, probe_llm)
probe.send_message(NEW)
total_tokens = get_total_token_count(probe.state.view.events, probe_llm)
probe.close()
new_tokens = total_tokens - history_tokens
max_tokens = (history_tokens + total_tokens) // 2

summarizer = recording_llm(
    [{"text": "SUMMARY-N: the agent described modules 0-2."}] * 4,
    usage_id="condenser",
)
condenser = LLMSummarizingCondenser(
    llm=summarizer, max_size=100, max_tokens=max_tokens, keep_first=2
)
agent_llm, conversation = build("agent", condenser)
condensations_before = sum(
    isinstance(e, Condensation) for e in conversation.state.events
)
agent_calls_before = len(calls("agent"))
summary_calls_before = len(calls("condenser"))
conversation.send_message(NEW)
run_error = None
try:
    conversation.run()
except Exception as error:  # noqa: BLE001 - reported, not judged here
    run_error = f"{type(error).__name__}: {error}"[:300]

events = list(conversation.state.events)
new_message = [e for e in events if isinstance(e, MessageEvent) and e.source == "user"][
    -1
]
condensations = [e for e in events if isinstance(e, Condensation)][
    condensations_before:
]
agent_after = calls("agent")[agent_calls_before:]
summary_after = calls("condenser")[summary_calls_before:]


def has(call, marker: str) -> bool:
    return any(marker in text(m) for m in call["messages"])


next_request = agent_after[0] if agent_after else None
emit(
    {
        "prefix_tokens": prefix_tokens,
        "history_tokens": history_tokens,
        "new_message_tokens": new_tokens,
        "max_tokens": max_tokens,
        "prefix_plus_new_over_half": prefix_tokens + new_tokens > max_tokens // 2,
        "condensations_before_new_message": condensations_before,
        "condensations": len(condensations),
        "summary_offsets": [c.summary_offset for c in condensations],
        "forgets_new_message": any(
            new_message.id in c.forgotten_event_ids for c in condensations
        ),
        "new_message_in_view": any(
            e.id == new_message.id for e in conversation.state.view.events
        ),
        "agent_calls_after": len(agent_after),
        "next_request_has_head": bool(next_request and has(next_request, HEAD)),
        "next_request_has_tail": bool(next_request and has(next_request, TAIL)),
        "summary_calls_after": len(summary_after),
        "summary_input_has_head": any(has(c, HEAD) for c in summary_after),
        "summary_input_has_tail": any(has(c, TAIL) for c in summary_after),
        "run_error": run_error,
        "execution_status": conversation.state.execution_status.value,
    }
)
conversation.close()
