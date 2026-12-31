"""conversation.condense() on a short view under keep_first=4.

Usage: short_request.py

A conversation whose agent has `LLMSummarizingCondenser(max_size=240,
keep_first=4)` (the default condenser's sizes) and no tools is driven with
scripted turns until its view holds N events (system prompt, then user and
agent messages; the last user message is sent without a run when N is even),
then `conversation.condense()` is called. The main scenario is N=8; the same
is repeated for N from 6 to 10. The program reports the recorded
`Condensation` (its `summary_offset`, how many events it forgot, whether it
forgot the first user message or any of the first `keep_first` events), the
view afterwards, and how often each model was called. Scripted: no model
call is made.
"""

from sdk_verify import emit, make_llm, run_paths

from openhands.sdk import Agent, Conversation
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from openhands.sdk.event import Condensation, MessageEvent


KEEP_FIRST = 4
paths = run_paths()


def scenario(n_events: int) -> dict:
    agent_llm = make_llm(script=[{"text": f"Reply {i}."} for i in range(n_events)])
    summarizer = make_llm(
        script=[{"text": "SUMMARY-S: short."}] * 3, usage_id="condenser"
    )
    condenser = LLMSummarizingCondenser(
        llm=summarizer, max_size=240, keep_first=KEEP_FIRST
    )
    conversation = Conversation(
        agent=Agent(llm=agent_llm, condenser=condenser, tools=[]),
        workspace=str(paths["workspace"]),
        persistence_dir=str(paths["conversations"]),
        visualizer=None,
    )
    turn = 0
    conversation.send_message(f"INITIAL-TASK-MARKER: turn {turn}.")
    while len(conversation.state.view.events) < n_events:
        if len(conversation.state.view.events) % 2 == 0:
            conversation.run()
        else:
            turn += 1
            conversation.send_message(f"User turn {turn}.")
    before = list(conversation.state.view.events)
    agent_calls_before = agent_llm.call_count

    condense_error = None
    try:
        conversation.condense()
    except Exception as error:  # noqa: BLE001 - reported, not judged here
        condense_error = f"{type(error).__name__}: {error}"[:300]

    events = list(conversation.state.events)
    first_user = next(
        e for e in events if isinstance(e, MessageEvent) and e.source == "user"
    )
    prefix_ids = [e.id for e in before[:KEEP_FIRST]]
    condensations = [e for e in events if isinstance(e, Condensation)]
    last = condensations[-1] if condensations else None
    after = list(conversation.state.view.events)
    after_ids = {e.id for e in after}
    result = {
        "view_before": len(before),
        "view_kinds_before": [type(e).__name__ for e in before],
        "condense_error": condense_error,
        "condensations": len(condensations),
        "summary_offset": last.summary_offset if last else None,
        "forgotten": len(last.forgotten_event_ids) if last else 0,
        "forgets_first_user_message": bool(
            last and first_user.id in last.forgotten_event_ids
        ),
        "prefix_forgotten": sum(
            1 for i in prefix_ids if last and i in last.forgotten_event_ids
        ),
        "prefix_kept": all(i in after_ids for i in prefix_ids),
        "first_user_in_view": first_user.id in after_ids,
        "view_after": len(after),
        "view_kinds_after": [type(e).__name__ for e in after],
        "summary": last.summary if last else None,
        "summary_calls": summarizer.call_count,
        "agent_calls_during_condense": agent_llm.call_count - agent_calls_before,
    }
    conversation.close()
    return result


main = scenario(8)
sizes = {str(n): scenario(n) for n in range(6, 11)}
emit(
    {
        **main,
        "prefix_kept_by_size": {n: r["prefix_kept"] for n, r in sizes.items()},
        "summary_offset_by_size": {n: r["summary_offset"] for n, r in sizes.items()},
    }
)
