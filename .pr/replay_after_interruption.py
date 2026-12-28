"""Reviewer demo: uv run python .pr/replay_after_interruption.py

The workflow owns the edit and its receipt. The SDK only plans replay.
The worker exits after replacing a local file but before reporting success.
"""

import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from openhands.tools.workflow import WorkflowContext


def reconcile(
    observed: bytes, original: bytes, intended: bytes
) -> dict[str, list[str]]:
    """Check this local edit's postcondition before supplying completed IDs."""
    saved = ["locate", "contract"]
    if observed == intended:
        saved.append("edit")
    elif observed != original:
        raise ValueError("Worktree changed independently. Inspect before replay.")

    previous = {
        "locate": {"symbol": "render"},
        "contract": {"api": "render(value)"},
        "edit": {"depends_on": ["locate", "contract"]},
        "verify": {"depends_on": ["edit"], "suite": "smoke"},
        "review": {"depends_on": ["verify", "contract"]},
    }
    # The user now wants the regression suite as well.
    current = {**previous, "verify": {"depends_on": ["edit"], "suite": "full"}}
    return WorkflowContext.plan_replay(previous, current, saved)


def demo() -> None:
    original = b"def render(value): return value or 'missing'\n"
    intended = b"def render(value): return 'missing' if value is None else value\n"
    with TemporaryDirectory() as folder:
        root = Path(folder)
        target = root / "render.py"
        target.write_bytes(original)
        (root / "prepared").write_bytes(intended)
        # The coordinator retains the expected bytes outside the worker.
        worker = subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                "import os; os.replace('prepared', 'render.py'); os._exit(86)",
            ],
            cwd=root,
            check=False,
        )
        assert worker.returncode == 86
        plan = reconcile(target.read_bytes(), original, intended)
        assert plan["reuse"] == ["locate", "contract", "edit"]
        assert plan["rerun"] == ["verify", "review"]
        subprocess.run(
            [
                sys.executable,
                "-I",
                "-c",
                "import runpy\nf = runpy.run_path('render.py')['render']\n"
                "assert f(None) == 'missing' and f(0) == 0 and f('') == ''",
            ],
            cwd=root,
            check=True,
        )
        assert target.read_bytes() == intended
        print("Write already present, verified without replay:", plan)
        assert reconcile(original, original, intended)["rerun"] == [
            "edit",
            "verify",
            "review",
        ]
        try:
            reconcile(b"independent edit", original, intended)
        except ValueError as exc:
            print(exc)
        else:
            raise AssertionError("Unexpected edit should stop replay")


if __name__ == "__main__":
    demo()
