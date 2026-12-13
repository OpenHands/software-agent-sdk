"""Agent-controlled context reset (AgentResetCondenser) in real conversations.

Usage: agent_reset.py MODE

  scripted  a scripted agent saves a note with the terminal, gets a context
            warning, calls condense with a message to its future self and
            reads the note back; the conversation is then reopened from disk.
            Also: condense alongside another call, host condense() with and
            without the emergency summarizer, and a context-window error
            recovered by the emergency summarizer.
  live      the run's real model works through a numbered list of files,
            gets context warnings, saves notes and condenses when it chooses,
            then finishes the list from its notes.

Prints facts only; the recipe's checks judge them.
"""

import sys

from recorder import CALLS, recording_llm, text
from sdk_verify import emit, make_llm, run_paths

from openhands.sdk import Agent, Conversation, Tool
from openhands.sdk.context.condenser import (
    AgentResetCondenser,
    LLMSummarizingCondenser,
)
from openhands.sdk.context.condenser.agent_reset_condenser import (
    AGENT_RESET_NOTICE,
    HARD_RESET_NOTICE,
)
from openhands.sdk.context.view import View
from openhands.sdk.event import (
    Condensation,
    ContextWarningEvent,
    ObservationEvent,
)
from openhands.tools.terminal import TerminalTool


mode = sys.argv[1]
paths = run_paths()
out: dict = {}


def conversation_for(agent, **kwargs):
    return Conversation(
        agent=agent,
        workspace=str(paths["workspace"]),
        persistence_dir=str(paths["conversations"]),
        visualizer=None,
        **kwargs,
    )


def run(conversation, message):
    try:
        conversation.send_message(message)
        conversation.run()
    except Exception as exc:
        print(f"run raised {type(exc).__name__}: {str(exc)[:800]}", file=sys.stderr)
        return type(exc).__name__
    return None


def request_text(call) -> str:
    return "\n".join(text(m) for m in call["messages"] if m.role != "system")


def condensations(conversation):
    return [e for e in conversation.state.events if isinstance(e, Condensation)]


def agent_resets(conversation):
    return [
        c
        for c in condensations(conversation)
        if (c.summary or "").startswith(AGENT_RESET_NOTICE)
    ]


