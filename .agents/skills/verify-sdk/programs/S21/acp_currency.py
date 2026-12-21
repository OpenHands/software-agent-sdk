"""The currency an ACP agent reports with its cost, in a conversation that
also spends US dollars on an SDK-priced LLM.

Usage: acp_currency.py

`fake_acp.py` reports its cumulative cost in euros (`FAKE_ACP_CURRENCY=EUR`)
and offers `gpt-4o-mini`, a model LiteLLM has prices for, which the agent
selects with `acp_model`. The program runs a persisted conversation:
1. a normal turn (the server reports 0.25 EUR),
2. a priced `openai/gpt-4o-mini` `LLM` (usage `side`) added to the
   conversation's registry answers one call from the local endpoint
   (0.14 USD),
3. a `[free]` turn: tokens are used but the reported cumulative cost does not
   move,
then closes and reopens the conversation with a new `ACPAgent`.
"""

import os
import sys
import uuid
from pathlib import Path

import litellm
from pydantic import SecretStr
from S02.fake_provider import FakeProvider
from sdk_verify import emit, run_paths

from openhands.sdk import LLM, Conversation
from openhands.sdk.agent import ACPAgent
from openhands.sdk.llm import Message, TextContent


HERE = Path(__file__).resolve().parent
FAKE = [sys.executable, str(HERE / "fake_acp.py")]
MODEL = "gpt-4o-mini"
paths = run_paths()
work = paths["run"] / "acp" / "currency"
work.mkdir(parents=True, exist_ok=True)
os.environ["FAKE_ACP_JOURNAL"] = str(work / "journal.jsonl")
os.environ["FAKE_ACP_SESSIONS"] = str(work / "sessions.txt")
os.environ["FAKE_ACP_CURRENCY"] = "EUR"
os.environ["FAKE_ACP_EXTRA_MODELS"] = MODEL
workspace = paths["workspace"]
workspace.mkdir(parents=True, exist_ok=True)
cid = uuid.uuid4()


def open_conversation() -> Conversation:
    return Conversation(
        agent=ACPAgent(acp_command=FAKE, acp_model=MODEL),
        workspace=str(workspace),
        persistence_dir=str(paths["conversations"]),
        conversation_id=cid,
        visualizer=None,
    )


def rounded(split: dict) -> dict:
    return {k: round(v, 6) for k, v in split.items()}


def view(conversation: Conversation) -> dict:
    stats = conversation.conversation_stats
    acp = stats.usage_to_metrics.get(conversation.agent.llm.usage_id)
    combined = stats.get_combined_metrics()
    return {
        "usage_ids": sorted(stats.usage_to_metrics),
        "acp_cost": round(acp.accumulated_cost, 6) if acp else None,
        "acp_cost_by_currency": rounded(acp.cost_by_currency) if acp else None,
        "acp_currency": acp.currency if acp else None,
        "acp_costs": len(acp.costs) if acp else None,
        "acp_prompt_tokens": acp.accumulated_token_usage.prompt_tokens
        if acp and acp.accumulated_token_usage
        else 0,
        "combined_cost_by_currency": rounded(combined.cost_by_currency),
        "combined_currency": combined.currency,
    }


price = litellm.model_cost.get(MODEL, {})
result: dict = {
    "ok": True,
    # what a token-based estimate of one turn (100 in, 50 out) would come to
    "estimate_per_turn": round(
        100 * (price.get("input_cost_per_token") or 0)
        + 50 * (price.get("output_cost_per_token") or 0),
        8,
    ),
}
conversation = open_conversation()
conversation.send_message("List the files.")
conversation.run()
result["first"] = view(conversation)
with FakeProvider([{"text": "side answer"}]) as server:
    side = LLM(
        model="openai/gpt-4o-mini",
        base_url=server.url,
        api_key=SecretStr("sk-test"),
        usage_id="side",
        num_retries=1,
        input_cost_per_token=0.001,
        output_cost_per_token=0.002,
    )
    conversation.llm_registry.add(side)
    side.completion([Message(role="user", content=[TextContent(text="side job")])])
result["mixed"] = view(conversation)
conversation.send_message("[free] list them again")
conversation.run()
result["free"] = view(conversation)
result["status"] = conversation.state.execution_status.value
conversation.close()

reopened = open_conversation()
result["reopened"] = view(reopened)
reopened.close()
emit(result)
