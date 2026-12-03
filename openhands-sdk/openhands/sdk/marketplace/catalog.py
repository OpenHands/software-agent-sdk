"""Read the entries a marketplace repository ships.

Skills and plugins come from the repository's ``.plugin/marketplace.json``:

========== ==============================================================
skill      manifest entries that are plain skill folders, or ``<name>/SKILL.md``
           folders when the repository has no manifest
plugin     manifest plugin entries under ``./plugins/``, whose folder carries
           hooks or MCP servers, or that live in another repository outside
           its ``skills/`` folder
========== ==============================================================

Any other kind is read by a :class:`CatalogKindReader` the caller passes in. It
names the kind, the JSON files that hold its entries (a glob relative to the
repository root) and how one JSON object becomes an entry. A repository can
move a kind's files by declaring ``{"<kind>": "<glob>"}`` in
``.plugin/catalogs.json``. In a glob, ``*`` matches within one path segment and
``**`` matches any number of segments. Hidden files and folders, and folders
reached through a symlink, are never read.

:func:`load_catalog` fetches one registration and returns its entries;
:func:`read_catalog` reads a folder already on disk, without fetching. A bad
entry, or a whole file that cannot be read, is reported in ``errors`` and the
rest of the catalog is still returned; a source that cannot be fetched gives a
catalog with no entries and one error.
"""

import json
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path, PurePosixPath
from typing import Any, Final

from pydantic import BaseModel, Field, computed_field

from openhands.sdk.logger import get_logger
from openhands.sdk.marketplace.registration import MarketplaceRegistration
from openhands.sdk.marketplace.types import (
    MARKETPLACE_MANIFEST_DIRS,
    Marketplace,
    MarketplaceEntry,
    MarketplacePluginEntry,
    MarketplacePluginSource,
)
from openhands.sdk.plugin.fetch import fetch_plugin_with_resolution
from openhands.sdk.utils.redact import redact_url_credentials_in_text


logger = get_logger(__name__)

CATALOG_LAYOUT_FILE: Final[str] = "catalogs.json"
# Keeps matching a declared glob cheap whatever a repository writes.
_MAX_GLOB_SEGMENTS: Final[int] = 32

_PLUGINS_SOURCE_PREFIX: Final[str] = "./plugins/"
_PLUGINS_SUBPATH_PREFIX: Final[str] = "plugins/"
# Sources that name another repository; anything else is a path in this one.
_REMOTE_SOURCE: Final[re.Pattern[str]] = re.compile(
    r"^(github:|git@|(https?|ssh|git)://)"
)
# Files that make a marketplace folder run code when it is loaded as a plugin.
# A plugin manifest alone does not: OpenHands/extensions skills carry one too.
_CODE_MARKERS: Final[tuple[str, ...]] = ("hooks", "hooks.json", ".mcp.json")


class CatalogInstallSource(BaseModel):
    """Where to install an entry from, as the install endpoints take it."""

    source: str = Field(description="Git source, GitHub shorthand or local path")
    ref: str | None = Field(default=None, description="Branch, tag or commit")
    repo_path: str | None = Field(
        default=None, description="Folder of the entry inside the repository"
    )


class CatalogEntry(BaseModel):
    """One installable resource listed by a marketplace."""

    kind: str = Field(description="'skill', 'plugin' or a kind a reader adds")
    name: str = Field(description="Identifier within its kind and marketplace")
    marketplace: str = Field(description="Name of the marketplace registration")
    title: str = Field(description="Display name; equals name when none is given")
    description: str | None = None
    tags: list[str] = Field(default_factory=list)
    version: str | None = None
    runs_code: bool = Field(
        description="Whether installing or loading the entry brings content "
        "that runs on the host"
    )
    install_source: CatalogInstallSource | None = Field(
        default=None, description="Install coordinates, for entries made of files"
    )
    requires: list[str] = Field(
        default_factory=list, description="Ids of what the entry needs connected"
    )
    manifest: dict[str, Any] | None = Field(
        default=None,
        description="The entry's own catalog JSON, unchanged, for kinds whose "
        "install forms read it",
    )

    @computed_field
    @property
    def id(self) -> str:
        """``kind:name@marketplace``, unique across a combined catalog."""
        return f"{self.kind}:{self.name}@{self.marketplace}"


class CatalogError(BaseModel):
    """Something in a marketplace that could not be read."""

    marketplace: str
    kind: str | None = None
    entry: str | None = Field(
        default=None,
        description="Entry name or file; None for the whole source or kind",
    )
    message: str


