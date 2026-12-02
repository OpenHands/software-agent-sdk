"""Read every kind of Customize resource a marketplace repository ships.

A marketplace repository laid out like ``OpenHands/extensions`` can ship five
kinds of entries:

========== ==============================================================
skill      ``.plugin/marketplace.json`` entries that are plain skill folders,
           or ``<name>/SKILL.md`` folders when the repository has no manifest
plugin     ``.plugin/marketplace.json`` entries under ``./plugins/``, or whose
           folder carries a plugin manifest, hooks or MCP servers
mcp        ``integrations/catalog/*.json``
app        ``apps/catalog.json``
automation ``automations/catalog/*/manifest.json``
========== ==============================================================

:func:`load_catalog` fetches one registration and returns its entries;
:func:`read_catalog` reads a folder already on disk, without fetching. A bad
entry, or a whole kind that cannot be read, is reported in ``errors`` and the
rest of the catalog is still returned; a source that cannot be fetched gives a
catalog with no entries and one error.
"""

import json
import re
from pathlib import Path, PurePosixPath
from typing import Any, Final, Literal

from pydantic import BaseModel, Field, computed_field

from openhands.sdk.logger import get_logger
from openhands.sdk.marketplace.registration import MarketplaceRegistration
from openhands.sdk.marketplace.types import (
    Marketplace,
    MarketplaceEntry,
    MarketplacePluginEntry,
    MarketplacePluginSource,
)
from openhands.sdk.plugin.fetch import fetch_plugin_with_resolution
from openhands.sdk.utils.redact import redact_url_credentials_in_text


logger = get_logger(__name__)

CatalogKind = Literal["skill", "plugin", "mcp", "app", "automation"]

INTEGRATIONS_CATALOG_DIR: Final[str] = "integrations/catalog"
APPS_CATALOG_FILE: Final[str] = "apps/catalog.json"
AUTOMATIONS_CATALOG_DIR: Final[str] = "automations/catalog"
AUTOMATION_MANIFEST_FILE: Final[str] = "manifest.json"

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

    kind: CatalogKind
    name: str = Field(description="Identifier within its kind and marketplace")
    marketplace: str = Field(description="Name of the marketplace registration")
    title: str = Field(description="Display name; equals name when none is given")
    description: str | None = None
    tags: list[str] = Field(default_factory=list)
    version: str | None = None
    runs_code: bool = Field(
        description=(
            "Whether installing or loading the entry brings content that runs "
            "on the host: plugin hooks or MCP servers, a stdio MCP command, an "
            "App bundle, or automation bundle files."
        )
    )
    install_source: CatalogInstallSource | None = Field(
        default=None,
        description="Install coordinates for skills, plugins and Apps",
    )
    requires: list[str] = Field(
        default_factory=list,
        description="Automation templates: integration ids they need connected",
    )
    manifest: dict[str, Any] | None = Field(
        default=None,
        description=(
            "The entry's own catalog JSON, unchanged, for MCP servers, Apps and "
            "automation templates, whose install forms read it"
        ),
    )

    @computed_field
    @property
    def id(self) -> str:
        """``kind:name@marketplace``, unique across a combined catalog."""
        return f"{self.kind}:{self.name}@{self.marketplace}"


