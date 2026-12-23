"""Resume a persisted conversation after its custom tool's module is gone.

Usage: tool_module_gone.py [VARIANT]

The program writes a module `qa_gone_tools` (a custom `qa_echo` tool,
registered at import) into the run, then, in a child process with that module
importable, starts a persisted conversation whose scripted agent calls
`qa_echo` and finishes. It deletes the module and resumes the conversation in
a second child process that cannot import it, the way a program restarted
without the tool's package does. VARIANT says which agent the resumed program
passes:

  keep   Agent(tools=[Tool(name="qa_echo")]): the stored agent's tool list.
  drop   Agent(tools=[]): the program leaves the tool out.
  replace  Agent(tools=[Tool(name="qa_echo")]) after the program imports
         its own `qa_echo` (a different class, `QaEchoStandInTool`, in a
         module `qa_standin_tools`), as a program does when the old package
         is gone.

The resumed child reports whether the conversation loaded, its first event
(the stored SystemPromptEvent) and the tools it lists, the warnings logged,
and whether a new message runs to `finished`.
"""

import json
import logging
import os
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

from sdk_verify import emit, make_llm, run_paths


MODULE = '''
from collections.abc import Sequence

from pydantic import Field

from openhands.sdk import Action, Observation, TextContent, ToolDefinition
from openhands.sdk.tool import ToolExecutor, register_tool


class QaEchoAction(Action):
    text: str = Field(description="Text to echo")


class QaEchoObservation(Observation):
    pass


class QaEchoExecutor(ToolExecutor[QaEchoAction, QaEchoObservation]):
    def __call__(self, action, conversation=None):
        return QaEchoObservation.from_text(text="echo: " + action.text)


class QaEchoTool(ToolDefinition[QaEchoAction, QaEchoObservation]):
    """Echoes its input."""

    @classmethod
    def create(cls, conv_state, **params) -> Sequence["QaEchoTool"]:
        return [
            cls(
                description="Echo text back.",
                action_type=QaEchoAction,
                observation_type=QaEchoObservation,
                executor=QaEchoExecutor(),
            )
        ]


register_tool("qa_echo", QaEchoTool)
'''


def child(phase: str, variant: str, cid: str) -> None:
    from openhands.sdk import Agent, Conversation, Tool
    from openhands.sdk.event import ActionEvent, ObservationEvent, SystemPromptEvent

    paths = run_paths()
    warnings: list[str] = []

    class Grab(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if record.levelno >= logging.WARNING:
                warnings.append(record.getMessage())

    logging.getLogger("openhands").addHandler(Grab())
    out: dict = {"phase": phase}
    if phase == "start":
        import qa_gone_tools  # noqa: F401  registers qa_echo

        script = [
            {"tool": "qa_echo", "args": {"text": "hello"}},
            {"finish": "first done"},
        ]
        tools = [Tool(name="qa_echo")]
    else:
        script = [{"finish": "second done"}]
        tools = [] if variant == "drop" else [Tool(name="qa_echo")]
        if variant == "replace":
            import qa_standin_tools  # noqa: F401  registers its own qa_echo
    try:
        conversation = Conversation(
            agent=Agent(llm=make_llm(script), tools=tools),
            workspace=str(paths["workspace"]),
            persistence_dir=str(paths["conversations"]),
            conversation_id=uuid.UUID(cid),
            visualizer=None,
            delete_on_close=False,
        )
    except Exception as exc:  # noqa: BLE001
        out["load_error"] = f"{type(exc).__name__}: {exc}"[:300]
        out["warnings"] = warnings
        emit(out)
        return
    events = list(conversation.state.events)
    first = events[0] if events else None
    out["events"] = len(events)
    out["first_kind"] = type(first).__name__ if first else None
    out["first_id"] = getattr(first, "id", None)
    if isinstance(first, SystemPromptEvent):
        out["prompt_tools"] = [t.name for t in first.tools]
    out["qa_echo_actions"] = sum(
        1 for e in events if isinstance(e, ActionEvent) and e.tool_name == "qa_echo"
    )
    out["qa_echo_observations"] = sum(
        1
        for e in events
        if isinstance(e, ObservationEvent) and e.tool_name == "qa_echo"
    )
    step = "send_message"
    try:
        conversation.send_message("first" if phase == "start" else "second")
        step = "run"
        conversation.run()
        out["status"] = conversation.state.execution_status.value
    except Exception as exc:  # noqa: BLE001
        out["error_in"] = step
        out["run_error"] = f"{type(exc).__name__}: {exc}"[:300]
    after = list(conversation.state.events)
    out["events_after"] = len(after)
    if phase == "start":
        out["first_id"] = after[0].id if after else None
    out["agent_tools"] = sorted(t.name for t in conversation.agent.tools)
    out["warnings"] = warnings
    conversation.close()
    emit(out)


def last_json(text: str) -> dict:
    for line in reversed(text.strip().splitlines()):
        try:
            return json.loads(line)
        except ValueError:
            continue
    return {"raw": text[-500:]}


if len(sys.argv) > 2 and sys.argv[1] in ("start", "resume"):
    child(sys.argv[1], sys.argv[2], sys.argv[3])
    raise SystemExit(0)

variant = sys.argv[1] if len(sys.argv) > 1 else "keep"
run = run_paths()["run"]
mods = run / "gone_mods"
mods.mkdir(parents=True, exist_ok=True)
(mods / "qa_gone_tools.py").write_text(MODULE)
cid = str(uuid.uuid4())
env = dict(os.environ)
base_path = env.get("PYTHONPATH", "")


def spawn(phase: str, extra: str | None) -> dict:
    child_env = dict(env)
    child_env["PYTHONPATH"] = os.pathsep.join(p for p in (extra, base_path) if p)
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), phase, variant, cid],
        env=child_env,
        capture_output=True,
        text=True,
        timeout=300,
    )
    result = last_json(proc.stdout)
    result["exit"] = proc.returncode
    if proc.returncode:
        result["stderr_tail"] = proc.stderr[-800:]
    return result


standin = run / "standin_mods"
standin.mkdir(parents=True, exist_ok=True)
(standin / "qa_standin_tools.py").write_text(MODULE.replace("QaEcho", "QaEchoStandIn"))
start = spawn("start", str(mods))
shutil.rmtree(mods)
resume = spawn("resume", str(standin) if variant == "replace" else None)
emit(
    {
        "ok": True,
        "variant": variant,
        "start": start,
        "resume": resume,
        "same_prompt": start.get("first_id") is not None
        and start.get("first_id") == resume.get("first_id"),
        "warned_left_out": any(
            "leaves out stored tool" in w and "qa_echo" in w
            for w in resume.get("warnings", [])
        ),
    }
)
