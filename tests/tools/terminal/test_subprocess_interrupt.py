"""TerminalExecutor.interrupt() on the subprocess backend reaches the foreground
command, also when Bash job control runs it in its own process group (#7812)."""

import platform
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from openhands.tools.terminal import TerminalAction, TerminalExecutor


pytestmark = pytest.mark.skipif(
    platform.system() == "Windows", reason="PTY backend is POSIX only"
)

WORKER = """import os, signal, time
from pathlib import Path
def on_sigint(*_):
    Path("sigint").touch()
    os._exit(130)
signal.signal(signal.SIGINT, on_sigint)
Path("group").write_text(str(os.getpgrp()))
Path("ready").touch()
time.sleep(3)
Path("done").touch()
"""


@pytest.mark.parametrize("job_control", [True, False])
def test_interrupt_reaches_foreground_command(tmp_path: Path, job_control: bool):
    (tmp_path / "worker.py").write_text(WORKER)
    executor = TerminalExecutor(
        str(tmp_path), terminal_type="subprocess", shell_path="/bin/bash"
    )
    try:
        if not job_control:
            executor(TerminalAction(command="set +m"))
        with ThreadPoolExecutor(1) as pool:
            future = pool.submit(
                executor,
                TerminalAction(command=f"{sys.executable} worker.py", timeout=10),
            )
            deadline = time.monotonic() + 10
            while not (tmp_path / "ready").exists():
                assert time.monotonic() < deadline, "worker never started"
                time.sleep(0.01)
            executor.interrupt()
            future.result(timeout=10)

        time.sleep(3.5)  # long enough for an un-interrupted worker to finish
        assert (tmp_path / "sigint").exists()
        assert not (tmp_path / "done").exists()

        after = executor(TerminalAction(command="echo still-usable"))
        assert "still-usable" in after.text
    finally:
        executor.close()
