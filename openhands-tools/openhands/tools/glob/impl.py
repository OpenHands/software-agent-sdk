"""Glob tool executor implementation."""

# Use absolute import to avoid conflict with our local glob module
import glob as glob_module
import os
import stat
import subprocess
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from openhands.sdk.tool import ToolExecutor
from openhands.sdk.utils import sanitized_env


if TYPE_CHECKING:
    from openhands.sdk.conversation import LocalConversation
from openhands.tools.glob.definition import GlobAction, GlobObservation
from openhands.tools.utils import (
    _check_ripgrep_available,
    _log_ripgrep_fallback_warning,
)


_PAGE_SIZE = 100


def _page_files(paths: Iterable[str], offset: int) -> tuple[list[str], bool]:
    # Break mtime ties by path so re-running a search returns the same pages.
    ordered: list[tuple[int, str]] = []
    for path in paths:
        try:
            info = os.stat(path)
        except FileNotFoundError:
            continue
        if stat.S_ISREG(info.st_mode):
            ordered.append((-info.st_mtime_ns, path))
    ordered.sort()
    end = offset + _PAGE_SIZE
    return [path for _, path in ordered[offset:end]], len(ordered) > end


def _expand_braces(pattern: str) -> list[str]:
    """Expand ``{a,b}`` groups, which ripgrep's -g supports and glob does not."""
    start = pattern.find("{")
    if start == -1:
        return [pattern]
    # Split the first group on its top-level commas; nested groups are
    # expanded by the recursion.
    depth, options, option_start = 0, [], start + 1
    for end in range(start, len(pattern)):
        if pattern[end] == "{":
            depth += 1
        elif pattern[end] == "}":
            depth -= 1
            if depth == 0:
                break
        elif pattern[end] == "," and depth == 1:
            options.append(pattern[option_start:end])
            option_start = end + 1
    else:
        return [pattern]  # unbalanced: leave it to glob as-is
    options.append(pattern[option_start:end])
    head, tail = pattern[:start], pattern[end + 1 :]
    return [
        expanded
        for option in options
        for expanded in _expand_braces(head + option + tail)
    ]


