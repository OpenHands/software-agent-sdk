"""A slow Stop hook under `arun()`: the program keeps a ticker coroutine on
the same event loop and a plain thread that takes the conversation state lock
while the hook runs.

The Stop hook writes a marker, sleeps 3 s, denies the first stop (exit 2,
`additionalContext`) and allows the second. The scripted agent finishes twice.
The program reports the longest gap between ticks of the coroutine, how long
the thread waited for the state lock while the hook slept, and what the hook
did to the run.
"""

import asyncio
import shlex
import sys
import threading
import time

from sdk_verify import emit, make_llm, run_paths

from openhands.sdk import Agent, Conversation
from openhands.sdk.event import HookExecutionEvent, MessageEvent
from openhands.sdk.hooks import HookConfig


HOOK_SECONDS = 3.0
workspace = run_paths()["workspace"]
started = workspace / "stop-hook-started"
hook_script = (
    "import json, sys, time; from pathlib import Path; "
    f"p = Path({str(started)!r}); n = len(p.read_text()) if p.exists() else 0; "
    "p.write_text('x' * (n + 1)); sys.stdin.read(); "
    f"time.sleep({HOOK_SECONDS}); "
    "deny = n == 0; "
    "ctx = 'Write a summary first.'; "
    "print(json.dumps({'decision': 'deny', 'additionalContext': ctx}"
    " if deny else {'decision': 'allow'})); "
    "sys.exit(2 if deny else 0)"
)
command = f"{shlex.quote(sys.executable)} -c {shlex.quote(hook_script)}"
hook_config = HookConfig.from_dict(
    {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": command}]}]}}
)

llm = make_llm([{"finish": "first try"}, {"finish": "summary written"}])
conversation = Conversation(
    agent=Agent(llm=llm, tools=[]),
    workspace=str(workspace),
    hook_config=hook_config,
    visualizer=None,
)
conversation.send_message("Finish.")

lock_waits: list[float] = []


def take_lock_while_hook_runs() -> None:
    """A plain thread: it does not depend on the event loop answering."""
    deadline = time.monotonic() + 60
    while not started.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.3)
    t0 = time.monotonic()
    with conversation.state:
        lock_waits.append(round(time.monotonic() - t0, 2))


async def main() -> dict:
    stop = asyncio.Event()
    gaps: list[float] = []

    async def ticker() -> None:
        last = time.monotonic()
        while not stop.is_set():
            await asyncio.sleep(0.05)
            now = time.monotonic()
            gaps.append(now - last)
            last = now

    probe = asyncio.create_task(ticker())
    locker = threading.Thread(target=take_lock_while_hook_runs)
    locker.start()
    t0 = time.monotonic()
    await conversation.arun()
    run_seconds = round(time.monotonic() - t0, 1)
    stop.set()
    await probe
    locker.join(timeout=30)
    return {"run_seconds": run_seconds, "max_tick_gap_s": round(max(gaps), 2)}


out: dict = {"ok": True}
out |= asyncio.run(main())
stop_events = [
    e
    for e in conversation.state.events
    if isinstance(e, HookExecutionEvent) and e.hook_event_type == "Stop"
]
feedback = [
    "".join(getattr(c, "text", "") for c in e.llm_message.content)
    for e in conversation.state.events
    if isinstance(e, MessageEvent) and "Stop hook feedback" in str(e.llm_message)
]
out |= {
    "status": conversation.state.execution_status.value,
    "hook_runs": len(started.read_text()) if started.exists() else 0,
    "lock_wait_s": lock_waits[0] if lock_waits else None,
    "stop_blocked": [e.blocked for e in stop_events],
    "stop_feedback": feedback,
    "llm_calls": llm.call_count,
}
conversation.close()
emit(out)
