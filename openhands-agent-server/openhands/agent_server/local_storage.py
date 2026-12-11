"""Storage of host-local conversation runtimes."""

import subprocess
from pathlib import Path

from openhands.agent_server.utils import safe_rmtree
from openhands.sdk.logger import get_logger
from openhands.sdk.utils.command import sanitized_env


logger = get_logger(__name__)

ARCHIVED_MARKER = "archived.json"


def conversation_worktree_dir(root: Path, working_dir: str) -> Path | None:
    """The dir under ``root`` holding a workspace's worktree, if any.

    Not always ``root/<id>``: a fork shares its source's workspace.
    """
    try:
        rel = Path(working_dir).resolve().relative_to(root.resolve())
    except ValueError:
        return None
    return root / rel.parts[0] if rel.parts else None


def remove_conversation_worktree(conversation_dir: Path) -> bool:
    """Remove the worktrees in a conversation dir; their branches stay.

    Returns whether the dir is gone.
    """
    if conversation_dir.is_symlink() or not conversation_dir.is_dir():
        return True
    repos = [
        repo for worktree in _worktrees(conversation_dir) if (repo := _repo(worktree))
    ]
    if not safe_rmtree(conversation_dir, f"conversation worktrees {conversation_dir}"):
        return False
    # Drops git's record of the missing worktree; the branch is untouched.
    for repo in repos:
        _git(repo, "worktree", "prune")
    return True


def _worktrees(conversation_dir: Path) -> list[Path]:
    # A worktree's .git is a file pointing at the main repository.
    return [
        child
        for child in conversation_dir.iterdir()
        if not child.is_symlink() and (child / ".git").is_file()
    ]


def _repo(worktree: Path) -> Path | None:
    common = _git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return Path(common) if common else None


def _git(cwd: Path, *args: str) -> str | None:
    result = subprocess.run(
        # The repo's config is agent-writable; fsmonitor would run it.
        [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "-C",
            str(cwd),
            *args,
        ],
        env=sanitized_env(),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if result.returncode != 0:
        logger.warning("git %s failed in %s: %s", " ".join(args), cwd, result.stderr)
        return None
    return result.stdout.strip()
