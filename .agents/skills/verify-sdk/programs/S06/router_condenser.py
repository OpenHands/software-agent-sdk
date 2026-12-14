"""An LLMSummarizingCondenser whose summarizing LLM is a router.

Usage: router_condenser.py

A `MultimodalRouter` with two routes on a local OpenAI-compatible endpoint is
the condenser's `llm`. The program reports what the condenser's LLM is after a
`model_dump()`/`model_validate()` round trip (alone and inside the agent), and
after a persisted conversation is reopened from disk (`agent=None`), and what
`conversation.condense()` does there; then the same agent condenses in a
conversation that is never reopened (the control). The agent's own LLM is a plain `LLM` on
the same endpoint; the cipher keeps both API keys across the reopen.
"""

import uuid

from pydantic import SecretStr
from S02.fake_provider import FakeProvider
from sdk_verify import emit, run_paths

from openhands.sdk import LLM, Agent, Tool
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.event import Condensation
from openhands.sdk.llm.router.impl.multimodal import MultimodalRouter
from openhands.sdk.utils.cipher import Cipher
from openhands.tools.terminal import TerminalTool


paths = run_paths()
out: dict = {"ok": True}


def describe(llm) -> dict:
    return {
        "type": type(llm).__name__,
        "model": llm.model,
        "routes": sorted(getattr(llm, "llms_for_routing", {}) or {}),
    }


steps = [
    {"tool": "terminal", "args": {"command": f"echo step-{i}"}} for i in range(4)
] + [{"finish": "done"}]
# The persisted run, then the in-memory control run and its summary.
script = steps + steps + [{"text": "ROUTED-SUMMARY."}] * 4

with FakeProvider(script) as server:

    def llm(usage_id: str) -> LLM:
        return LLM(
            model="openai/gpt-4o-mini",
            base_url=server.url,
            api_key=SecretStr("fake-key"),
            usage_id=usage_id,
            num_retries=0,
        )

    router = MultimodalRouter(
        usage_id="condenser",
        llms_for_routing={"primary": llm("summary-a"), "secondary": llm("summary-b")},
    )
    condenser = LLMSummarizingCondenser(llm=router, max_size=100, keep_first=1)
    out["original"] = describe(condenser.llm)
    out["condenser_roundtrip"] = describe(
        LLMSummarizingCondenser.model_validate(condenser.model_dump()).llm
    )
    agent = Agent(
        llm=llm("agent"), tools=[Tool(name=TerminalTool.name)], condenser=condenser
    )
    out["agent_roundtrip"] = describe(
        Agent.model_validate_json(agent.model_dump_json()).condenser.llm
    )

    cid = uuid.uuid4()
    cipher = Cipher("s06-router-condenser-key")
    common = dict(
        workspace=str(paths["workspace"]),
        persistence_dir=str(paths["conversations"]),
        conversation_id=cid,
        visualizer=None,
        cipher=cipher,
    )
    conversation = LocalConversation(agent=agent, delete_on_close=False, **common)
    conversation.send_message("run four commands")
    conversation.run()
    out["first_status"] = conversation.state.execution_status.value
    conversation.close()

    reopened = LocalConversation(agent=None, **common)
    out["reopened"] = describe(reopened.agent.condenser.llm)
    before = len(server.requests)
    try:
        reopened.condense()
        out["condense_error"] = None
    except Exception as exc:
        out["condense_error"] = f"{type(exc).__name__}: {exc}"[:300]
    out["summary_requests"] = len(server.requests) - before
    out["condensations"] = [
        e.summary
        for e in reopened.state.events
        if isinstance(e, Condensation)
    ]
    reopened.close()

    # Control: the same agent in a conversation that is never reopened.
    control = LocalConversation(
        agent=agent, workspace=str(paths["workspace"]), visualizer=None
    )
    control.send_message("run four commands")
    control.run()
    before = len(server.requests)
    try:
        control.condense()
        out["control_condense_error"] = None
    except Exception as exc:
        out["control_condense_error"] = f"{type(exc).__name__}: {exc}"[:300]
    out["control_summary_requests"] = len(server.requests) - before
    out["control_condensations"] = [
        e.summary for e in control.state.events if isinstance(e, Condensation)
    ]
    control.close()

emit(out)
