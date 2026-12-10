import contextlib
import subprocess
import sys
import time

import psutil
import pytest

from openhands.sdk.utils.process_tree import ProcessTreeGuard


windows_only = pytest.mark.skipif(
    sys.platform != "win32", reason="Job Objects are Windows-only"
)

SPAWN_SLEEPER = (
    "import subprocess, sys, time; "
    "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(600)']); "
    "time.sleep(600)"
)


def _wait_for_children(pid: int) -> list[psutil.Process]:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if children := psutil.Process(pid).children():
            return children
        time.sleep(0.1)
    return []


def test_for_process_is_a_no_op_off_windows(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert ProcessTreeGuard.for_process(1234) is None


def test_close_without_a_job_does_nothing():
    guard = ProcessTreeGuard(0)
    guard.close()
    guard.close()


@windows_only
def test_for_process_returns_none_for_a_missing_pid():
    assert ProcessTreeGuard.for_process(0xFFFFFFF) is None


@windows_only
def test_close_terminates_the_whole_tree():
    parent = subprocess.Popen([sys.executable, "-c", SPAWN_SLEEPER])
    guard = ProcessTreeGuard.for_process(parent.pid)
    children = _wait_for_children(parent.pid)
    try:
        assert guard is not None
        assert children, "the parent did not start its child"

        guard.close()
        guard.close()

        assert parent.wait(timeout=10) is not None
        _, alive = psutil.wait_procs(children, timeout=10)
        assert not alive, "the grandchild outlived the job"
    finally:
        parent.kill()
        for child in children:
            with contextlib.suppress(psutil.NoSuchProcess):
                child.kill()
