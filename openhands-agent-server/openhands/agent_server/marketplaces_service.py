"""Marketplace sources and their combined catalog for this agent-server.

Two scopes exist on a local agent-server:

- ``instance``: the default OpenHands extensions marketplace (read from
  ``EXTENSIONS_PATH`` when set, so it works offline) plus any operator entries
  in ``OH_REGISTERED_MARKETPLACES``. Trusted; they cannot be removed here.
- ``personal``: marketplaces the user added, stored in ``PersistedSettings``.

Catalogs are fetched with :func:`openhands.sdk.marketplace.catalog.load_catalog`
and kept in memory until the source is refreshed or changed.
"""

import os
import threading
from collections import Counter
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Final, Literal, get_args
from urllib.parse import urlsplit

from pydantic import BaseModel, Field

from openhands.agent_server.config import Config
from openhands.agent_server.marketplaces_catalog import CATALOG_READERS, CatalogKind
from openhands.agent_server.marketplaces_composition import (
    MarketplaceScope,
    ScopedMarketplace,
    compose_marketplaces,
)
from openhands.agent_server.persistence import (
    PersistedSettings,
)
from openhands.sdk.extensions.fetch import (
    ExtensionFetchError,
    SourceType,
    parse_extension_source,
)
from openhands.sdk.logger import get_logger
from openhands.sdk.marketplace import MarketplaceRegistration
from openhands.sdk.marketplace.catalog import (
    CatalogEntry,
    CatalogError,
    MarketplaceCatalog,
    load_catalog,
)
from openhands.sdk.mcp.config import MCPServer
from openhands.sdk.plugin.strict_fetch import expand_plugin_source
from openhands.sdk.skills.skill import (
    PUBLIC_SKILLS_PATH_ENV,
    PUBLIC_SKILLS_REF,
    PUBLIC_SKILLS_REPO,
    public_catalog_enabled,
)
from openhands.sdk.utils.datetime import utc_now


logger = get_logger(__name__)

DEFAULT_MARKETPLACE_NAME: Final[str] = "openhands-extensions"

CATALOG_KINDS: Final[tuple[CatalogKind, ...]] = get_args(CatalogKind)

TOKEN_SOURCE_ERROR: Final[str] = (
    "A token can only be used with a GitHub shorthand or an https git URL"
)

SecretLookup = Callable[[str], str | None]


class MarketplaceSource(BaseModel):
    """A marketplace as the Customize screen lists it."""

    name: str
    source: str
    ref: str | None = None
    repo_path: str | None = None
    scope: MarketplaceScope
    trusted: bool
    auto_load: bool | list[str] = False
    token_secret: str | None = None
    is_default: bool = Field(
        default=False, description="The OpenHands extensions marketplace"
    )
    resolved_ref: str | None = Field(
        default=None, description="Commit of the last fetched catalog"
    )
    last_refreshed_at: datetime | None = None
    counts: dict[str, int] = Field(
        default_factory=dict, description="Entries per kind in the last catalog"
    )
    error_count: int = 0


InstallState = Literal["installed", "other_source", "not_installed"]


class MarketplaceCatalogEntry(CatalogEntry):
    """A catalog entry and what this server has installed under its name."""

    kind: CatalogKind  # type: ignore[reportIncompatibleVariableOverride]
    install_state: InstallState | None = Field(
        default=None,
        description=(
            "'other_source' when something of the same kind and name was "
            "installed from another repository. None for automation templates, "
            "which the automation service sets up."
        ),
    )
    installed_from: str | None = Field(
        default=None,
        description="Source of the installed copy when it is 'other_source'",
    )


class CombinedMarketplaceCatalog(BaseModel):
    """Entries and errors of one or all marketplaces."""

    marketplaces: list[MarketplaceSource]
    entries: list[MarketplaceCatalogEntry]
    errors: list[CatalogError]


@dataclass(frozen=True, slots=True)
class InstalledItem:
    """A skill, plugin or App installed on this server, and where it came from."""

    name: str
    source: str
    repo_path: str | None


