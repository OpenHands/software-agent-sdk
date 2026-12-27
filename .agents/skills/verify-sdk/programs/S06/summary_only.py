"""Token pressure when only a previous summary is left to forget.

Usage: summary_only.py

A long first user message and a `max_tokens` set 300 tokens above the
protected prefix (the system prompt plus that message), so the prefix fits
but the prefix plus a summary does not. The agent makes one `think` call with
a large thought, then answers; every summary is long. The run is capped at 12
iterations. The program reports the run's status, how often each model was
called, and every `Condensation` recorded (its `summary_offset`, whether it
forgot the first user message or the system prompt, and whether it holds a
summary). Scripted: no model call is made.
"""

from sdk_verify import emit, make_llm, run_paths

from openhands.sdk import Agent, Conversation
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from openhands.sdk.context.condenser.utils import get_total_token_count
from openhands.sdk.event import Condensation, MessageEvent, SystemPromptEvent


paths = run_paths()
task = "Please tidy the release notes. " * 120
summary = "The agent planned the work. " * 90

# Measure the protected prefix the way the condenser counts it.
probe_llm = make_llm(script=[])
probe = Conversation(
    agent=Agent(llm=probe_llm, tools=[]),
    workspace=str(paths["workspace"]),
    persistence_dir=str(paths["conversations"]),
    visualizer=None,
)
probe.send_message(task)
prefix_tokens = get_total_token_count(probe.state.view.events, probe_llm)
probe.close()

agent_llm = make_llm(
    script=[
        {
            "text": "Planning.",
            "tool": "think",
            "args": {"thought": "Read the notes. " * 200},
        },
        {"text": "Done."},
    ]
)
summarizer = make_llm(script=[{"text": summary}] * 12, usage_id="condenser")
condenser = LLMSummarizingCondenser(
    llm=summarizer, max_size=100, max_tokens=prefix_tokens + 300, keep_first=2
)
conversation = Conversation(
    agent=Agent(llm=agent_llm, condenser=condenser, tools=[]),
    workspace=str(paths["workspace"]),
    persistence_dir=str(paths["conversations"]),
    max_iteration_per_run=12,
    visualizer=None,
)
conversation.send_message(task)
run_error = None
try:
    conversation.run()
except Exception as error:  # noqa: BLE001 - reported, not judged here
    run_error = f"{type(error).__name__}: {error}"[:300]

events = list(conversation.state.events)
first_user = next(
    e for e in events if isinstance(e, MessageEvent) and e.source == "user"
)
system_prompt = next(e for e in events if isinstance(e, SystemPromptEvent))
condensations = [
    {
        "summary_offset": e.summary_offset,
        "has_summary": bool(e.summary),
        "forgets_first_user_message": first_user.id in e.forgotten_event_ids,
        "forgets_system_prompt": system_prompt.id in e.forgotten_event_ids,
        "forgotten": len(e.forgotten_event_ids),
    }
    for e in events
    if isinstance(e, Condensation)
]
emit(
    {
        "prefix_tokens": prefix_tokens,
        "run_error": run_error,
        "execution_status": conversation.state.execution_status.value,
        "agent_calls": agent_llm.call_count,
        "summarizer_calls": summarizer.call_count,
        "condensations": condensations,
        "view_events": len(conversation.state.view.events),
    }
)
conversation.close()
