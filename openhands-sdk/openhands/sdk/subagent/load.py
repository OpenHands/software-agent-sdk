"""Load agent definitions from Markdown files and register them as delegate agents.

Agent definitions are Markdown files with YAML frontmatter that live in
`.agents/agents` or `.openhands/agents` directories at the project or user level.
They are auto-registered into the delegate agent registry so they can be
invoked by name during delegation.

Directory convention (in priority order):

    {project}/                      # Project-level, primary (highest file priority)
        .agents/
            agents/
                code-reviewer.md    # Agent definition
                security-expert.md  # Agent definition

    {project}/
        .openhands/
            agents/
                code-reviewer.md

    ~/.agents/                      # User-level, primary
        agents/
            my-global-agent.md

    ~/.openhands/               # User-level, legacy (lowest file priority)
        agents/
            my-global-agent.md

Priority (highest to lowest):
  1. Programmatic `register_agent()` calls (never overwritten)
  2. Plugin agents (`Plugin.agents`)
  3. Project-level `.agents/agents/*.md`
  4. Project-level `.openhands/agents/*.md`
  5. User-level `~/.agents/agents/*.md`
  6. User-level `~/.openhands/agents/*.md`
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Final

from openhands.sdk.logger import get_logger
from openhands.sdk.subagent.schema import (
    AgentDefinition,
    AgentDefinitionLevel,
    InvalidCondenserConfigError,
)
from openhands.sdk.utils.path import get_user_persistence_dir, resolves_within


logger = get_logger(__name__)


# Directories to scan for agent definitions, in priority order.
# First match wins when the same agent name appears in multiple directories.
_FILE_BASED_AGENTS_DIR: Final[list[str]] = [
    ".agents/agents",
    ".openhands/agents",
]
# File to skip analyzing when searching for agents
_SKIP_FILES: Final[set[str]] = {"README.md", "readme.md"}


def load_project_agents(project_dir: str | Path) -> list[AgentDefinition]:
    """Load agent definitions from project-level directories.

    Searches for
        - project_dir/.agents/agents and
        - project_dir/.openhands/agents (in that order).
    Note that `.agents/agents` definitions take precedence for duplicate names.

    Only reads top-level `.md` files; subdirectories (like `skills/`) are
    skipped. `README.md` files are also skipped.

    Args:
        project_dir: project directory

    Returns:
        A list of ``AgentDefinition`` objects, or an empty list if no
        directories exist.
    """
    return [
        entry
        for _, entry in _file_agents(project_dir, include_user=False)
        if isinstance(entry, AgentDefinition)
    ]


def load_user_agents() -> list[AgentDefinition]:
    """Load agent definitions from user-level directories.

    Searches for
        - ~/.agents/agents and
        - ~/.openhands/agents (in that order).
    Note that `.agents/agents` definitions take precedence for duplicate names.

    Same file-level rules as `load_project_agents`.

    Returns:
        A list of ``AgentDefinition`` objects, or an empty list if no
        directories exist.
    """
    return [
        entry for _, entry in _file_agents(None) if isinstance(entry, AgentDefinition)
    ]


def _user_agents_dir(relative: str) -> Path:
    """Map a file-based agents dir onto its user-level base.

    ``.openhands/agents`` goes under the persistence dir, which replaces the
    ``~/.openhands`` base; every other entry stays home-relative.
    """
    base, _, rest = relative.partition("/")
    if base == ".openhands":
        return get_user_persistence_dir() / rest
    return Path.home() / relative


def _file_agents(
    project_dir: str | Path | None, *, include_user: bool = True
) -> Iterator[
    tuple[AgentDefinitionLevel, AgentDefinition | InvalidCondenserConfigError]
]:
    """Keep the first definition by name, even when its condenser is invalid."""
    dirs: list[tuple[AgentDefinitionLevel, Path]] = []
    if project_dir is not None:
        dirs.extend(("project", Path(project_dir) / d) for d in _FILE_BASED_AGENTS_DIR)
    if include_user:
        dirs.extend(("user", _user_agents_dir(d)) for d in _FILE_BASED_AGENTS_DIR)

    seen: set[str] = set()
    for level, directory in dirs:
        for entry in _read_agents(directory):
            if entry.name not in seen:
                seen.add(entry.name)
                yield level, entry


def discover_agents(
    project_dir: str | Path | None,
    *,
    include_project: bool = True,
    include_user: bool = True,
) -> list[AgentDefinition]:
    """Discover project/user file-based agents without registering them.

    Non-mutating counterpart to ``register_file_agents``: returns the discovered
    definitions with ``level``/``source`` set, leaving the global registry
    untouched (registry mutation stays conversation-scoped). Built-ins live in
    ``openhands-tools`` (not an SDK dependency), so callers wanting them add
    ``discover_builtin_agents`` separately.

    Precedence matches ``register_file_agents``: project wins over user.

    Args:
        project_dir: Project directory to scan, or None to skip project agents.
        include_project: Include project-level agents.
        include_user: Include user-level agents.

    Returns:
        Definitions de-duplicated by name (first wins).
    """
    return [
        entry.model_copy(update={"level": level})
        for level, entry in _file_agents(
            project_dir if include_project else None, include_user=include_user
        )
        if isinstance(entry, AgentDefinition)
    ]


def load_agents_from_dir(
    agents_dir: Path, root: Path | None = None
) -> list[AgentDefinition]:
    """Scans a directory for Markdown-based agent definitions.

    Iterates through the top-level of the provided directory, attempting to load
    any `.md` files as AgentDefinitions. Note that README.md files are skipped
    by default.

    Args:
        agents_dir: The filesystem path to the directory containing agent files.
        root: If given, files that resolve outside this directory (e.g. through
            a symlink) are skipped. Plugins pass their root here.

    Returns:
        A list of successfully instantiated AgentDefinition objects.
        Returns an empty list if the directory does not exist or contains
        no valid agents.

    Note:
        Failures to load individual files are logged as warnings with stack traces
        but do not halt the overall loading process.
    """
    return [
        entry
        for entry in _read_agents(agents_dir, root)
        if isinstance(entry, AgentDefinition)
    ]


def _read_agents(
    agents_dir: Path, root: Path | None = None
) -> Iterator[AgentDefinition | InvalidCondenserConfigError]:
    if not agents_dir.is_dir():
        return

    for md_file in sorted(agents_dir.iterdir()):
        # Only top-level .md files; skip subdirectories and README
        if (
            md_file.is_dir()
            or md_file.suffix.lower() != ".md"
            or md_file.name in _SKIP_FILES
        ):
            continue
        if root is not None and not resolves_within(md_file, root):
            continue

        try:
            agent_def = AgentDefinition.load(md_file)
            logger.debug(f"Loaded agent definition '{agent_def.name}' from {md_file}")
        except InvalidCondenserConfigError as exc:
            logger.warning("Skipping agent '%s': %s", exc.name, exc, exc_info=True)
            yield exc
        except Exception:
            logger.warning(
                f"Failed to load agent definition from {md_file}", exc_info=True
            )
        else:
            yield agent_def