@dataclass(frozen=True, slots=True)
class Installs:
    """What this server has installed, read once per catalog request."""

    skills: Sequence[InstalledItem]
    plugins: Sequence[InstalledItem]
    apps: Sequence[InstalledItem]
    mcp_servers: Mapping[str, MCPServer]


@dataclass(frozen=True, slots=True)
class ScopedSource(ScopedMarketplace):
    """A combined marketplace and what this server stores about it."""

    trusted: bool
    token_secret: str | None
    is_default: bool

    @property
    def fingerprint(self) -> tuple[object, ...]:
        r = self.registration
        return (r.source, r.ref, r.repo_path, self.token_secret)


@dataclass(frozen=True, slots=True)
class _CachedCatalog:
    fingerprint: tuple[object, ...]
    catalog: MarketplaceCatalog
    refreshed_at: datetime


_cache: Final[dict[str, _CachedCatalog]] = {}
# A source that could not be fetched is tried again after this long.
FAILED_FETCH_RETRY: Final[timedelta] = timedelta(minutes=1)
_cache_lock: Final = threading.Lock()


def default_marketplace() -> MarketplaceRegistration | None:
    """The OpenHands extensions marketplace, or None when it is turned off."""
    if not public_catalog_enabled():
        return None
    local = os.environ.get(PUBLIC_SKILLS_PATH_ENV)
    if local:
        return MarketplaceRegistration(
            name=DEFAULT_MARKETPLACE_NAME, source=str(Path(local).expanduser())
        )
    return MarketplaceRegistration(
        name=DEFAULT_MARKETPLACE_NAME, source=PUBLIC_SKILLS_REPO, ref=PUBLIC_SKILLS_REF
    )


def instance_marketplaces(
    registered: Sequence[MarketplaceRegistration],
) -> list[MarketplaceRegistration]:
    """The default marketplace and the operator's ``OH_REGISTERED_MARKETPLACES``."""
    default = default_marketplace()
    return [*([default] if default else []), *registered]


def list_sources(config: Config, settings: PersistedSettings) -> list[ScopedSource]:
    """Instance and personal sources, combined by :func:`compose_marketplaces`."""
    personal = {m.name: m for m in settings.marketplaces}
    sources: list[ScopedSource] = []
    for scoped in compose_marketplaces(
        instance_marketplaces(config.registered_marketplaces),
        None,
        list(personal.values()),
    ):
        stored = personal.get(scoped.name) if scoped.scope == "personal" else None
        sources.append(
            ScopedSource(
                registration=scoped.registration,
                scope=scoped.scope,
                trusted=stored.trusted if stored is not None else True,
                token_secret=stored.token_secret if stored is not None else None,
                is_default=scoped.scope == "instance"
                and scoped.name == DEFAULT_MARKETPLACE_NAME,
            )
        )
    return sources


def describe(source: ScopedSource) -> MarketplaceSource:
    """The listing shape of a source, with stats from its cached catalog."""
    registration = source.registration
    with _cache_lock:
        cached = _cache.get(source.name)
    if cached is not None and cached.fingerprint != source.fingerprint:
        cached = None
    counts: Counter[str] = Counter()
    if cached is not None:
        counts.update(entry.kind for entry in cached.catalog.entries)
    return MarketplaceSource(
        name=source.name,
        source=registration.source,
        ref=registration.ref,
        repo_path=registration.repo_path,
        scope=source.scope,
        trusted=source.trusted,
        auto_load=registration.auto_load,
        token_secret=source.token_secret,
        is_default=source.is_default,
        resolved_ref=cached.catalog.resolved_ref if cached else None,
        last_refreshed_at=cached.refreshed_at if cached else None,
        counts={kind: counts[kind] for kind in CATALOG_KINDS} if cached else {},
        error_count=len(cached.catalog.errors) if cached else 0,
    )


def get_catalog(
    source: ScopedSource, lookup: SecretLookup, *, refresh: bool = False
) -> MarketplaceCatalog:
    """The source's catalog, fetched on first use or when ``refresh`` is set."""
    with _cache_lock:
        cached = _cache.get(source.name)
    if (
        cached is not None
        and cached.fingerprint == source.fingerprint
        and not refresh
        and not (
            _fetch_failed(cached.catalog)
            and utc_now() - cached.refreshed_at > FAILED_FETCH_RETRY
        )
    ):
        return cached.catalog

    catalog = _fetch(source, lookup)
    with _cache_lock:
        _cache[source.name] = _CachedCatalog(source.fingerprint, catalog, utc_now())
    return catalog


