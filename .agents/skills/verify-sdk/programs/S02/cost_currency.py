"""The currency of a conversation's cost: SDK-priced costs are US dollars,
kept per currency in `cost_by_currency` beside `accumulated_cost`.

Usage: cost_currency.py

1. A persisted conversation whose agent is a priced `LLM` (input/output cost
   per token) against the local endpoint runs a two-call task; a second
   conversation sends nothing.
2. The conversation is reopened from disk and runs one more call.
3. The saved `base_state.json` is rewritten the way a store written before
   the currency split looks (no `cost_by_currency` anywhere) and reopened.
4. `Metrics` objects on their own: a cost in USD and one in EUR, merged into
   another `Metrics`, and a diff against a baseline.
"""

import json
import uuid

from pydantic import SecretStr
from S02.fake_provider import FakeProvider
from sdk_verify import emit, run_paths

from openhands.sdk import LLM, Agent, Conversation, Tool
from openhands.sdk.llm import Metrics
from openhands.tools.terminal import TerminalTool


paths = run_paths()
PRICE = {"input_cost_per_token": 0.001, "output_cost_per_token": 0.002}  # 0.14 per call
ECHO = {"command": "echo cost", "summary": "echo", "security_risk": "LOW"}
cid = uuid.uuid4()


def priced(server: FakeProvider) -> LLM:
    return LLM(
        model="openai/gpt-4o-mini",
        base_url=server.url,
        api_key=SecretStr("sk-test"),
        usage_id="agent",
        num_retries=1,
        **PRICE,
    )


def open_conversation(server: FakeProvider, conversation_id=cid) -> Conversation:
    return Conversation(
        agent=Agent(llm=priced(server), tools=[Tool(name=TerminalTool.name)]),
        workspace=str(paths["workspace"]),
        persistence_dir=str(paths["conversations"]),
        conversation_id=conversation_id,
        visualizer=None,
    )


def rounded(split: dict) -> dict:
    return {k: round(v, 6) for k, v in split.items()}


def view(conversation: Conversation) -> dict:
    stats = conversation.conversation_stats
    combined = stats.get_combined_metrics()
    agent = stats.usage_to_metrics.get("agent")
    return {
        "cost": round(combined.accumulated_cost, 6),
        "cost_by_currency": rounded(combined.cost_by_currency),
        "currency": combined.currency,
        "agent_cost_by_currency": rounded(agent.cost_by_currency) if agent else None,
        "agent_get_cost_by_currency": rounded(agent.get()["cost_by_currency"])
        if agent
        else None,
        "agent_snapshot_currency": agent.get_snapshot().currency if agent else None,
    }


result: dict = {"ok": True}
with FakeProvider([{"tool": "terminal", "args": ECHO}, {"finish": "done"}]) as server:
    conversation = open_conversation(server)
    conversation.send_message("Echo cost.")
    conversation.run()
    result["run"] = view(conversation)
    conversation.close()
    idle = open_conversation(server, conversation_id=uuid.uuid4())
    result["nothing_spent"] = view(idle)
    idle.close()

with FakeProvider([{"finish": "again"}]) as server:
    resumed = open_conversation(server)
    result["reopened"] = view(resumed)
    resumed.send_message("Once more.")
    resumed.run()
    result["resumed"] = view(resumed)
    resumed.close()

# A store written before the currency split: drop the field everywhere.
state_files = list(paths["conversations"].glob(f"*{cid.hex}*/base_state.json"))
saved = json.loads(state_files[0].read_text())
saved_split = saved["stats"]["usage_to_metrics"]["agent"].get("cost_by_currency")


def strip(node):
    if isinstance(node, dict):
        node.pop("cost_by_currency", None)
        for value in node.values():
            strip(value)
    elif isinstance(node, list):
        for value in node:
            strip(value)


strip(saved)
state_files[0].write_text(json.dumps(saved))
result["saved_split"] = rounded(saved_split or {})
with FakeProvider([]) as server:
    older = open_conversation(server)
    result["older_store"] = view(older)
    older.close()

# Metrics on their own.
usd, eur = Metrics(model_name="a"), Metrics(model_name="b")
usd.add_cost(0.1)
eur.add_cost(2.0, currency="EUR")
total = Metrics(model_name="total")
total.merge(usd)
total.merge(eur)
baseline = total.deep_copy()
total.add_cost(0.5, currency="EUR")
diff = total.diff(baseline)
result["metrics"] = {
    "usd_currency": usd.currency,
    "eur_currency": eur.currency,
    "merged_cost_by_currency": rounded(baseline.cost_by_currency),
    "merged_currency": baseline.currency,
    "merged_cost": round(baseline.accumulated_cost, 6),
    "merged_get": rounded(baseline.get()["cost_by_currency"]),
    "diff_cost_by_currency": rounded(diff.cost_by_currency),
    "diff_currency": diff.currency,
}
emit(result)
