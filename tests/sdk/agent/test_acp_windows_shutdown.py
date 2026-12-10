import contextlib
import sys
from pathlib import Path

import psutil
import pytest

from openhands.sdk.agent.acp_model_discovery import discover_acp_models
from openhands.sdk.settings.model import ACPAgentSettings
from openhands.sdk.utils.process_tree import ProcessTreeGuard


pytestmark = pytest.mark.skipif(
    sys.platform != "win32", reason="Job Objects are Windows-only"
)

FAKE_SERVER = Path(__file__).with_name("fake_acp_models_server.py")


def _outlives_close(pid: int) -> bool:
    try:
        child = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return False
    _, alive = psutil.wait_procs([child], timeout=5)
    for proc in alive:
        with contextlib.suppress(psutil.NoSuchProcess):
            proc.kill()
    return bool(alive)


@pytest.mark.parametrize("guarded", [True, False])
def test_closing_the_agent_reaps_the_server_tree(
    guarded: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    if not guarded:
        monkeypatch.setattr(
            ProcessTreeGuard, "for_process", staticmethod(lambda pid: None)
        )
    pid_file = tmp_path / "child.pid"
    monkeypatch.setenv("FAKE_ACP_CHILD_PID_FILE", str(pid_file))
    settings = ACPAgentSettings(
        acp_server="custom", acp_command=[sys.executable, str(FAKE_SERVER)]
    )

    result = discover_acp_models(settings, work_root=tmp_path)

    assert result.error is None
    assert _outlives_close(int(pid_file.read_text())) is not guarded
