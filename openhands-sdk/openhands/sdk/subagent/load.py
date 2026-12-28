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

from pathlib import Path
from typing import Final

from openhands.sdk.logger import get_logger
from openhands.sdk.subagent.schema import AgentDefinition, AgentDefinitionError
from openhands.sdk.utils.path import get_user_persistence_dir, resolves_within


logger = get_logger(__name__)


# Load failures keyed by agent name, so a lookup can raise the real cause instead
# of only "Unknown agent '<name>'".
_definition_errors: dict[str, AgentDefinitionError] = {}


def record_definition_errors(errors: list[AgentDefinitionError]) -> None:
    """Record the load failures of one scan, in scan (priority) order.

    The scan order is the registration precedence, so the earliest error for a
    name is the file that would have won. It is written last, and replaces what
    an earlier scan recorded for that name.
    """
    for error in reversed(errors):
        if error.name:
            _definition_errors[error.name] = error


def get_definition_error(name: str) -> AgentDefinitionError | None:
    error = _definition_errors.get(name)
    if error is None:
        return None
    # A diagnostic must not outlive its file: if the definition was deleted (or
    # renamed) since the scan, fall back to "Unknown agent".
    if error.source and not Path(error.source).exists():
        _definition_errors.pop(name, None)
        return None
    return error


def clear_definition_errors() -> None:
    """Forget recorded load failures (tests)."""
    _definition_errors.clear()


# Directories to scan for agent definitions, in priority order.
# First match wins when the same agent name appears in multiple directories.
_FILE_BASED_AGENTS_DIR: Final[list[str]] = [
    ".agents/agents",
    ".openhands/agents",
]
# File to skip analyzing when searching for agents
_SKIP_FILES: Final[set[str]] = {"README.md", "readme.md"}


def load_project_agents(
    project_dir: str | Path, *, errors: list[AgentDefinitionError] | None = None
) -> list[AgentDefinition]:
    """Load agent definitions from project-level directories.

    Searches for
        - project_dir/.agents/agents and
        - project_dir/.openhands/agents (in that order).
    Note that `.agents/agents` definitions take precedence for duplicate names.

    Only reads top-level `.md` files; subdirectories (like `skills/`) are
    skipped. `README.md` files are also skipped.

    Args:
        project_dir: project directory
        errors: Collects ``AgentDefinitionError`` for invalid definitions
            (see ``load_agents_from_dir``).

    Returns:
        A list of ``AgentDefinition`` objects, or an empty list if no
        directories exist.
    """
    project_dir = Path(project_dir)
    return _load_agents_from_dirs(
        [project_dir / d for d in _FILE_BASED_AGENTS_DIR], errors=errors
    )


def load_user_agents(
    *, errors: list[AgentDefinitionError] | None = None
) -> list[AgentDefinition]:
    """Load agent definitions from user-level directories.

    Searches for
        - ~/.agents/agents and
        - ~/.openhands/agents (in that order).
    Note that `.agents/agents` definitions take precedence for duplicate names.

    Same file-level rules and ``errors`` as `load_project_agents`.

    Returns:
        A list of ``AgentDefinition`` objects, or an empty list if no
        directories exist.
    """
    return _load_agents_from_dirs(
        [_user_agents_dir(d) for d in _FILE_BASED_AGENTS_DIR], errors=errors
    )


def _user_agents_dir(relative: str) -> Path:
    """Map a file-based agents dir onto its user-level base.

    ``.openhands/agents`` goes under the persistence dir, which replaces the
    ``~/.openhands`` base; every other entry stays home-relative.
    """
    base, _, rest = relative.partition("/")
    if base == ".openhands":
        return get_user_persistence_dir() / rest
    return Path.home() / relative


