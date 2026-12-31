"""close() an ACPAgent from the main thread while Conversation.run() is
inside a turn on another thread. The ACP server is fake_acp.py.

Two cases, each its own conversation and server:
  hang     the prompt is `[hang] work`: session/prompt never answers; close()
           lands 1.5 s after the server journals the prompt
  backoff  the prompt is `[flaky] work`: the first attempt fails at once with
           -32603, which the SDK retries after a 5 s back-off; close() lands
           1.5 s into that back-off

Usage: control-sdk program S21/acp_close_mid_prompt
"""

import json
import os
import sys
import threading
import time
from pathlib import Path

from sdk_verify import emit, run_paths

from openhands.sdk import Conversation
from openhands.sdk.agent import ACPAgent
from openhands.sdk.event.conversation_error import ConversationErrorEvent


HERE = Path(__file__).resolve().parent
FAKE = [sys.executable, str(HERE / "fake_acp.py")]
root = run_paths()["run"] / "acp" / "close-mid-prompt"


def chain(exc: BaseException | None) -> list[dict]:
    out = []
    while exc is not None and len(out) < 5:
        out.append(
            {
                "type": type(exc).__name__,
                "is_runtime_error": isinstance(exc, RuntimeError),
                "msg": str(exc)[:160],
            }
        )
        exc = exc.__cause__ or exc.__context__
    return out


def close_case(name: str, tag: str) -> dict:
    work = root / name
    work.mkdir(parents=True, exist_ok=True)
    journal_path = work / "journal.jsonl"
    os.environ["FAKE_ACP_JOURNAL"] = str(journal_path)
    os.environ["FAKE_ACP_SESSIONS"] = str(work / "sessions.txt")
    (work / "ws").mkdir(exist_ok=True)

    def journal(kind: str) -> list[dict]:
        if not journal_path.exists():
            return []
        rows = [
            json.loads(x) for x in journal_path.read_text().splitlines() if x.strip()
        ]
        return [r for r in rows if r["kind"] == kind]

    agent = ACPAgent(acp_command=FAKE, acp_prompt_timeout=120.0)
    conversation = Conversation(
        agent=agent, workspace=str(work / "ws"), visualizer=None
    )
    conversation.send_message(f"{tag} work")
    box: dict = {}

    def runner() -> None:
        try:
            conversation.run()
        except BaseException as exc:  # recorded, the checks judge it
            box["exc"] = exc
        box["ended"] = time.monotonic()

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    deadline = time.monotonic() + 60
    while not journal("prompt") and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(1.5)
    t_close = time.monotonic()
    agent.close()
    close_seconds = round(time.monotonic() - t_close, 2)
    thread.join(timeout=60)
    errors = [
        {"code": e.code, "detail": e.detail[:200]}
        for e in conversation.state.events
        if isinstance(e, ConversationErrorEvent)
    ]
    raised = chain(box.get("exc"))
    facts = {
        "prompt_reached_server": bool(journal("prompt")),
        "prompts_sent": len(journal("prompt")),
        "close_seconds": close_seconds,
        "run_returned": not thread.is_alive(),
        "seconds_after_close": (
            round(box["ended"] - t_close, 2) if "ended" in box else None
        ),
        "raised": raised,
        "raised_types": [c["type"] for c in raised],
        "status": conversation.state.execution_status.value,
        "errors": errors,
        "error_codes": [e["code"] for e in errors],
    }
    try:
        conversation.close()
    except Exception as exc:
        facts["conversation_close_error"] = repr(exc)[:200]
    return facts


emit(
    {
        "ok": True,
        "hang": close_case("hang", "[hang]"),
        "backoff": close_case("backoff", "[flaky]"),
    }
)
