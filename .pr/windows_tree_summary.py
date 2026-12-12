"""Tabulate windows_tree_check.py reports; fail if head leaves any ACP process behind.

Usage: python windows_tree_summary.py <reports-dir>
Report names: <py>-<tree>-<phase>-<mode>-<scenario>-<rep>.json
"""

import json
import sys
from pathlib import Path


def _count(report: dict, at: str) -> int | None:
    alive = report.get("alive")
    return None if alive is None else len(alive[at])


def main(reports_dir: str) -> int:
    rows, problems = [], []
    for path in sorted(Path(reports_dir).glob("*.json")):
        _, tree, phase, mode, rest = path.stem.split("-", 4)
        scenario, rep = rest.rsplit("-", 1)
        report = json.loads(path.read_text())
        label = f"{tree} {phase} {mode} {scenario} #{rep}"
        counts = [_count(report, at) for at in ("0s", "5s", "30s")]
        error = (report.get("error") or {}).get("code")
        tree_size = len(report["at_crash"]) if mode == "crash" else None
        rows.append(
            f"| {tree} | {phase} | {mode} | {scenario} | {rep} "
            f"| {'yes' if report.get('initialized') else 'NO'} | {error or ''} "
            f"| {'' if tree_size is None else tree_size} "
            f"| {'/'.join('?' if c is None else str(c) for c in counts)} |"
        )
        if not report.get("initialized"):
            problems.append(f"{label}: never initialized")
        if error == "ACPSpawnError":
            problems.append(f"{label}: spawn failed")
        if None in counts:
            problems.append(f"{label}: no survivor count")
        elif tree == "head" and (counts[1] or counts[2]):
            problems.append(f"{label}: {counts[2]} processes outlived {mode}")
        elif tree == "base" and mode == "close" and not counts[2]:
            problems.append(f"{label}: base left nothing behind; harness blind?")

    print(
        "| tree | phase | mode | scenario | rep | initialized | error "
        "| running at crash | alive@0/5/30s |"
    )
    print("|---|---|---|---|---|---|---|---|---|")
    print("\n".join(rows))
    print()
    print("\n".join(f"- FAIL {p}" for p in problems) or "All checks passed.")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1]))
