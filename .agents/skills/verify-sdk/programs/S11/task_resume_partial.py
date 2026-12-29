"""What a resumed task reports when it stops at its iteration limit.

`pager` is a programmatic sub-agent with `max_iteration_per_run=1`. The
parent's script:
  1. task(pager)                   -> pager finishes with "ARCHIVE_ALPHA"
  2. task(pager, resume=task_1)    -> pager writes page1, then hits the limit
                                      without a summary of its own
  3. task(pager)                   -> the same request on a fresh task: writes
                                      page1-fresh, hits the limit
  4. finish
The program reports each task observation and whether the two stopped runs
mention the previous turn's answer.
"""

from s11_helpers import scripted, task_observations
from sdk_verify import emit, run_paths

from openhands.sdk import Agent, Conversation, Tool
from openhands.sdk.subagent import AgentDefinition, register_agent
from openhands.tools.task import TaskToolSet
from openhands.tools.terminal import TerminalTool


paths = run_paths()
workspace = paths["workspace"]
request = "Write page1, check it and write page2. Report progress."
pager_scripts = [
    [{"finish": "ARCHIVE_ALPHA"}],
    [{"tool": "terminal", "args": {"command": "echo CURRENT > page1"}}],
    [{"tool": "terminal", "args": {"command": "echo CURRENT > page1-fresh"}}],
]


def make_pager(_llm):
    return Agent(
        llm=scripted(pager_scripts.pop(0), usage_id="pager"),
        tools=[Tool(name=TerminalTool.name)],
    )


register_agent(
    "pager",
    make_pager,
    AgentDefinition(name="pager", description="Writes pages.", max_iteration_per_run=1),
)
parent_llm = scripted(
    [
        {
            "tool": "task",
            "args": {"prompt": "Return the receipt.", "subagent_type": "pager"},
        },
        {
            "tool": "task",
            "args": {
                "prompt": request,
                "subagent_type": "pager",
                "resume": "task_00000001",
            },
        },
        {"tool": "task", "args": {"prompt": request, "subagent_type": "pager"}},
        {"finish": "done"},
    ],
    usage_id="parent",
)
conversation = Conversation(
    agent=Agent(llm=parent_llm, tools=[Tool(name=TaskToolSet.name)]),
    workspace=str(workspace),
    persistence_dir=str(paths["conversations"]),
    max_iteration_per_run=30,
    visualizer=None,
)
conversation.send_message("Delegate the pages.")
conversation.run()
status = conversation.state.execution_status.value
observations = task_observations(conversation.state.events)
conversation.close()


def at(i):
    return observations[i] if len(observations) > i else {}


emit(
    {
        "ok": True,
        "execution_status": status,
        "observations": observations,
        "first": at(0),
        "resumed": at(1),
        "fresh": at(2),
        "page1_written": (workspace / "page1").exists(),
        "page2_written": (workspace / "page2").exists(),
        "resumed_mentions_previous_answer": "ARCHIVE_ALPHA" in at(1).get("text", ""),
        "fresh_mentions_previous_answer": "ARCHIVE_ALPHA" in at(2).get("text", ""),
        "resumed_has_partial_section": "Partial result" in at(1).get("text", ""),
    }
)
