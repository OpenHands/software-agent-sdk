"""Start a real ACP preset on Windows and record how far the launch got.

Usage: python windows_live_check.py <scenario> <report.json>
"""

import json
import logging
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from openhands.sdk.agent.acp_model_discovery import discover_acp_models
from openhands.sdk.settings.acp_providers import (
    ACP_PROVIDERS,
    detect_acp_provider_by_command,
)
from openhands.sdk.settings.model import ACPAgentSettings


SCENARIOS = {
    "codex-preset": lambda: ACPAgentSettings(acp_server="codex"),
    "claude-preset": lambda: ACPAgentSettings(acp_server="claude-code"),
    "custom-npx-codex": lambda: ACPAgentSettings(
        acp_server="custom",
        acp_command=list(ACP_PROVIDERS["codex"].default_command),
    ),
    "custom-npxcmd-codex": lambda: ACPAgentSettings(
        acp_server="custom",
        acp_command=["npx.cmd", *ACP_PROVIDERS["codex"].default_command[1:]],
    ),
}
_PROCESS_NAMES = "'node.exe','codex.exe','cmd.exe','claude.exe'"


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def _child_processes() -> dict[int, str]:
    script = (
        "Get-CimInstance Win32_Process"
        f" | Where-Object {{ $_.Name -in {_PROCESS_NAMES} }}"
        ' | ForEach-Object { "$($_.ProcessId)`t$($_.Name)`t$($_.CommandLine)" }'
    )
    out = subprocess.run(
        ["powershell", "-NoProfile", "-Command", script],
        capture_output=True,
        text=True,
        check=False,
    ).stdout
    processes = {}
    for line in out.splitlines():
        pid, _, rest = line.partition("\t")
        if pid.strip().isdigit():
            processes[int(pid)] = rest.replace("\t", " ")[:200]
    return processes


def main(scenario: str, report_path: str) -> None:
    settings = SCENARIOS[scenario]()
    command = settings.resolve_acp_command()
    capture = _Capture()
    for name in (
        "openhands.sdk.agent.acp_agent",
        "openhands.sdk.agent.acp_model_discovery",
    ):
        logger = logging.getLogger(name)
        logger.setLevel(logging.INFO)
        logger.addHandler(capture)

    before = _child_processes()
    started = time.monotonic()
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as work_root:
        result = discover_acp_models(settings, work_root=work_root)
        seconds = round(time.monotonic() - started, 1)
        alive_after_close = {}
        for at, wait in (("0s", 0), ("5s", 5), ("30s", 25)):
            time.sleep(wait)
            alive_after_close[at] = sorted(
                v for k, v in _child_processes().items() if k not in before
            )
    provider = detect_acp_provider_by_command(command)

    report = {
        "scenario": scenario,
        "acp_server": settings.acp_server,
        "saved_acp_command": settings.acp_command,
        "launch_command": command,
        "detected_provider": provider.key if provider else None,
        "initialized": [m for m in capture.messages if "ACP server initialized" in m],
        "cache_warm": [m for m in capture.messages if "npx cache" in m],
        "spawn_errors": [
            m for m in capture.messages if "Failed to start ACP server" in m
        ],
        "error": result.error.model_dump() if result.error else None,
        "agent_name": result.agent_name,
        "seconds": seconds,
        "alive_after_close": alive_after_close,
    }
    print(json.dumps(report, indent=2))
    Path(report_path).write_text(json.dumps(report, indent=2))


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