def _fetch_failed(catalog: MarketplaceCatalog) -> bool:
    return not catalog.entries and any(
        error.kind is None and error.entry is None for error in catalog.errors
    )


def forget(name: str) -> None:
    """Drop a removed source's cached catalog."""
    with _cache_lock:
        _cache.pop(name, None)


def combined_catalog(
    sources: Sequence[ScopedSource], lookup: SecretLookup, installs: Installs
) -> CombinedMarketplaceCatalog:
    """Entries and errors of every source; one failing source spoils nothing."""
    entries: list[MarketplaceCatalogEntry] = []
    errors: list[CatalogError] = []
    for source in sources:
        catalog = get_catalog(source, lookup)
        entries.extend(with_install_state(e, installs) for e in catalog.entries)
        errors.extend(catalog.errors)
    return CombinedMarketplaceCatalog(
        marketplaces=[describe(source) for source in sources],
        entries=entries,
        errors=errors,
    )


def conversation_marketplaces(
    settings: PersistedSettings,
    registered: Sequence[MarketplaceRegistration],
) -> list[MarketplaceRegistration]:
    """The user's marketplaces a conversation auto-loads from.

    Only personal sources the listing shows (an instance marketplace of the
    same name wins), and only trusted ones without a token: a fetch URL with a
    token would be stored in the conversation's state. Instance marketplaces
    are not added here; public skills already come from the default one.
    """
    stored = {m.name: m for m in settings.marketplaces}
    return [
        MarketplaceRegistration(
            name=m.name,
            source=m.source,
            ref=m.ref,
            repo_path=m.repo_path,
            auto_load=m.auto_load,
        )
        for scoped in compose_marketplaces(
            instance_marketplaces(registered), None, settings.marketplaces
        )
        if scoped.scope == "personal"
        and (m := stored[scoped.name]).trusted
        and m.token_secret is None
        and m.auto_load
    ]


def _fetch(source: ScopedSource, lookup: SecretLookup) -> MarketplaceCatalog:
    registration = source.registration
    if source.token_secret is None:
        return load_catalog(registration, readers=CATALOG_READERS)

    url = token_url(registration.source, source.token_secret)
    if url is None:
        return _error_catalog(source.name, TOKEN_SOURCE_ERROR)
    if lookup(source.token_secret) is None:
        return _error_catalog(source.name, f"Secret '{source.token_secret}' is not set")
    fetch_source = expand_plugin_source(url, lookup)
    fetched = load_catalog(
        registration.model_copy(update={"source": fetch_source}),
        readers=CATALOG_READERS,
    )
    # Install coordinates name the public source, never the token URL.
    entries = [
        entry.model_copy(
            update={
                "install_source": entry.install_source.model_copy(
                    update={"source": registration.source}
                )
            }
        )
        if entry.install_source is not None
        and entry.install_source.source == fetch_source
        else entry
        for entry in fetched.entries
    ]
    return fetched.model_copy(update={"entries": entries})


def token_url(source: str, secret_name: str) -> str | None:
    """The https URL that fetches ``source`` with the secret; None if it cannot."""
    try:
        kind, url = parse_extension_source(source)
    except ExtensionFetchError:
        return None
    if kind == SourceType.LOCAL or not url.startswith("https://"):
        return None
    if "@" in url.split("/")[2]:  # the URL already carries credentials
        return None
    user = "x-access-token" if url.startswith("https://github.com/") else "oauth2"
    return url.replace("https://", f"https://{user}:${{{secret_name}}}@", 1)


def _error_catalog(name: str, message: str) -> MarketplaceCatalog:
    return MarketplaceCatalog(
        marketplace=name, errors=[CatalogError(marketplace=name, message=message)]
    )


def with_install_state(
    entry: CatalogEntry, installs: Installs
) -> MarketplaceCatalogEntry:
    """The entry with whether it, or something of the same name, is installed."""
    state, installed_from = _install_state(entry, installs)
    return MarketplaceCatalogEntry.model_validate(
        {**entry.model_dump(), "install_state": state, "installed_from": installed_from}
    )


