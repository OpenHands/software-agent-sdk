"""`conversation.interrupt()` while a terminal command runs in the foreground.

Usage: terminal_interrupt.py subprocess|tmux

`Tool(name="terminal", params={"terminal_type": MODE})`. A scripted agent runs
`python3 worker.py` (timeout 30). The worker records its process group,
installs a SIGINT handler that writes `sigint` and exits 130, writes `ready`,
sleeps 3 s and writes `done`. The program drives `arun()` on a thread, calls
`conversation.interrupt()` once `ready` exists, waits for `arun()` to return
and 3.5 s more, and reports which marker files the worker wrote, its process
group and the shell's, and how long `arun()` took to return.
"""

import asyncio
import json
import os
import sys
import threading
import time

from S14.toolkit import converse, workspace
from sdk_verify import emit

from openhands.sdk import Tool
from openhands.tools.terminal import TerminalTool


WORKER = """import json, os, signal, time
from pathlib import Path
def on_sigint(*_):
    Path('sigint').touch()
    os._exit(130)
signal.signal(signal.SIGINT, on_sigint)
Path('info').write_text(json.dumps({"pgrp": os.getpgrp(), "ppid": os.getppid()}))
Path('ready').touch()
time.sleep(3)
Path('done').touch()
"""

mode = sys.argv[1]
folder = workspace() / f"interrupt-{mode}"
folder.mkdir(parents=True, exist_ok=True)
(folder / "worker.py").write_text(WORKER)
script = [
    {
        "tool": "terminal",
        "args": {"command": f"cd {folder} && python3 worker.py", "timeout": 30},
    },
    {"finish": "never reached"},
]
conversation = converse(
    [Tool(name=TerminalTool.name, params={"terminal_type": mode})],
    script,
    run=False,
)
conversation.send_message("Run the worker.")
caught: list[str] = []


async def drive() -> None:
    try:
        await conversation.arun()
    except BaseException as exc:  # report, do not judge
        caught.append(type(exc).__name__)


thread = threading.Thread(target=lambda: asyncio.run(drive()))
thread.start()
deadline = time.monotonic() + 30
while not (folder / "ready").exists() and time.monotonic() < deadline:
    time.sleep(0.02)
ready = (folder / "ready").exists()
started = time.monotonic()
conversation.interrupt()
thread.join(timeout=30)
returned_after = round(time.monotonic() - started, 2)
time.sleep(3.5)
info = json.loads((folder / "info").read_text()) if ready else {}
try:
    shell_pgrp = os.getpgid(info.get("ppid", 0)) if info.get("ppid") else None
except ProcessLookupError:
    shell_pgrp = None
status = conversation.state.execution_status.value
conversation.close()

emit(
    {
        "ok": True,
        "mode": mode,
        "worker_ready": ready,
        "arun_returned_after_s": returned_after,
        "raised": caught,
        "execution_status": status,
        "worker_got_sigint": (folder / "sigint").exists(),
        "worker_finished_anyway": (folder / "done").exists(),
        "worker_pgrp": info.get("pgrp"),
        "shell_pgrp": shell_pgrp,
        "separate_process_group": bool(
            shell_pgrp and info.get("pgrp") and shell_pgrp != info.get("pgrp")
        ),
    }
)