def _load_agents_from_dirs(
    dirs: list[Path], *, errors: list[AgentDefinitionError] | None = None
) -> list[AgentDefinition]:
    """Load agents from multiple directories with first-wins deduplication.

    Directories are scanned in order. If the same agent name appears again in
    a later directory it is silently skipped -- including when the earlier,
    higher-priority directory's file for that name was invalid, so a lower-
    priority directory's valid file never shadows a higher-priority error.
    """
    decided_names: set[str] = set()
    result: list[AgentDefinition] = []
    for agents_dir in dirs:
        dir_errors: list[AgentDefinitionError] = []
        for agent_def in load_agents_from_dir(agents_dir, errors=dir_errors):
            if agent_def.name not in decided_names:
                decided_names.add(agent_def.name)
                result.append(agent_def)
            else:
                logger.debug(
                    f"Skipping duplicate agent '{agent_def.name}' from {agents_dir}"
                )
        decided_names.update(e.name for e in dir_errors if e.name)
        if errors is not None:
            errors.extend(dir_errors)
    return result


def discover_agents(
    project_dir: str | Path | None,
    *,
    include_project: bool = True,
    include_user: bool = True,
) -> list[AgentDefinition]:
    """Discover project/user file-based agents without registering them.

    Non-mutating counterpart to ``register_file_agents``: returns the discovered
    definitions with ``level``/``source`` set, leaving the global registry and
    recorded load errors untouched (mutation stays conversation-scoped).
    Built-ins live in ``openhands-tools`` (not an SDK dependency), so callers
    wanting them add ``discover_builtin_agents`` separately.

    Precedence matches ``register_file_agents``: project wins over user.

    Args:
        project_dir: Project directory to scan, or None to skip project agents.
        include_project: Include project-level agents.
        include_user: Include user-level agents.

    Returns:
        Definitions de-duplicated by name (first wins).
    """
    discovered: list[AgentDefinition] = []
    if include_project and project_dir is not None:
        discovered.extend(
            agent_def.model_copy(update={"level": "project"})
            for agent_def in load_project_agents(project_dir)
        )
    if include_user:
        discovered.extend(
            agent_def.model_copy(update={"level": "user"})
            for agent_def in load_user_agents()
        )

    seen_names: set[str] = set()
    result: list[AgentDefinition] = []
    for agent_def in discovered:
        if agent_def.name not in seen_names:
            seen_names.add(agent_def.name)
            result.append(agent_def)
    return result


def load_agents_from_dir(
    agents_dir: Path,
    root: Path | None = None,
    *,
    errors: list[AgentDefinitionError] | None = None,
) -> list[AgentDefinition]:
    """Scans a directory for Markdown-based agent definitions.

    Iterates through the top-level of the provided directory, attempting to load
    any `.md` files as AgentDefinitions. Note that README.md files are skipped
    by default.

    Args:
        agents_dir: The filesystem path to the directory containing agent files.
        root: If given, files that resolve outside this directory (e.g. through
            a symlink) are skipped. Plugins pass their root here.
        errors: If given, invalid ``condenser:`` mappings are appended here so
            the caller can pass them to ``record_definition_errors`` and a later
            ``get_agent_factory`` lookup raises the cause. Only registration does
            this; read-only callers such as ``discover_agents`` leave it unset.

    Returns:
        A list of successfully instantiated AgentDefinition objects.
        Returns an empty list if the directory does not exist or contains
        no valid agents.

    Note:
        Failures to load individual files do not halt loading. Most are logged as
        warnings; invalid ``condenser:`` mappings are logged as errors and, if
        ``errors`` is given, collected for a later lookup.
    """
    if not agents_dir.is_dir():
        return []

    definitions: list[AgentDefinition] = []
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
            definitions.append(agent_def)
            logger.debug(f"Loaded agent definition '{agent_def.name}' from {md_file}")
        except AgentDefinitionError as e:
            if errors is not None:
                errors.append(e)
            logger.error(f"Invalid agent definition in {md_file}: {e}")
        except Exception:
            logger.warning(
                f"Failed to load agent definition from {md_file}", exc_info=True
            )

    return definitions
