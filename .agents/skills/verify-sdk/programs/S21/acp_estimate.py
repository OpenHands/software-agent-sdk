"""Cost an ACP agent derives from tokens when its server reports none.

Usage: acp_estimate.py

`fake_acp.py`'s `[nocost]` turn sends a `usage_update` without `cost` and a
usage block with every token bucket (100 input, 50 output, 1000 cached read,
200 cached write, 30 thought). Three conversations:
- `priced`: `acp_model="gpt-4o-mini"` (LiteLLM has prices), one `[nocost]` turn;
- `after_reported`: same model, a normal turn (server reports 0.25 USD), then a
  `[nocost]` turn;
- `unpriced`: `acp_model="m1"` (LiteLLM has no price), one `[nocost]` turn.
The program also reports what LiteLLM's price table gives for those buckets,
priced each way, so the checks can compare.
"""

import logging
import os
import sys
from pathlib import Path

import litellm
from sdk_verify import emit, run_paths

from openhands.sdk import Conversation
from openhands.sdk.agent import ACPAgent


HERE = Path(__file__).resolve().parent
FAKE = [sys.executable, str(HERE / "fake_acp.py")]
paths = run_paths()
work = paths["run"] / "acp" / "estimate"
work.mkdir(parents=True, exist_ok=True)
os.environ["FAKE_ACP_JOURNAL"] = str(work / "journal.jsonl")
os.environ["FAKE_ACP_SESSIONS"] = str(work / "sessions.txt")
os.environ["FAKE_ACP_EXTRA_MODELS"] = "gpt-4o-mini"
workspace = paths["workspace"]
workspace.mkdir(parents=True, exist_ok=True)
warnings_seen: list[str] = []


class _Capture(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        if record.levelno >= logging.WARNING:
            warnings_seen.append(record.getMessage()[:300])


logging.getLogger("openhands").addHandler(_Capture())


def run_case(model: str, prompts: list[str]) -> dict:
    warnings_before = len(warnings_seen)
    conversation = Conversation(
        agent=ACPAgent(acp_command=FAKE, acp_model=model),
        workspace=str(workspace),
        visualizer=None,
    )
    for text in prompts:
        conversation.send_message(text)
        conversation.run()
    metrics = conversation.agent.llm.metrics
    usage = metrics.accumulated_token_usage
    out = {
        "status": conversation.state.execution_status.value,
        "cost": round(metrics.accumulated_cost, 10),
        "costs": len(metrics.costs),
        "currency": metrics.currency,
        "prompt_tokens": usage.prompt_tokens if usage else 0,
        "cache_read_tokens": usage.cache_read_tokens if usage else 0,
        "cache_write_tokens": usage.cache_write_tokens if usage else 0,
        "reasoning_tokens": usage.reasoning_tokens if usage else 0,
        "pricing_warnings": [
            w for w in warnings_seen[warnings_before:] if "pricing" in w
        ],
    }
    conversation.agent.close()
    conversation.close()
    return out


p = litellm.model_cost.get("gpt-4o-mini", {})
inp = p.get("input_cost_per_token") or 0
outp = p.get("output_cost_per_token") or 0
result: dict = {
    "ok": True,
    "price": {
        # every bucket priced: cache read at its own rate, cache write at the
        # input rate (gpt-4o-mini has no cache-write rate), thought as output
        "all_buckets": round(
            100 * inp
            + 50 * outp
            + 1000 * p.get("cache_read_input_token_cost", inp)
            + 200 * p.get("cache_creation_input_token_cost", inp)
            + 30 * outp,
            10,
        ),
        "input_output_only": round(100 * inp + 50 * outp, 10),
    },
    "priced": run_case("gpt-4o-mini", ["[nocost] list"]),
    "after_reported": run_case("gpt-4o-mini", ["list", "[nocost] list again"]),
    "unpriced": run_case("m1", ["[nocost] list"]),
}
emit(result)
