"""Count the ACP processes left after the agent closes or its owner dies.

Usage:
    python windows_tree_check.py close <scenario> <report.json>
    python windows_tree_check.py crash <scenario> <report.json>
    python windows_tree_check.py survivors <report.json>

``crash`` exits the interpreter with ``os._exit`` where the agent would close;
run ``survivors`` on the same report afterwards to count what outlived it.
"""

import json
import logging
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from openhands.sdk.agent.acp_agent import ACPAgent
from openhands.sdk.agent.acp_model_discovery import discover_acp_models
from openhands.sdk.settings.acp_providers import ACP_PROVIDERS
from openhands.sdk.settings.model import ACPAgentSettings


SCENARIOS = {
    "codex-preset": lambda: ACPAgentSettings(acp_server="codex"),
    "claude-preset": lambda: ACPAgentSettings(acp_server="claude-code"),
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


def _processes() -> dict[str, str]:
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
            processes[pid.strip()] = rest.replace("\t", " ")[:200]
    return processes


def _new_since(before: dict[str, str]) -> dict[str, str]:
    return {k: v for k, v in _processes().items() if k not in before}


def _measure_and_reap(report: dict) -> None:
    before = report["before"]
    alive = {}
    for at, wait in (("0s", 0), ("5s", 5), ("30s", 25)):
        time.sleep(wait)
        alive[at] = sorted(_new_since(before).values())
    report["alive"] = alive
    leftovers = _new_since(before)
    for pid in leftovers:
        subprocess.run(["taskkill", "/F", "/T", "/PID", pid], capture_output=True)
    report["reaped_by_harness"] = len(leftovers)


def _write(report: dict, path: str) -> None:
    Path(path).write_text(json.dumps(report, indent=2))
    print(json.dumps(report, indent=2))


def _run(mode: str, scenario: str, path: str) -> None:
    capture = _Capture()
    for name in (
        "openhands.sdk.agent.acp_agent",
        "openhands.sdk.agent.acp_model_discovery",
    ):
        logger = logging.getLogger(name)
        logger.setLevel(logging.INFO)
        logger.addHandler(capture)

    report: dict = {"mode": mode, "scenario": scenario, "before": _processes()}

    def crash(_agent: ACPAgent) -> None:
        report["at_crash"] = sorted(_new_since(report["before"]).values())
        report["initialized"] = [
            m for m in capture.messages if "ACP server initialized" in m
        ]
        _write(report, path)
        sys.stdout.flush()
        os._exit(3)

    if mode == "crash":
        ACPAgent.close = crash  # type: ignore[method-assign]

    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as work_root:
        result = discover_acp_models(SCENARIOS[scenario](), work_root=work_root)
    report["initialized"] = [
        m for m in capture.messages if "ACP server initialized" in m
    ]
    report["error"] = result.error.model_dump() if result.error else None
    report["agent_name"] = result.agent_name
    if mode == "close":
        _measure_and_reap(report)
    _write(report, path)


if __name__ == "__main__":
    if sys.argv[1] == "survivors":
        report_path = sys.argv[2]
        crashed = json.loads(Path(report_path).read_text())
        _measure_and_reap(crashed)
        _write(crashed, report_path)
    else:
        _run(sys.argv[1], sys.argv[2], sys.argv[3])
