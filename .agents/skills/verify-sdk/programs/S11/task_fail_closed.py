"""Sub-agent confirmation when nothing can confirm, and the parent's security
analyzer.

1. task tool, no handler: `careful` (permission_mode: always_confirm) runs
   `touch closed-task.txt`.
2. task tool with a recording handler that rejects: the parent has
   ConfirmRisky and a recording analyzer (LOW for `task`, HIGH for anything
   else); `inheritor` (no permission_mode) runs `touch risky.txt`.

Reports which files exist, which actions the parent's analyzer was asked
about, and the handler's calls.
"""

from s11_helpers import scripted, task_observations
from sdk_verify import emit, run_paths

from openhands.sdk import Agent, Conversation, Tool
from openhands.sdk.security.analyzer import SecurityAnalyzerBase
from openhands.sdk.security.confirmation_policy import ConfirmRisky
from openhands.sdk.security.risk import SecurityRisk
from openhands.sdk.subagent import AgentDefinition, register_agent
from openhands.sdk.tool import register_tool
from openhands.tools.task import TaskToolSet
from openhands.tools.terminal import TerminalTool


ws = run_paths()["workspace"]
ANALYZED: list[dict] = []
HANDLER_CALLS: list[dict] = []


class RecordingAnalyzer(SecurityAnalyzerBase):
    def security_risk(self, action):  # type: ignore[override]
        command = getattr(action.action, "command", None)
        ANALYZED.append({"tool": action.tool_name, "command": command})
        return SecurityRisk.LOW if action.tool_name == "task" else SecurityRisk.HIGH


def reject(task_id: str, pending: list) -> bool:
    HANDLER_CALLS.append({"task_id": task_id, "tools": [a.tool_name for a in pending]})
    return False


class RejectingTaskToolSet(TaskToolSet):
    @classmethod
    def create(cls, conv_state, **params):  # type: ignore[override]
        return TaskToolSet.create(conv_state, confirmation_handler=reject, **params)


register_tool("rejecting_task_tool_set", RejectingTaskToolSet)


def toucher(name: str, file: str, permission_mode: str | None):
    register_agent(
        name,
        lambda _llm: Agent(
            llm=scripted(
                [
                    {"tool": "terminal", "args": {"command": f"touch {file}"}},
                    {"finish": f"{name} done"},
                ],
                name,
            ),
            tools=[Tool(name=TerminalTool.name)],
        ),
        AgentDefinition(
            name=name,
            description=f"Touches {file}.",
            tools=["terminal"],
            permission_mode=permission_mode,
        ),
    )


toucher("careful", "closed-task.txt", "always_confirm")
toucher("inheritor", "risky.txt", None)


def conversation_for(tool: str, script: list):
    return Conversation(
        agent=Agent(llm=scripted(script, "parent"), tools=[Tool(name=tool)]),
        workspace=str(ws),
        visualizer=None,
    )


# 1. The task tool without a handler.
plain = conversation_for(
    TaskToolSet.name,
    [
        {"tool": "task", "args": {"prompt": "touch", "subagent_type": "careful"}},
        {"finish": "delegated"},
    ],
)
plain.send_message("Delegate to careful.")
plain.run()
task_obs = task_observations(plain.state.events)
plain.close()

# 2. The parent's ConfirmRisky and analyzer; a handler that rejects.
risky = conversation_for(
    "rejecting_task_tool_set",
    [
        {"tool": "task", "args": {"prompt": "touch", "subagent_type": "inheritor"}},
        {"finish": "delegated"},
    ],
)
risky.set_security_analyzer(RecordingAnalyzer())
risky.set_confirmation_policy(ConfirmRisky())
risky.send_message("Delegate to inheritor.")
risky.run()
risky_status = risky.state.execution_status.value
risky.close()

emit(
    {
        "ok": True,
        "task_file": (ws / "closed-task.txt").exists(),
        "task_observations": task_obs,
        "risky_status": risky_status,
        "analyzed_tools": [a["tool"] for a in ANALYZED],
        "sub_action_analyzed": any(a["tool"] == "terminal" for a in ANALYZED),
        "handler_calls": HANDLER_CALLS,
        "risky_file": (ws / "risky.txt").exists(),
    }
)