if mode == "scripted":
    note = "PELICAN: step 1 done, next run step 2"
    script = [
        {"tool": "terminal", "args": {"command": f"echo '{note}' > NOTES.md"}},
        {"text": "Saved my notes."},
        {"tool": "condense", "args": {"message_to_future_self": "Read NOTES.md."}},
        {"tool": "terminal", "args": {"command": "cat NOTES.md"}},
        {"finish": "Back on track from my notes."},
    ]
    llm = recording_llm(script, usage_id="agent", max_input_tokens=100_000)
    agent = Agent(
        llm=llm,
        tools=[Tool(name=TerminalTool.name)],
        condenser=AgentResetCondenser(warning_thresholds=(0.0001, 0.9)),
    )
    conversation = conversation_for(agent)
    run(conversation, "Do step 1 and keep notes in NOTES.md.")
    out["tools_offered"] = sorted(CALLS[0]["tools"])
    first_warning = [
        e for e in conversation.state.events if isinstance(e, ContextWarningEvent)
    ]
    out["warnings_first_run"] = len(first_warning)
    out["warning_reached_model"] = "Context warning" in request_text(CALLS[0])
    out["error"] = run(conversation, "Condense now, then carry on.")
    out["status"] = conversation.state.execution_status.value
    resets = agent_resets(conversation)
    out["agent_resets"] = len(resets)
    after = request_text(CALLS[3])
    out["after_has_old_task"] = "Do step 1" in after
    out["after_has_old_answer"] = "Saved my notes." in after
    out["after_has_message"] = "Message from your past self:\nRead NOTES.md." in after
    out["after_has_request"] = "Condense now, then carry on." in after
    out["after_first_role"] = CALLS[3]["messages"][0].role
    out["after_roles"] = [m.role for m in CALLS[3]["messages"]]
    out["warnings_total"] = len(
        [e for e in conversation.state.events if isinstance(e, ContextWarningEvent)]
    )
    read_back = [
        e
        for e in conversation.state.events
        if isinstance(e, ObservationEvent) and e.tool_name == "terminal"
    ][-1]
    out["note_read_back"] = note in str(read_back.observation)
    cid = conversation.id
    live_view = [e.id for e in conversation.state.view.events]
    conversation.close()

    reopened = Conversation(
        agent=Agent(
            llm=make_llm([], usage_id="agent"),
            tools=[Tool(name=TerminalTool.name)],
            condenser=AgentResetCondenser(warning_thresholds=(0.0001, 0.9)),
        ),
        workspace=str(paths["workspace"]),
        persistence_dir=str(paths["conversations"]),
        conversation_id=cid,
        visualizer=None,
    )
    out["resume_same_view"] = [
        e.id for e in reopened.state.view.events
    ] == live_view and [
        e.id for e in View.from_events(list(reopened.state.events)).events
    ] == live_view
    reopened.close()

    # condense next to another call clears nothing
    agent = Agent(
        llm=make_llm(
            [
                {
                    "tools": [
                        {"tool": "terminal", "args": {"command": "echo x"}},
                        {"tool": "condense", "args": {}},
                    ]
                },
                {"text": "ok"},
            ]
        ),
        tools=[Tool(name=TerminalTool.name)],
        condenser=AgentResetCondenser(),
    )
    conversation = conversation_for(agent)
    run(conversation, "go")
    out["mixed_condensations"] = len(condensations(conversation))
    out["mixed_condense_is_error"] = next(
        e.observation.is_error
        for e in conversation.state.events
        if isinstance(e, ObservationEvent) and e.tool_name == "condense"
    )
    conversation.close()

    # host condense(): unsupported without a fallback, emergency summary with one
    agent = Agent(
        llm=make_llm([{"text": "hello"}]),
        tools=[],
        condenser=AgentResetCondenser(),
    )
    conversation = conversation_for(agent)
    run(conversation, "hi")
    try:
        conversation.condense()
        out["host_condense_without_fallback"] = "ok"
    except ValueError:
        out["host_condense_without_fallback"] = "ValueError"
    conversation.close()

    summarizer = LLMSummarizingCondenser(
        llm=make_llm([{"text": "SUMMARY"}], usage_id="condenser")
    )
    agent = Agent(
        llm=make_llm([{"text": "hello"}]),
        tools=[],
        condenser=AgentResetCondenser(hard_condenser=summarizer),
    )
    conversation = conversation_for(agent)
    run(conversation, "hi")
    conversation.condense()
    conds = condensations(conversation)
    out["host_condense_with_fallback"] = len(conds)
    out["host_summary_has_notice"] = bool(conds) and (
        conds[-1].summary or ""
    ).startswith(HARD_RESET_NOTICE)
    conversation.close()

    # a context-window error is recovered by the emergency summarizer, keeping
    # the unanswered user message verbatim
    summarizer = LLMSummarizingCondenser(
        llm=make_llm([{"text": "SUMMARY-OLD"}], usage_id="condenser")
    )
    CALLS.clear()
    llm = recording_llm(
        [
            {"text": "first answer"},
            {"error": "LLMContextWindowExceedError"},
            {"text": "recovered"},
        ],
        usage_id="agent",
    )
    agent = Agent(
        llm=llm, tools=[], condenser=AgentResetCondenser(hard_condenser=summarizer)
    )
    conversation = conversation_for(agent)
    run(conversation, "first question")
    out["overflow_error"] = run(conversation, "second question")
    last = request_text(CALLS[-1])
    out["overflow_status"] = conversation.state.execution_status.value
    out["overflow_summary_sent"] = "SUMMARY-OLD" in last and HARD_RESET_NOTICE in last
    out["overflow_old_answer_sent"] = "first answer" in last
    out["overflow_pending_last"] = last.rstrip().endswith("second question")
    conversation.close()

elif mode == "live":
    llm = make_llm(max_input_tokens=16_384)
    agent = Agent(
        llm=llm,
        tools=[Tool(name=TerminalTool.name)],
        condenser=AgentResetCondenser(
            warning_thresholds=(0.6, 0.75, 0.9),
            hard_condenser=LLMSummarizingCondenser(llm=make_llm(usage_id="condenser")),
        ),
    )
    conversation = conversation_for(agent, max_iteration_per_run=80)
    out["error"] = run(
        conversation,
        "Work through items 1 to 12, one terminal call per item. For item N run "
        "`seq 1 60 | sed 's/^/item N line /'` (with N replaced) and read its full "
        "output (no head, tail or other filtering), then write the last line of "
        "that output into the file done/N.txt in a separate call. "
        "Keep progress notes in NOTES.md as you go. You will get context "
        "warnings: when you do, update NOTES.md and call the condense tool with "
        "a message to your future self, then carry on from your notes. When all "
        "12 files exist, reply with the word finished.",
    )
    out["status"] = conversation.state.execution_status.value
    out["warnings"] = len(
        [e for e in conversation.state.events if isinstance(e, ContextWarningEvent)]
    )
    resets = agent_resets(conversation)
    out["agent_resets"] = len(resets)
    out["emergency_resets"] = len(
        [
            c
            for c in condensations(conversation)
            if (c.summary or "").startswith(HARD_RESET_NOTICE)
        ]
    )
    out["message_to_future_self"] = bool(resets) and (
        "Message from your past self:" in (resets[0].summary or "")
    )
    done = paths["workspace"] / "done"
    out["files_done"] = (
        sorted(int(p.stem) for p in done.glob("*.txt") if p.stem.isdigit())
        if done.exists()
        else []
    )
    out["notes_exist"] = (paths["workspace"] / "NOTES.md").exists()
    out["view_events_after"] = len(conversation.state.view.events)
    out["events_total"] = len(conversation.state.events)
    conversation.close()

else:
    raise SystemExit(f"unknown mode {mode}")

emit(out)