class GlobExecutor(ToolExecutor[GlobAction, GlobObservation]):
    """Executor for glob pattern matching operations.

    This implementation prefers ripgrep for performance but falls back to
    Python's glob module if ripgrep is not available:
    - Primary: Uses rg --files to list all files, filters by glob pattern with -g flag
    - Fallback: Uses Python's glob.glob() for pattern matching
    """

    def __init__(self, working_dir: str):
        """Initialize the glob executor.

        Args:
            working_dir: The working directory to use as the base for searches
        """
        self.working_dir: Path = Path(working_dir).resolve()
        self._ripgrep_available: bool = _check_ripgrep_available()
        if not self._ripgrep_available:
            _log_ripgrep_fallback_warning("glob", "Python glob module")

    def is_parallel_safe(self) -> bool:
        """Whether the executor is safe for lock-free parallel execution.

        True when ripgrep is available (independent subprocesses).
        False for the Python glob fallback (process-global os.chdir()).
        """
        return self._ripgrep_available

    def __call__(
        self,
        action: GlobAction,
        conversation: "LocalConversation | None" = None,  # noqa: ARG002
    ) -> GlobObservation:
        """Execute glob pattern matching using ripgrep or fallback to Python glob.

        Args:
            action: The glob action containing pattern and optional path

        Returns:
            GlobObservation with matching files or error information
        """
        try:
            original_pattern = action.pattern  # Store original pattern for observation

            if action.path:
                search_path = Path(action.path).resolve()
                pattern = action.pattern
            else:
                extracted_path, pattern = self._extract_search_path_from_pattern(
                    action.pattern
                )
                search_path = (
                    extracted_path if extracted_path is not None else self.working_dir
                )

            if not search_path.is_dir():
                return GlobObservation.from_text(
                    text=f"Search path '{search_path}' is not a valid directory",
                    files=[],
                    pattern=original_pattern,
                    search_path=str(search_path),
                    is_error=True,
                )

            if self._ripgrep_available:
                files, truncated = self._execute_with_ripgrep(
                    pattern, search_path, action.offset
                )
            else:
                files, truncated = self._execute_with_glob(
                    pattern, search_path, action.offset
                )

            next_offset = action.offset + len(files) if truncated else None

            # Format content message
            if not files and action.offset:
                content = (
                    f"No more matching files for pattern '{original_pattern}' "
                    f"in directory '{search_path}'"
                )
            elif not files:
                content = (
                    f"No files found matching pattern '{original_pattern}' "
                    f"in directory '{search_path}'"
                )
            else:
                file_list = "\n".join(files)
                content = (
                    f"Found {len(files)} file(s) matching pattern "
                    f"'{original_pattern}' in '{search_path}':\n{file_list}"
                )
            if next_offset is not None:
                content += (
                    f"\n\n[More matches available. Repeat with offset={next_offset} "
                    "and the same pattern and path.]"
                )
            elif action.offset and files:
                content += "\n\n[No more matching files.]"

            return GlobObservation.from_text(
                text=content,
                files=files,
                pattern=original_pattern,
                search_path=str(search_path),
                truncated=truncated,
                next_offset=next_offset,
            )

        except Exception as e:
            # Determine search path for error reporting
            try:
                if action.path:
                    error_search_path = str(Path(action.path).resolve())
                else:
                    error_search_path = str(self.working_dir)
            except Exception:
                error_search_path = "unknown"

            return GlobObservation.from_text(
                text=str(e),
                files=[],
                pattern=action.pattern,
                search_path=error_search_path,
                is_error=True,
            )

    def _execute_with_ripgrep(
        self, pattern: str, search_path: Path, offset: int = 0
    ) -> tuple[list[str], bool]:
        """Use ripgrep to discover files and return the page starting at offset."""
        search_path = search_path.resolve()

        cmd = [
            "rg",
            "--files",
            "--null",
            str(search_path),
            "-g",
            pattern,
        ]

        # Execute ripgrep
        result = subprocess.run(
            cmd,
            capture_output=True,
            timeout=30,
            check=False,
            env=sanitized_env(),
        )

        names = (os.fsdecode(name) for name in result.stdout.split(b"\0") if name)
        paths, truncated = _page_files(names, offset)
        return [str(Path(path).resolve()) for path in paths], truncated

    def _execute_with_glob(
        self, pattern: str, search_path: Path, offset: int = 0
    ) -> tuple[list[str], bool]:
        """Use Python glob to discover files and return the page starting at offset."""
        search_path = search_path.resolve()

        # Change to search directory for glob to work correctly
        original_cwd = os.getcwd()
        try:
            os.chdir(search_path)

            # Ripgrep's -g flag is always recursive, so we need to make the pattern
            # recursive if it doesn't already contain **
            if "**" not in pattern:
                # Convert non-recursive patterns like "*.py" to "**/*.py"
                # to match ripgrep's recursive behavior
                pattern = f"**/{pattern}"

            # Use glob to find matching files
            matches = {
                match
                for expanded in _expand_braces(pattern)
                for match in glob_module.glob(expanded, recursive=True)
            }

            # Convert to absolute paths without resolving symlinks and sort by
            # modification time.
            return _page_files(
                (str((search_path / match).absolute()) for match in matches),
                offset,
            )
        finally:
            os.chdir(original_cwd)

    @staticmethod
    def _extract_search_path_from_pattern(pattern: str) -> tuple[Path | None, str]:
        """Extract search path and relative pattern from an absolute path pattern.

        This is needed because agents may send absolute path patterns like
        "/path/to/dir/**/*.py", but ripgrep's -g flag expects a search directory
        and a relative pattern separately. This function splits the absolute pattern
        into these two components.

        For relative patterns, returns (None, pattern) to indicate the caller should
        use its default working directory.

        Args:
            pattern: The glob pattern (may be absolute or relative)

        Returns:
            Tuple of (search_path, adjusted_pattern) where:
            - search_path: The directory to search in (None for relative patterns)
            - adjusted_pattern: The pattern relative to search_path

        Examples:
            >>> _extract_search_path_from_pattern("/path/to/dir/**/*.py")
            (Path("/path/to/dir"), "**/*.py")

            >>> _extract_search_path_from_pattern("/path/to/*.py")
            (Path("/path/to"), "*.py")

            >>> _extract_search_path_from_pattern("**/*.py")
            (None, "**/*.py")
        """
        if not pattern:
            return None, "**/*"

        # Expand ~ for user home directory
        pattern = os.path.expanduser(pattern)

        path_obj = Path(pattern)

        # Check if pattern is an absolute path. Keep POSIX-style absolute paths
        # working on Windows too, since agents often emit /tmp-style paths.
        if not pattern.startswith("/") and not path_obj.is_absolute():
            # Relative pattern - caller should use default working directory
            return None, pattern

        # Absolute path pattern - extract the base path
        parts = path_obj.parts

        # Find where the glob characters start using glob.has_magic()
        search_parts = []
        for part in parts:
            if glob_module.has_magic(part):
                break
            search_parts.append(part)

        if not search_parts:
            # Pattern starts with glob at root (e.g., "/*/*.py")
            search_path = Path("/")
            adjusted_pattern = pattern.lstrip("/")
        else:
            search_path = Path(*search_parts)
            # Get the remaining parts as the pattern
            remaining = parts[len(search_parts) :]
            adjusted_pattern = "/".join(remaining) if remaining else "**/*"

        return search_path.resolve(), adjusted_pattern