class MarketplaceCatalog(BaseModel):
    """Entries and errors of one marketplace at one commit."""

    marketplace: str
    resolved_ref: str | None = Field(
        default=None, description="Commit that was read; None for local sources"
    )
    entries: list[CatalogEntry] = Field(default_factory=list)
    errors: list[CatalogError] = Field(default_factory=list)


@dataclass(frozen=True, slots=True)
class CatalogContext:
    """What a :class:`CatalogKindReader` gets about the marketplace it reads."""

    kind: str
    marketplace: str
    install_source: Callable[[str], CatalogInstallSource | None]
    """Install coordinates of a path in the repository; None for anything else,
    including another repository's URL."""


@dataclass(frozen=True, slots=True)
class CatalogKindReader:
    """Reads one kind of entry from JSON files in a marketplace repository."""

    kind: str
    pattern: str
    """Glob of the files, relative to the repository root. Each file holds one
    JSON object or a list of them; a repository can declare another glob."""
    read: Callable[[dict[str, Any], CatalogContext], CatalogEntry]
    """Turns one JSON object into an entry; raises ValueError to reject it."""


def is_plugin_source(raw_source: str | MarketplacePluginSource) -> bool:
    """Whether a manifest entry's raw source points under ``plugins/``.

    Must run on the raw source, before ``Marketplace.resolve_plugin_source``
    turns a relative path into an absolute one.
    """
    if isinstance(raw_source, str):
        return raw_source.startswith(_PLUGINS_SOURCE_PREFIX)
    return (raw_source.path or "").startswith(_PLUGINS_SUBPATH_PREFIX)


def load_catalog(
    registration: MarketplaceRegistration,
    cache_dir: Path | None = None,
    update: bool = True,
    readers: Sequence[CatalogKindReader] = (),
) -> MarketplaceCatalog:
    """Fetch a registration and list every entry it ships.

    Never raises for content problems: a source that cannot be fetched gives
    one error and no entries.
    """
    try:
        root, resolved_ref = fetch_plugin_with_resolution(
            source=registration.source,
            cache_dir=cache_dir,
            ref=registration.ref,
            update=update,
            repo_path=registration.repo_path,
        )
    except Exception as error:
        message = redact_url_credentials_in_text(str(error))
        logger.warning(
            "Failed to fetch marketplace '%s': %s", registration.name, message
        )
        return MarketplaceCatalog(
            marketplace=registration.name,
            errors=[CatalogError(marketplace=registration.name, message=message)],
        )
    return read_catalog(registration, root, resolved_ref, readers)


def read_catalog(
    registration: MarketplaceRegistration,
    root: Path,
    resolved_ref: str | None = None,
    readers: Sequence[CatalogKindReader] = (),
) -> MarketplaceCatalog:
    """List every entry of a marketplace that is already on disk at ``root``.

    With ``resolved_ref``, ``root`` is a checkout of the registration's Git
    source and entries install from that source. Without it, entries install
    from ``root`` itself, so any folder with this layout can be read, such as a
    catalog generated from another backend. Never raises for content problems.
    """
    reader = _CatalogReader(registration, root, resolved_ref)
    reader.read_manifest_entries()
    reader.read_kinds(readers)
    return MarketplaceCatalog(
        marketplace=registration.name,
        resolved_ref=resolved_ref,
        entries=reader.entries,
        errors=reader.errors,
    )


