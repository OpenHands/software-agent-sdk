"""Tabulate windows_live_check.py reports and fail on any unmet expectation.

Report files are named ``<python>-<tree>-<phase>-<scenario>.json`` where tree is
``base`` (main) or ``head`` (this PR) and phase is ``npx`` or ``pinned``.
"""

import json
import sys
from pathlib import Path


PROVIDER = {
    "codex-preset": "codex",
    "claude-preset": "claude-code",
    "custom-npx-codex": "codex",
    "custom-npxcmd-codex": "codex",
}
WORKAROUND = "custom-npxcmd-codex"


def problems(tree: str, phase: str, scenario: str, report: dict) -> list[str]:
    error = (report["error"] or {}).get("code")
    if tree == "base" and scenario != WORKAROUND:
        return (
            [] if error == "ACPSpawnError" else [f"expected ACPSpawnError, got {error}"]
        )
    found = []
    if not report["initialized"]:
        found.append("ACP initialize never completed")
    if error == "ACPSpawnError":
        found.append(f"spawn failed: {report['spawn_errors']}")
    if report["detected_provider"] != PROVIDER[scenario]:
        found.append(f"provider detected as {report['detected_provider']}")
    if scenario.endswith("-preset") and report["saved_acp_command"] != []:
        found.append(f"saved acp_command changed: {report['saved_acp_command']}")
    if phase == "pinned" and scenario == "codex-preset":
        if report["launch_command"][:1] != ["codex-acp"]:
            found.append(f"pinned binary not used: {report['launch_command']}")
    if tree == "head" and any("warm failed" in m for m in report["cache_warm"]):
        found.append(f"npx cache warm failed: {report['cache_warm']}")
    return found


def main(reports_dir: str) -> int:
    columns = (
        "python tree phase scenario command initialize error s alive@0/5/30s verdict"
    ).split()
    rows = ["| " + " | ".join(columns) + " |", "|---" * len(columns) + "|"]
    failed = False
    for path in sorted(Path(reports_dir).glob("*.json")):
        python, tree, phase, scenario = path.stem.split("-", 3)
        report = json.loads(path.read_text())
        issues = problems(tree, phase, scenario, report)
        failed |= bool(issues)
        error = report["error"]
        rows.append(
            "| {} | {} | {} | {} | `{}` | {} | {} | {} | {} | {} |".format(
                python,
                tree,
                phase,
                scenario,
                " ".join(report["launch_command"]),
                report["initialized"][0] if report["initialized"] else "-",
                f"{error['code']}: {error['detail'][:80]}" if error else "-",
                report["seconds"],
                "/".join(str(len(v)) for v in report["alive_after_close"].values()),
                "; ".join(issues) or "as expected",
            )
        )
    print("\n".join(rows))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