class CatalogError(BaseModel):
    """Something in a marketplace that could not be read."""

    marketplace: str
    kind: CatalogKind | None = None
    entry: str | None = Field(
        default=None, description="Entry name or file; None for the whole source"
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
    return read_catalog(registration, root, resolved_ref)


def read_catalog(
    registration: MarketplaceRegistration,
    root: Path,
    resolved_ref: str | None = None,
) -> MarketplaceCatalog:
    """List every entry of a marketplace that is already on disk at ``root``.

    With ``resolved_ref``, ``root`` is a checkout of the registration's Git
    source and entries install from that source. Without it, entries install
    from ``root`` itself, so any folder with this layout can be read, such as a
    catalog generated from another backend. Never raises for content problems.
    """
    reader = _CatalogReader(registration, root, resolved_ref)
    reader.read_manifest_entries()
    reader.read_integrations()
    reader.read_apps()
    reader.read_automations()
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

    # -- skills and plugins -------------------------------------------------

    def read_manifest_entries(self) -> None:
        try:
            marketplace = Marketplace.load(self.root)
        except FileNotFoundError:
            marketplace = Marketplace.from_skills_dir(self.root, self.registration.name)
        except ValueError as error:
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
        self.entries.append(
            CatalogEntry(
                kind="plugin" if is_plugin else "skill",
                name=entry.name,
                marketplace=self.registration.name,
                title=entry.name,
                description=entry.description,
                tags=_unique(tags),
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
            folder = path.resolve()
            if not self._inside(folder):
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

    # -- MCP servers --------------------------------------------------------

    def read_integrations(self) -> None:
        directory = self.root / INTEGRATIONS_CATALOG_DIR
        if not directory.is_dir():
            return
        for file in sorted(directory.glob("*.json")):
            if not self._inside(file):
                self._error("mcp", file.name, "File is outside the repo")
                continue
            data = self._read_object(file, "mcp", file.name)
            if data is None:
                continue
            entry_id = data.get("id")
            if not isinstance(entry_id, str) or not entry_id:
                self._error("mcp", file.name, "Missing 'id'")
                continue
            stdio = any(
                _dict(_dict(option).get("transport")).get("kind") == "stdio"
                for option in _list(data.get("connectionOptions"))
            )
            self.entries.append(
                CatalogEntry(
                    kind="mcp",
                    name=entry_id,
                    marketplace=self.registration.name,
                    title=_text(data.get("name")) or entry_id,
                    description=_text(data.get("description")),
                    tags=_unique(
                        [
                            *_strings(data.get("categories")),
                            *_strings(data.get("keywords")),
                        ]
                    ),
                    runs_code=stdio,
                    manifest=data,
                )
            )

    # -- Apps ---------------------------------------------------------------

    def read_apps(self) -> None:
        file = self.root / APPS_CATALOG_FILE
        if not file.is_file():
            return
        if not self._inside(file):
            self._error("app", APPS_CATALOG_FILE, "File is outside the repo")
            return
        data = self._read_json(file, "app")
        if data is None:
            return
        if not isinstance(data, list):
            self._error("app", APPS_CATALOG_FILE, "Expected a list of Apps")
            return
        for item in data:
            if not isinstance(item, dict):
                self._error("app", APPS_CATALOG_FILE, "Expected an object")
                continue
            entry_id = item.get("id")
            source = item.get("source")
            if not isinstance(entry_id, str) or not isinstance(source, str):
                self._error("app", str(entry_id or "?"), "Missing 'id' or 'source'")
                continue
            install_source, _ = self._install_source(source, None, None)
            if install_source is None:
                self._error("app", entry_id, f"Source '{source}' is outside the repo")
                continue
            self.entries.append(
                CatalogEntry(
                    kind="app",
                    name=entry_id,
                    marketplace=self.registration.name,
                    title=_text(item.get("name")) or entry_id,
                    description=_text(item.get("description")),
                    tags=["beta"] if item.get("beta") is True else [],
                    runs_code=True,
                    install_source=install_source,
                    manifest=item,
                )
            )

    # -- automation templates -----------------------------------------------

    def read_automations(self) -> None:
        directory = self.root / AUTOMATIONS_CATALOG_DIR
        if not directory.is_dir():
            return
        for folder in sorted(p for p in directory.iterdir() if p.is_dir()):
            file = folder / AUTOMATION_MANIFEST_FILE
            if not file.is_file():
                continue
            if not self._inside(file):
                self._error("automation", folder.name, "File is outside the repo")
                continue
            data = self._read_object(file, "automation", folder.name)
            if data is None:
                continue
            entry_id = data.get("id")
            if not isinstance(entry_id, str) or not entry_id:
                self._error("automation", folder.name, "Missing 'id'")
                continue
            requires = _dict(data.get("requires"))
            self.entries.append(
                CatalogEntry(
                    kind="automation",
                    name=entry_id,
                    marketplace=self.registration.name,
                    title=_text(data.get("name")) or entry_id,
                    description=_text(data.get("description")),
                    tags=_strings([data.get("category")]),
                    # Templates ship bundle files that the automation service
                    # runs, packed from the repository the template comes from.
                    runs_code=True,
                    requires=_unique(
                        [
                            *_dict(requires.get("integrations")),
                            *_strings(requires.get("builtInIntegrations")),
                        ]
                    ),
                    manifest=data,
                )
            )

    # -- helpers ------------------------------------------------------------

    def _inside(self, path: Path) -> bool:
        """Whether ``path`` resolves (symlinks included) inside this copy."""
        return path.resolve().is_relative_to(self.root.resolve())

    def _read_json(self, file: Path, kind: CatalogKind) -> Any:
        try:
            return json.loads(file.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
            self._error(kind, file.name, f"Cannot read JSON: {error}")
            return None

    def _read_object(
        self, file: Path, kind: CatalogKind, entry: str
    ) -> dict[str, Any] | None:
        """The file's JSON object, or None after reporting why it is not one."""
        data = self._read_json(file, kind)
        if data is not None and not isinstance(data, dict):
            self._error(kind, entry, "Expected a JSON object")
            return None
        return data

    def _error(self, kind: CatalogKind | None, entry: str | None, message: str) -> None:
        self.errors.append(
            CatalogError(
                marketplace=self.registration.name,
                kind=kind,
                entry=entry,
                message=message,
            )
        )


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


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _dict(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _strings(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str) and item]


def _unique(values: list[str]) -> list[str]:
    return list(dict.fromkeys(values))