class _CatalogReader:
    def __init__(
        self,
        registration: MarketplaceRegistration,
        root: Path,
        resolved_ref: str | None,
    ) -> None:
        self.registration = registration
        self.root = root
        # fetch_plugin_with_resolution gives no commit for local sources.
        self.is_local = resolved_ref is None
        self.entries: list[CatalogEntry] = []
        self.errors: list[CatalogError] = []
        self._ids: set[str] = set()
        self._files: list[str] | None = None

    # -- skills and plugins -------------------------------------------------

    def read_manifest_entries(self) -> None:
        try:
            marketplace = Marketplace.load(self.root)
        except FileNotFoundError:
            marketplace = Marketplace.from_skills_dir(self.root, self.registration.name)
        except (ValueError, RecursionError) as error:
            self._error(None, None, f"Invalid marketplace manifest: {error}")
            return

        names: set[str] = set()
        for plugin in marketplace.plugins:
            names.add(plugin.name)
            self._add_manifest_entry(marketplace, plugin)
        for skill in marketplace.skills:
            if skill.name in names:
                continue
            self._add_manifest_entry(marketplace, skill)

    def _add_manifest_entry(
        self,
        marketplace: Marketplace,
        entry: MarketplaceEntry | MarketplacePluginEntry,
    ) -> None:
        if isinstance(entry, MarketplacePluginEntry):
            try:
                source, ref, repo_path = marketplace.resolve_plugin_source(entry)
            except ValueError as error:
                self._error(None, entry.name, str(error))
                return
        else:
            source, ref, repo_path = entry.source, None, None
        install_source, folder = self._install_source(source, ref, repo_path)
        if install_source is None:
            self._error(None, entry.name, f"Source '{source}' is outside the repo")
            return

        is_plugin = isinstance(entry, MarketplacePluginEntry) and (
            is_plugin_source(entry.source)
            or (folder is not None and _folder_runs_code(folder))
            or (folder is None and not _is_skills_subpath(repo_path))
        )
        tags = [entry.category] if entry.category else []
        if isinstance(entry, MarketplacePluginEntry):
            tags += [*entry.keywords, *entry.tags]
        self._add(
            CatalogEntry(
                kind="plugin" if is_plugin else "skill",
                name=entry.name,
                marketplace=self.registration.name,
                title=entry.name,
                description=entry.description,
                tags=list(dict.fromkeys(tags)),
                version=entry.version,
                runs_code=is_plugin,
                install_source=install_source,
            )
        )

    def _install_source(
        self, source: str, ref: str | None, repo_path: str | None
    ) -> tuple[CatalogInstallSource | None, Path | None]:
        """Install coordinates, and the entry's folder when it is in this copy."""
        path = Path(source)
        if not path.is_absolute():
            path = self.root / source
        if ref is None and repo_path is None and not _REMOTE_SOURCE.match(source):
            if "://" in source:  # file:// and other schemes point outside
                return None, None
            folder = _resolve(path)
            if folder is None or not self._inside(folder):
                return None, None
            if self.is_local:
                return CatalogInstallSource(source=str(folder)), folder
            relative = folder.relative_to(self.root.resolve()).as_posix()
            return (
                CatalogInstallSource(
                    source=self.registration.source,
                    ref=self.registration.ref,
                    repo_path=_join(self.registration.repo_path, relative),
                ),
                folder,
            )
        # A structured source pointing at another repository.
        return CatalogInstallSource(source=source, ref=ref, repo_path=repo_path), None

    # -- kinds read by a CatalogKindReader ----------------------------------

    def read_kinds(self, readers: Sequence[CatalogKindReader]) -> None:
        declared = self._declared_patterns()
        known = {reader.kind for reader in readers}
        for kind in sorted(declared.keys() - known):
            self._error(kind, None, "No reader for this kind")
        for reader in readers:
            self._read_kind(reader, declared.get(reader.kind, reader.pattern))

    def _declared_patterns(self) -> dict[str, str]:
        """The repository's own ``{kind: glob}``, from ``catalogs.json``."""
        for directory in MARKETPLACE_MANIFEST_DIRS:
            file = self.root / directory / CATALOG_LAYOUT_FILE
            if file.is_file():
                break
        else:
            return {}
        data = self._read_json(file, None)
        if data is None:
            return {}
        if not isinstance(data, dict):
            self._error(None, self._relative(file), "Expected a JSON object")
            return {}
        patterns: dict[str, str] = {}
        for kind, pattern in data.items():
            if _is_relative_glob(pattern):
                patterns[kind] = pattern
            else:
                self._error(kind, self._relative(file), f"Invalid glob {pattern!r}")
        return patterns

    def _read_kind(self, reader: CatalogKindReader, pattern: str) -> None:
        if not _is_relative_glob(pattern):
            self._error(reader.kind, None, f"Invalid glob {pattern!r}")
            return
        segments = pattern.split("/")
        context = CatalogContext(
            kind=reader.kind,
            marketplace=self.registration.name,
            install_source=self._repo_install_source,
        )
        for relative in self._repo_files():
            if not _glob_matches(segments, relative.split("/")):
                continue
            file = self.root / relative
            if self._inside(file) and not file.is_file():
                continue  # a FIFO or socket in a local folder
            data = self._read_json(file, reader.kind)
            if data is None:
                continue
            items = data if isinstance(data, list) else [data]
            for index, item in enumerate(items):
                where = self._relative(file)
                if isinstance(data, list):
                    where = f"{where}[{index}]"
                if not isinstance(item, dict):
                    self._error(reader.kind, where, "Expected a JSON object")
                    continue
                try:
                    entry = reader.read(item, context)
                except ValueError as error:
                    self._error(reader.kind, where, str(error))
                    continue
                self._add(entry)

    def _repo_files(self) -> list[str]:
        """Sorted ``/``-separated paths of the files a glob may match.

        Hidden files and folders are skipped and symlinked folders are not
        entered, so the walk stays inside the repository and linear in its size.
        """
        if self._files is None:
            files: list[str] = []
            for top, folders, names in os.walk(self.root):
                folders[:] = [name for name in folders if not name.startswith(".")]
                base = PurePosixPath(Path(top).relative_to(self.root).as_posix())
                files += [
                    (base / name).as_posix()
                    for name in names
                    if not name.startswith(".")
                ]
            self._files = sorted(files)
        return self._files

    def _repo_install_source(self, source: str) -> CatalogInstallSource | None:
        if _REMOTE_SOURCE.match(source):
            return None
        return self._install_source(source, None, None)[0]

    # -- helpers ------------------------------------------------------------

    def _add(self, entry: CatalogEntry) -> None:
        if entry.id in self._ids:
            self._error(entry.kind, entry.name, "Listed more than once")
            return
        self._ids.add(entry.id)
        self.entries.append(entry)

    def _inside(self, path: Path) -> bool:
        """Whether ``path`` resolves (symlinks included) inside this copy."""
        resolved = _resolve(path)
        return resolved is not None and resolved.is_relative_to(self.root.resolve())

    def _relative(self, path: Path) -> str:
        return path.relative_to(self.root).as_posix()

    def _read_json(self, file: Path, kind: str | None) -> Any:
        """The file's JSON, or None after reporting why it cannot be read."""
        if not self._inside(file):
            self._error(kind, self._relative(file), "File is outside the repo")
            return None
        try:
            return json.loads(file.read_text(encoding="utf-8"))
        # ValueError covers bad UTF-8, bad JSON and integers Python refuses.
        except (OSError, ValueError, RecursionError) as error:
            self._error(kind, self._relative(file), f"Cannot read JSON: {error}")
            return None

    def _error(self, kind: str | None, entry: str | None, message: str) -> None:
        self.errors.append(
            CatalogError(
                marketplace=self.registration.name,
                kind=kind,
                entry=entry,
                message=message,
            )
        )


