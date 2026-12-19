"""Grep tool executor implementation."""

import fnmatch
import os
import re
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import TYPE_CHECKING

from openhands.sdk.logger import get_logger
from openhands.sdk.tool import ToolExecutor
from openhands.sdk.utils import sanitized_env


if TYPE_CHECKING:
    from openhands.sdk.conversation import LocalConversation
from openhands.tools.glob.impl import _expand_braces
from openhands.tools.grep.definition import GrepAction, GrepObservation
from openhands.tools.utils import (
    _check_grep_available,
    _check_ripgrep_available,
    _log_ripgrep_fallback_warning,
)


logger = get_logger(__name__)


class GrepExecutor(ToolExecutor[GrepAction, GrepObservation]):
    """Executor for grep content search operations.

    This implementation prefers ripgrep for performance, falls back to the
    system grep binary when available, and finally uses a Python recursive
    search when no grep binary is installed.
    """

    _MAX_MATCHES = 100

    def __init__(self, working_dir: str):
        """Initialize the grep executor.

        Args:
            working_dir: The working directory to use as the base for searches
        """
        self.working_dir: Path = Path(working_dir).resolve()
        self._search_backend = self._select_search_backend()

        if self._search_backend == "grep":
            _log_ripgrep_fallback_warning("grep", "system grep")
        elif self._search_backend == "python":
            _log_ripgrep_fallback_warning("grep", "system grep, then Python search")

    def _select_search_backend(self) -> str:
        if _check_ripgrep_available():
            return "ripgrep"
        if _check_grep_available():
            return "grep"
        return "python"

    def __call__(
        self,
        action: GrepAction,
        conversation: "LocalConversation | None" = None,  # noqa: ARG002
    ) -> GrepObservation:
        """Execute grep content search using the best available backend."""
        try:
            if action.path:
                search_path = Path(action.path).resolve()
                if not (search_path.is_file() or search_path.is_dir()):
                    return GrepObservation.from_text(
                        text=(
                            f"Search path '{action.path}' is not a valid "
                            "file or directory"
                        ),
                        matches=[],
                        pattern=action.pattern,
                        search_path=str(search_path),
                        include_pattern=action.include,
                        is_error=True,
                    )
            else:
                search_path = self.working_dir

            try:
                regex = re.compile(action.pattern, re.IGNORECASE)
            except re.error as e:
                return GrepObservation.from_text(
                    text=f"Invalid regex pattern: {e}",
                    matches=[],
                    pattern=action.pattern,
                    search_path=str(search_path),
                    include_pattern=action.include,
                    is_error=True,
                )

            if self._search_backend == "ripgrep":
                return self._execute_with_ripgrep(action, search_path)
            if self._search_backend == "grep":
                return self._execute_with_system_grep(action, search_path)
            return self._execute_with_python_search(action, search_path, regex)

        except Exception as e:
            try:
                if action.path:
                    error_search_path = str(Path(action.path).resolve())
                else:
                    error_search_path = str(self.working_dir)
            except Exception:
                error_search_path = "unknown"

            return GrepObservation.from_text(
                text=str(e),
                matches=[],
                pattern=action.pattern,
                search_path=error_search_path,
                include_pattern=action.include,
                is_error=True,
            )

    def _format_output(
        self,
        matches: list[str],
        pattern: str,
        search_path: Path,
        include_pattern: str | None,
        truncated: bool,
    ) -> str:
        """Format the grep observation output message."""
        include_info = f" (filtered by '{include_pattern}')" if include_pattern else ""
        if not matches:
            if search_path.is_file():
                return (
                    f"No matches for '{pattern}' in file '{search_path}'{include_info}"
                )
            return (
                f"No files found containing pattern '{pattern}' "
                f"in directory '{search_path}'{include_info}"
            )

        file_list = "\n".join(matches)
        output = (
            f"Found {len(matches)} file(s) containing pattern "
            f"'{pattern}' in '{search_path}'{include_info}:\n{file_list}"
        )
        if truncated:
            output += (
                "\n\n[Results truncated to first 100 files. "
                "Consider using a more specific pattern.]"
            )
        return output

    def _path_matches_filters(
        self,
        path: Path,
        search_path: Path,
        include_pattern: str | None,
    ) -> bool:
        """Return whether a matched path should be surfaced to the user."""
        try:
            relative_parts = path.resolve().relative_to(search_path.resolve()).parts
        except ValueError:
            relative_parts = (path.name,)

        if any(part.startswith(".") for part in relative_parts[:-1]):
            return False

        filename = relative_parts[-1] if relative_parts else path.name
        if include_pattern:
            return any(
                self._match_include_pattern(relative_parts, pattern)
                for pattern in _expand_braces(include_pattern)
            )
        return not relative_parts or not filename.startswith(".")

    @staticmethod
    def _match_include_pattern(
        relative_parts: tuple[str, ...],
        pattern: str,
    ) -> bool:
        """Match a relative path against an include glob.

        Patterns without a slash match the basename anywhere, matching
        ``rg -g``. Patterns with slashes are matched against the path relative
        to the search root, with ``**`` spanning any number of directories.
        """
        if "/" not in pattern:
            filename = relative_parts[-1] if relative_parts else ""
            return fnmatch.fnmatch(filename, pattern)

        pattern_parts = [part for part in pattern.split("/") if part not in ("", ".")]
        return GrepExecutor._match_path_parts(list(relative_parts), pattern_parts)

    @staticmethod
    def _match_path_parts(parts: list[str], pattern_parts: list[str]) -> bool:
        part_count, pattern_count = len(parts), len(pattern_parts)
        matches = [[False] * (pattern_count + 1) for _ in range(part_count + 1)]
        matches[part_count][pattern_count] = True
        for part_index in range(part_count, -1, -1):
            for pattern_index in range(pattern_count, -1, -1):
                if part_index == part_count and pattern_index == pattern_count:
                    continue
                if (
                    pattern_index < pattern_count
                    and pattern_parts[pattern_index] == "**"
                ):
                    if pattern_index == pattern_count - 1:
                        # A trailing ** matches contents below the prefix, not
                        # the prefix itself.
                        matches[part_index][pattern_index] = part_index < part_count
                    else:
                        matches[part_index][pattern_index] = matches[part_index][
                            pattern_index + 1
                        ] or (
                            part_index < part_count
                            and matches[part_index + 1][pattern_index]
                        )
                elif (
                    part_index < part_count
                    and pattern_index < pattern_count
                    and fnmatch.fnmatch(parts[part_index], pattern_parts[pattern_index])
                ):
                    matches[part_index][pattern_index] = matches[part_index + 1][
                        pattern_index + 1
                    ]
        return matches[0][0]

    def _match_mtime(self, path: Path) -> float:
        """Return a sortable modification time for matched paths."""
        try:
            return path.stat().st_mtime
        except OSError:
            return float("-inf")

    def _finalize_matches(
        self,
        matches: list[Path],
        search_path: Path,
        include_pattern: str | None,
    ) -> tuple[list[str], bool]:
        """Filter, sort, and truncate raw match paths."""
        unique_matches: dict[str, Path] = {}
        for match in matches:
            try:
                resolved = match.resolve()
            except OSError:
                continue
            if not self._path_matches_filters(resolved, search_path, include_pattern):
                continue
            unique_matches[str(resolved)] = resolved

        sorted_matches = sorted(
            unique_matches.values(),
            key=self._match_mtime,
            reverse=True,
        )
        truncated = len(sorted_matches) > self._MAX_MATCHES
        return [str(path) for path in sorted_matches[: self._MAX_MATCHES]], truncated

    def _build_observation(
        self,
        action: GrepAction,
        search_path: Path,
        matches: list[Path],
    ) -> GrepObservation:
        formatted_matches, truncated = self._finalize_matches(
            matches,
            search_path,
            action.include,
        )
        output = self._format_output(
            matches=formatted_matches,
            pattern=action.pattern,
            search_path=search_path,
            include_pattern=action.include,
            truncated=truncated,
        )
        return GrepObservation.from_text(
            text=output,
            matches=formatted_matches,
            pattern=action.pattern,
            search_path=str(search_path),
            include_pattern=action.include,
            truncated=truncated,
        )

    def _execute_with_ripgrep(
        self, action: GrepAction, search_path: Path
    ) -> GrepObservation:
        """Execute grep content search using ripgrep."""
        cmd = [
            "rg",
            "-l",
            "-i",
            # -e keeps a pattern that starts with "-" from being read as a flag.
            "-e",
            action.pattern,
            str(search_path),
            "--sortr=modified",
        ]
        if action.include and "/" not in action.include:
            # rg matches -g against the absolute path it prints, so path-bearing
            # patterns are applied by _finalize_matches instead.
            cmd.extend(["-g", action.include])

        return self._execute_with_binary(action, search_path, cmd)

    def _execute_with_system_grep(
        self, action: GrepAction, search_path: Path
    ) -> GrepObservation:
        """Execute grep content search using the system grep binary."""
        cmd = [
            "grep",
            "-R",
            "-I",
            "-l",
            "-i",
            "-E",
            "-e",
            action.pattern,
            str(search_path),
        ]
        return self._execute_with_binary(action, search_path, cmd)

    def _execute_with_binary(
        self, action: GrepAction, search_path: Path, cmd: list[str]
    ) -> GrepObservation:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env=sanitized_env(),
        )
        if result.returncode not in (0, 1):
            logger.warning(
                "%s failed with exit code %s; falling back to Python search",
                cmd[0],
                result.returncode,
            )
            return self._execute_with_python_search(action, search_path)

        if search_path.is_file():
            matches = [search_path] if result.returncode == 0 else []
        else:
            matches = [Path(line) for line in result.stdout.splitlines() if line]

        return self._build_observation(action, search_path, matches)

    def _iter_search_files(self, search_path: Path) -> Iterator[Path]:
        if search_path.is_file():
            yield search_path
            return

        for root, dirs, files in os.walk(search_path):
            dirs[:] = [name for name in dirs if not name.startswith(".")]
            for filename in files:
                yield Path(root) / filename

    def _execute_with_python_search(
        self,
        action: GrepAction,
        search_path: Path,
        regex: re.Pattern[str] | None = None,
    ) -> GrepObservation:
        """Execute grep content search using Python file walking."""
        compiled_regex = regex or re.compile(action.pattern, re.IGNORECASE)
        matches: list[Path] = []
        for file_path in self._iter_search_files(search_path):
            if not self._path_matches_filters(file_path, search_path, action.include):
                continue

            try:
                content = file_path.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            if compiled_regex.search(content):
                matches.append(file_path)

        return self._build_observation(action, search_path, matches)