def _install_state(
    entry: CatalogEntry, installs: Installs
) -> tuple[InstallState | None, str | None]:
    if entry.kind == "automation":
        return None, None
    if entry.kind == "mcp":
        found = _mcp_installed(entry.manifest, installs.mcp_servers.values())
        return ("installed" if found else "not_installed"), None
    if entry.kind == "skill" and entry.marketplace == DEFAULT_MARKETPLACE_NAME:
        # Public skills are loaded into every conversation already.
        return "installed", None
    items = {"skill": installs.skills, "plugin": installs.plugins}.get(
        entry.kind, installs.apps
    )
    item = next((i for i in items if i.name == entry.name), None)
    if item is None:
        return "not_installed", None
    origin = entry.install_source
    if origin is not None and source_location(
        item.source, item.repo_path
    ) == source_location(origin.source, origin.repo_path):
        return "installed", None
    return "other_source", item.source


def source_locations(source: ScopedSource) -> set[tuple[str, str]]:
    """Every location a marketplace stands for.

    The default marketplace is the public extensions repository even when it
    is read from a local copy.
    """
    r = source.registration
    locations = {source_location(r.source, r.repo_path)}
    if source.is_default:
        locations.add(source_location(PUBLIC_SKILLS_REPO, None))
    return locations


def source_location(source: str, repo_path: str | None) -> tuple[str, str]:
    """A repository and folder, spelled the same however the source was written.

    ``github:owner/repo``, ``https://github.com/owner/repo.git`` and
    ``git@github.com:owner/repo`` are the same repository.
    """
    text = source.strip()
    if text.startswith("github:"):
        location = "github.com/" + text.removeprefix("github:")
    elif "://" in text:
        parts = urlsplit(text)
        location = (parts.hostname or "") + parts.path
    elif text.startswith("git@"):
        host, _, path = text.removeprefix("git@").partition(":")
        location = f"{host}/{path}"
    else:
        # A local folder: the repository and the folder inside it are one path.
        folder = Path(text).expanduser() / _folder(repo_path)
        return str(folder.resolve()), ""
    return location.rstrip("/").removesuffix(".git").lower(), _folder(repo_path)


def _folder(repo_path: str | None) -> str:
    return (repo_path or "").strip().removeprefix("./").strip("/")


def _mcp_installed(
    manifest: dict[str, Any] | None, servers: Iterable[MCPServer]
) -> bool:
    """Whether a configured server runs one of the entry's MCP transports.

    Matches the way Canvas's MCP page does: hosted servers by URL, local ones
    by command and leading arguments, never by the settings key.
    """
    options = (manifest or {}).get("connectionOptions")
    transports = [
        option["transport"]
        for option in (options if isinstance(options, list) else [])
        if isinstance(option, dict)
        and option.get("provider") == "mcp"
        and isinstance(option.get("transport"), dict)
    ]
    servers = list(servers)
    return any(
        _runs(transport, server) for transport in transports for server in servers
    )


def _runs(transport: dict[str, Any], server: MCPServer) -> bool:
    kind = transport.get("kind")
    if kind in ("shttp", "sse"):
        server_kind = "sse" if server.transport == "sse" else "shttp"
        return (
            server.command is None
            and server.url is not None
            and server_kind == kind
            and _urls_match(server.url, transport.get("url"))
        )
    if kind == "stdio":
        args = transport.get("args")
        args = args if isinstance(args, list) else []
        return (
            server.command is not None
            and server.command == transport.get("command")
            and (server.args or [])[: len(args)] == args
        )
    return False


def _urls_match(left: str, right: object) -> bool:
    if not isinstance(right, str) or not left or not right:
        return False
    a, b = urlsplit(left), urlsplit(right)
    if not (a.scheme and a.netloc and b.scheme and b.netloc):
        return left.rstrip("/") == right.rstrip("/")
    return (a.scheme, a.netloc, a.path.rstrip("/")) == (
        b.scheme,
        b.netloc,
        b.path.rstrip("/"),
    )
