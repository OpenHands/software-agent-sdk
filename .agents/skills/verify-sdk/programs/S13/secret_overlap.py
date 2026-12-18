"""Usage: secret_overlap.py

Two secret values whose occurrences overlap in tool output, and one value
whose occurrences overlap with each other.

`Conversation(secrets={"PART_A": "ovlA1234", "PART_B": "1234ovlB",
"REPEAT": "zz9zz"})`; `overlap.txt` holds `a=ovlA1234ovlB b=zz9zz9zz`
(`1234` belongs to both `PART_A` and `PART_B`; the two `zz9zz` occurrences
share `zz`). A scripted agent cats it without naming the secrets.

`unmasked` is the observation's first line with every `<secret-hidden>`
removed: what a reader still sees in cleartext.
"""

from sdk_verify import emit, make_llm, run_paths

from openhands.sdk import Agent, Conversation, Tool
from openhands.sdk.event import ObservationEvent
from openhands.tools.terminal import TerminalTool


paths = run_paths()
ws = paths["workspace"]
SECRETS = {"PART_A": "ovlA1234", "PART_B": "1234ovlB", "REPEAT": "zz9zz"}
(ws / "overlap.txt").write_text("a=ovlA1234ovlB b=zz9zz9zz\n")

script = [
    {"tool": "terminal", "args": {"command": "cat overlap.txt"}},
    {"finish": "done"},
]
c = Conversation(
    agent=Agent(llm=make_llm(script), tools=[Tool(name=TerminalTool.name)]),
    workspace=str(ws),
    persistence_dir=str(paths["conversations"]),
    visualizer=None,
    secrets=SECRETS,
)
c.send_message("show overlap.txt")
c.run()

texts = [
    "".join(getattr(x, "text", "") for x in e.observation.to_llm_content)
    for e in c.state.events
    if isinstance(e, ObservationEvent) and e.tool_name == "terminal"
]
first_line = texts[0].splitlines()[0] if texts and texts[0] else ""
emit(
    {
        "status": c.state.execution_status.value,
        "observations": len(texts),
        "observation": first_line,
        "unmasked": first_line.replace("<secret-hidden>", ""),
    }
)
