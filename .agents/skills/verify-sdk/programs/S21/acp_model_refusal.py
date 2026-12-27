"""How `Conversation.switch_acp_model` reports a model the ACP server refuses
with JSON-RPC -32603 (internal error), which claude-agent-acp answers when
Claude Code refuses an id: a refusal of a model the session does not list is
the caller's mistake (`ValueError`), the same code for a listed model is a
server fault and propagates as the protocol error.

`fake_acp.py` offers m1, m2 and `busy`, and refuses `busy` and `unlisted-x`
with -32603 (`FAKE_ACP_INTERNAL_ERROR_MODELS`). One conversation on m1 runs a
turn, then tries `unlisted-x`, `busy`, and `no-such-model` (refused with
-32602), then switches to m2 and runs another turn. The same is repeated on a
server named `codex-acp`, whose ids may carry a legacy `/<effort>` suffix
(the SDK sends the bare id): `unlisted-x/high` and `busy/high`. Each attempt
reports the exception type, message and JSON-RPC code (of the exception or
its cause), the model ids sent with `set_config_option`, and the model after.

Usage: acp_model_refusal.py
"""

import json
import os
import sys
from pathlib import Path

from sdk_verify import emit, run_paths

from openhands.sdk import Conversation
from openhands.sdk.agent import ACPAgent


HERE = Path(__file__).resolve().parent
FAKE = [sys.executable, str(HERE / "fake_acp.py")]
paths = run_paths()
work = paths["run"] / "acp" / "model-refusal"
work.mkdir(parents=True, exist_ok=True)
JOURNAL = work / "journal.jsonl"
os.environ["FAKE_ACP_JOURNAL"] = str(JOURNAL)
os.environ["FAKE_ACP_SESSIONS"] = str(work / "sessions.txt")
os.environ["FAKE_ACP_EXTRA_MODELS"] = "busy"
os.environ["FAKE_ACP_INTERNAL_ERROR_MODELS"] = "busy,unlisted-x"
workspace = paths["workspace"]
workspace.mkdir(parents=True, exist_ok=True)


def model_calls() -> list[str]:
    if not JOURNAL.exists():
        return []
    rows = [json.loads(x) for x in JOURNAL.read_text().splitlines() if x.strip()]
    return [
        r["value"]
        for r in rows
        if r["kind"] == "set_config_option" and r.get("config_id") == "model"
    ]


def refusal(conversation, model: str) -> dict:
    sent = len(model_calls())
    out: dict = {"type": None, "message": None, "code": None}
    try:
        conversation.switch_acp_model(model)
    except Exception as exc:  # recorded, the checks judge it
        out["type"] = type(exc).__name__
        out["message"] = str(exc)[:300]
        cause = exc.__cause__ if exc.__cause__ is not None else exc
        out["code"] = getattr(cause, "code", None)
    out["sent"] = model_calls()[sent:]
    out["current_model_id"] = conversation.agent.current_model_id
    out["acp_model"] = conversation.agent.acp_model
    return out


def scenario(cases: list[str]) -> dict:
    conversation = Conversation(
        agent=ACPAgent(acp_command=FAKE, acp_model="m1"),
        workspace=str(workspace),
        visualizer=None,
    )
    out: dict = {}
    conversation.send_message("hello")
    conversation.run()
    out["start_status"] = conversation.state.execution_status.value
    out["listed"] = sorted(m.model_id for m in conversation.agent.available_models)
    for model in cases:
        out[model.replace("/", "_")] = refusal(conversation, model)
    switched = refusal(conversation, "m2")
    out["switch_m2"] = switched
    conversation.send_message("again")
    conversation.run()
    out["after_status"] = conversation.state.execution_status.value
    conversation.agent.close()
    conversation.close()
    return out


result: dict = {"ok": True}
result["fake"] = scenario(["unlisted-x", "busy", "no-such-model"])
os.environ["FAKE_ACP_NAME"] = "codex-acp"
# The SDK sends the bare id; the suffix only picks the effort.
os.environ["FAKE_ACP_INTERNAL_ERROR_MODELS"] = "busy,unlisted-x"
result["codex"] = scenario(["unlisted-x/high", "busy/high"])
emit(result)
