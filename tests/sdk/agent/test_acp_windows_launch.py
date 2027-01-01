"""Launch a bare-named ``.cmd`` ACP server the way npm installs them on Windows."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import psutil
import pytest

import openhands.sdk.agent.acp_agent as acp_agent_module
from openhands.sdk.agent.acp_agent import ACPAgent
from openhands.sdk.agent.acp_model_discovery import discover_acp_models
from openhands.sdk.settings.model import ACPAgentSettings


pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")

FAKE_SERVER = Path(__file__).with_name("fake_acp_models_server.py")
ARGS = ["-y", "--prefer-offline", "--package=@scope/pkg@1.2.3", "--", "node", "-e", ""]


@pytest.fixture
def cmd_shim(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ACPAgentSettings:
    bin_dir = tmp_path / "Program Files" / "nodejs"
    bin_dir.mkdir(parents=True)
    (bin_dir / "fake-acp").write_text("#!/bin/sh\nexit 1\n")
    (bin_dir / "fake-acp.cmd").write_text(f'@"{sys.executable}" "{FAKE_SERVER}" %*\n')
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_ACP_ARGV_FILE", str(tmp_path / "argv.json"))
    return ACPAgentSettings(acp_server="custom", acp_command=["fake-acp", *ARGS])


def test_bare_cmd_shim_completes_handshake(
    cmd_shim: ACPAgentSettings, tmp_path: Path
) -> None:
    result = discover_acp_models(cmd_shim, work_root=tmp_path)

    assert result.error is None
    assert result.agent_name == "fake-acp"
    assert json.loads((tmp_path / "argv.json").read_text()) == ARGS


def test_bare_cmd_shim_fails_without_pathext_lookup(
    cmd_shim: ACPAgentSettings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(acp_agent_module, "_WINDOWS", False)

    result = discover_acp_models(cmd_shim, work_root=tmp_path)

    assert result.error is not None
    assert result.error.code == "ACPSpawnError"


async def test_npx_cache_warm_timeout_stops_shim_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pid_file = tmp_path / "pid"
    worker = tmp_path / "worker.py"
    worker.write_text(
        "import os\n"
        "import sys\n"
        "import time\n"
        "from pathlib import Path\n"
        "Path(sys.argv[1]).write_text(str(os.getpid()))\n"
        "time.sleep(30)\n"
    )
    (tmp_path / "npx.cmd").write_text(f'@"{sys.executable}" "{worker}" "{pid_file}"\n')
    monkeypatch.setattr(acp_agent_module, "_ACP_NPX_CACHE_WARM_TIMEOUT", 3)
    agent = ACPAgent(acp_command=["npx"])

    with pytest.raises(RuntimeError, match="cache warm timed out"):
        await agent._warm_npx_cache(
            ["example@1.2.3"],
            "example",
            dict(os.environ, PATH=str(tmp_path)),
            str(tmp_path),
        )

    try:
        child = psutil.Process(int(pid_file.read_text()))
    except psutil.NoSuchProcess:
        return
    try:
        child.wait(timeout=2)
    except psutil.TimeoutExpired:
        child.kill()
        raise
