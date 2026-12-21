"""What tool schemas the model is sent when an agent opts out of the SDK's
injected `security_risk` and `summary` parameters.

Usage: schema_opt_out.py

Each case runs one turn of an `Agent` whose `LLM` points at a local
OpenAI-compatible endpoint (`programs/S16/fake_openai.py`), which records the
request body. The agent has a read-only custom tool (`word_count`), a
mutating one (`add_note`), the built-in `terminal`, an MCP tool from a local
stdio server (`programs/S09/mcp_server.py`) and a client tool
(`Conversation(client_tools=...)`). Cases:
- default:     Agent(...) with neither field set
- off:         include_security_risk_prediction=False, include_action_summary=False
- risk_off:    include_security_risk_prediction=False only
- summary_off: include_action_summary=False only
For each, the program reports which tools carry `security_risk` / `summary`
in the request, whether the system prompt mentions `security_risk`, and the
two fields after a JSON round trip of the agent.
"""

import sys
from pathlib import Path

from pydantic import SecretStr
from S16 import fake_openai
from S17 import mytools  # noqa: F401  registers word_count, notebook_tool_set
from sdk_verify import emit, run_paths

from openhands.sdk import LLM, Agent, Conversation, Tool
from openhands.sdk.mcp import MCPServer
from openhands.sdk.tool import ClientToolSpec
from openhands.tools.terminal import TerminalTool  # noqa: F401  registers terminal


HERE = Path(__file__).resolve().parent
MCP_SERVER = str(HERE.parent / "S09" / "mcp_server.py")
paths = run_paths()
workspace = paths["workspace"]
workspace.mkdir(parents=True, exist_ok=True)
base_url = fake_openai.serve("Nothing to do.")
CLIENT = ClientToolSpec(
    name="show_notification",
    description="Display a notification banner in the UI.",
    parameters={
        "type": "object",
        "properties": {"message": {"type": "string", "description": "Text"}},
        "required": ["message"],
    },
)
CASES = {
    "default": {},
    "off": {"include_security_risk_prediction": False, "include_action_summary": False},
    "risk_off": {"include_security_risk_prediction": False},
    "summary_off": {"include_action_summary": False},
}


def run_case(name: str, fields: dict) -> dict:
    llm = LLM(
        model="openai/fake-model",
        api_key=SecretStr("local"),
        base_url=base_url,
        usage_id="agent",
        num_retries=0,
    )
    agent = Agent(
        llm=llm,
        tools=[
            Tool(name="word_count"),
            Tool(name="notebook_tool_set", params={"name": f"optout-{name}"}),
            Tool(name="terminal"),
        ],
        mcp_config={
            "verify": MCPServer(command=sys.executable, args=[MCP_SERVER, "stdio"])
        },
        **fields,
    )
    before = len(fake_openai.requests)
    conversation = Conversation(
        agent=agent,
        workspace=str(workspace),
        client_tools=[CLIENT],
        visualizer=None,
    )
    conversation.send_message("Say hello.")
    conversation.run()
    request = fake_openai.requests[before] if len(fake_openai.requests) > before else {}
    sent = {
        t["function"]["name"]: list(
            t["function"].get("parameters", {}).get("properties", {})
        )
        for t in request.get("tools", [])
    }
    system = next(
        (m for m in request.get("messages", []) if m.get("role") == "system"), {}
    )
    system_text = (
        system.get("content")
        if isinstance(system.get("content"), str)
        else " ".join(
            c.get("text", "")
            for c in system.get("content") or []
            if isinstance(c, dict)
        )
    )
    dumped = Agent.model_validate_json(agent.model_dump_json())
    out = {
        "status": conversation.state.execution_status.value,
        "sent_tools": sorted(sent),
        "with_security_risk": sorted(
            n for n, p in sent.items() if "security_risk" in p
        ),
        "with_summary": sorted(n for n, p in sent.items() if "summary" in p),
        "properties": {
            n: sent.get(n)
            for n in ("add_note", "word_count", "terminal", "echo", "show_notification")
        },
        "system_mentions_security_risk": "security_risk" in (system_text or ""),
        "roundtrip": {
            "include_security_risk_prediction": dumped.include_security_risk_prediction,
            "include_action_summary": dumped.include_action_summary,
        },
    }
    conversation.close()
    return out


result: dict = {"ok": True}
for case, fields in CASES.items():
    result[case] = run_case(case, fields)
emit(result)
