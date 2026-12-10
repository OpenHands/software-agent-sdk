import contextlib
import subprocess
import sys
import time
from collections.abc import Iterator

import psutil
import pytest

from openhands.sdk.utils.windows_job import WindowsJob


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


@pytest.fixture
def tree() -> Iterator[subprocess.Popen]:
    parent = subprocess.Popen([sys.executable, "-c", SPAWN_SLEEPER])
    yield parent
    for proc in psutil.process_iter(["ppid"]):
        if proc.info["ppid"] == parent.pid:
            with contextlib.suppress(psutil.NoSuchProcess):
                proc.kill()
    parent.kill()


def test_is_inactive_off_windows(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(sys, "platform", "linux")
    job = WindowsJob()

    assert not job.active
    assert job.assign(1234) is False
    assert job.assign_pid(1234) is False
    assert job.pids() is None
    assert job.terminate() is False
    job.close()


@windows_only
def test_assign_pid_fails_for_a_missing_process():
    job = WindowsJob()
    try:
        assert job.active
        assert job.assign_pid(0xFFFFFFF) is False
    finally:
        job.close()


@windows_only
def test_close_kills_the_tree_of_a_process_assigned_by_pid(tree: subprocess.Popen):
    job = WindowsJob()
    assert job.assign_pid(tree.pid)
    children = _wait_for_children(tree.pid)
    assert children, "the parent did not start its child"
    assert set(job.pids() or []) >= {tree.pid, *(c.pid for c in children)}

    job.close()
    job.close()

    assert tree.wait(timeout=10) is not None
    _, alive = psutil.wait_procs(children, timeout=10)
    assert not alive, "the grandchild outlived the job"


@windows_only
def test_terminate_kills_the_tree_of_a_process_assigned_by_handle(
    tree: subprocess.Popen,
):
    job = WindowsJob()
    try:
        handle = getattr(tree, "_handle", None)
        assert handle is not None
        assert job.assign(int(handle))
        children = _wait_for_children(tree.pid)
        assert children, "the parent did not start its child"

        assert job.terminate()

        assert tree.wait(timeout=10) is not None
        _, alive = psutil.wait_procs(children, timeout=10)
        assert not alive, "the grandchild outlived terminate()"
        assert job.active
    finally:
        job.close()
