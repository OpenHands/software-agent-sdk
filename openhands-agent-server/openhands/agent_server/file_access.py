"""Serve host files only from inside one configured directory.

The workspace root (``workspace_root``, default ``workspace``) holds the
default project and the conversation worktrees. File downloads, archives and
workspace pages are refused outside it: a conversation may run elsewhere, but
its files are not served. A reader (``api:read``) also gets Git data and
folder listings only inside it. Protected paths (server state, common
credentials) stay private even inside the root.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from openhands.agent_server.config import CONFIG_PATH_ENV, DEFAULT_CONFIG_PATH
from openhands.agent_server.server_context import ServerContext
from openhands.sdk.errors import Forbidden, Invalid


# Shown to people (the Files tab, workspace pages), so in plain words.
OUTSIDE_WORKSPACE = (
    "This file is outside the workspace folder, so it can't be read here"
)
CONVERSATION_OUTSIDE_WORKSPACE = (
    "This conversation runs outside the workspace folder, so its files "
    "can't be shown here"
)
PROTECTED_PATH = "This path is private to the server, so it can't be read here"

# System trees that expose process state, kernel knobs and devices.
_SYSTEM_PROTECTED = ("/proc", "/sys", "/dev")

# Credentials that commonly live in ``HOME``. They matter when the root is
# ``HOME`` itself or one of its ancestors.
_HOME_PROTECTED = (
    ".ssh",
    ".gnupg",
    ".aws",
    ".azure",
    ".kube",
    ".docker",
    ".netrc",
    ".git-credentials",
    ".config/gh",
    ".config/gcloud",
    ".openhands",
)


@dataclass(frozen=True)
class FileAccessPolicy:
    """The resolved workspace root and the protected paths."""

    root: Path
    protected: tuple[Path, ...]

    def check(self, path: Path) -> Path:
        """``path`` resolved, or 403 when it is outside the root or protected.

        Relative paths are a 400. The path need not exist, so a reader cannot
        probe which files exist outside the root.
        """
        if not path.is_absolute():
            raise Invalid("Path must be absolute")
        try:
            resolved = path.resolve()
        except (OSError, RuntimeError):
            # A symlink loop: where it leads cannot be known, so refuse it.
            raise Forbidden(OUTSIDE_WORKSPACE)
        if self.root == Path(self.root.anchor) or not resolved.is_relative_to(
            self.root
        ):
            raise Forbidden(OUTSIDE_WORKSPACE)
        if any(resolved.is_relative_to(p) for p in self.protected):
            raise Forbidden(PROTECTED_PATH)
        return resolved


def file_access_policy(context: ServerContext) -> FileAccessPolicy:
    config, stores = context.config, context.stores
    home = Path.home()
    protected = [
        *_SYSTEM_PROTECTED,
        os.getenv(CONFIG_PATH_ENV, DEFAULT_CONFIG_PATH),
        config.conversations_path,
        config.bash_events_dir,
        stores.profile_dir,
        stores.workspace_dir,
        os.getenv("OH_PERSISTENCE_DIR"),
        *(home / name for name in _HOME_PROTECTED),
    ]
    return FileAccessPolicy(
        root=config.workspace_root.resolve(),
        protected=tuple(Path(p).resolve() for p in protected if p),
    )