def _is_relative_glob(pattern: object) -> bool:
    """A ``/``-separated glob below the repository root, matched by name only."""
    if not isinstance(pattern, str) or not pattern.strip():
        return False
    segments = pattern.split("/")
    return len(segments) <= _MAX_GLOB_SEGMENTS and all(
        segment not in ("", ".", "..") for segment in segments
    )


def _glob_matches(pattern: list[str], path: list[str]) -> bool:
    """Whether ``path`` matches ``pattern``, segment by segment.

    ``**`` matches zero or more segments; any other segment is an
    ``fnmatch`` pattern for exactly one. Runs in ``len(pattern) * len(path)``.
    """

    def skip_globstars(states: set[int]) -> set[int]:
        reached = set(states)
        for index in sorted(states):
            while index < len(pattern) and pattern[index] == "**":
                index += 1
                reached.add(index)
        return reached

    states = skip_globstars({0})
    for segment in path:
        following: set[int] = set()
        for index in states:
            if index == len(pattern):
                continue
            if pattern[index] == "**":
                following.add(index)
            elif fnmatchcase(segment, pattern[index]):
                following.add(index + 1)
        states = skip_globstars(following)
        if not states:
            return False
    return len(pattern) in states


def _resolve(path: Path) -> Path | None:
    """``path`` with symlinks followed; None for a symlink loop.

    Python 3.12 raises on a loop; 3.13 returns a path that is still a symlink.
    """
    try:
        resolved = path.resolve()
    except (OSError, RuntimeError):
        return None
    return None if resolved.is_symlink() else resolved


def _folder_runs_code(folder: Path) -> bool:
    return folder.is_dir() and any(
        (folder / marker).exists() for marker in _CODE_MARKERS
    )


def _is_skills_subpath(repo_path: str | None) -> bool:
    return (repo_path or "").startswith("skills/")


def _join(base: str | None, relative: str) -> str | None:
    """``repo_path`` of an entry; None when it is the repository root itself."""
    joined = str(PurePosixPath(base or ".", relative))
    return None if joined == "." else joined
