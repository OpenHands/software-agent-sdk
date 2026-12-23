"""apply_patch on the Responses API path, with and without the injected
`summary` field.

Usage: apply_patch_responses.py

A real `LLM(model="openai/gpt-5.1", api_mode="responses")` points at the
local provider (`programs/S02/fake_provider.py`), which answers `/v1/responses`
from a script: one `apply_patch` call that adds `hello.txt`, then `finish`.
The agent has `terminal` and `apply_patch` (the GPT-5 preset's file tool). It
runs twice: `Agent(...)` as is (`default`) and with
`include_action_summary=False, include_security_risk_prediction=False`
(`off`). The program reports the `apply_patch` and `terminal` schemas in the
first request and what landed in the workspace.
"""

import shutil

from pydantic import SecretStr
from S02.fake_provider import FakeProvider
from sdk_verify import emit, run_paths

from openhands.sdk import LLM, Agent, Conversation, Tool
from openhands.tools.apply_patch import ApplyPatchTool  # noqa: F401  registers
from openhands.tools.terminal import TerminalTool  # noqa: F401  registers


PATCH = "*** Begin Patch\n*** Add File: hello.txt\n+patched in\n*** End Patch"
paths = run_paths()


def run_case(name: str, fields: dict) -> dict:
    ws = paths["workspace"] / name
    shutil.rmtree(ws, ignore_errors=True)
    ws.mkdir(parents=True)
    script = [
        {"tool": "apply_patch", "args": {"patch": PATCH}},
        {"finish": "patched"},
    ]
    with FakeProvider(script, model="gpt-5.1") as server:
        llm = LLM(
            model="openai/gpt-5.1",
            api_mode="responses",
            base_url=server.url,
            api_key=SecretStr("sk-test"),
            usage_id="agent",
            num_retries=0,
        )
        agent = Agent(
            llm=llm,
            tools=[Tool(name="terminal"), Tool(name="apply_patch")],
            **fields,
        )
        conversation = Conversation(agent=agent, workspace=str(ws), visualizer=None)
        conversation.send_message("Add hello.txt.")
        error = None
        try:
            conversation.run()
        except Exception as exc:  # recorded; the checks judge it
            error = f"{type(exc).__name__}: {exc}"[:300]
        first = server.requests[0] if server.requests else {}
        status = conversation.state.execution_status.value
        conversation.close()
    tools = {
        t.get("name"): list(t.get("parameters", {}).get("properties", {}))
        for t in first.get("body", {}).get("tools", [])
        if t.get("type") == "function"
    }
    hello = ws / "hello.txt"
    return {
        "path": first.get("path"),
        "error": error,
        "status": status,
        "requests": len(server.requests),
        "apply_patch_properties": tools.get("apply_patch"),
        "terminal_properties": tools.get("terminal"),
        "hello": hello.read_text().strip() if hello.exists() else None,
    }


emit(
    {
        "ok": True,
        "default": run_case("default", {}),
        "off": run_case(
            "off",
            {
                "include_action_summary": False,
                "include_security_risk_prediction": False,
            },
        ),
    }
)
