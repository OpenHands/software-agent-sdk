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
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Final

from pydantic import BaseModel, Field

from openhands.agent_server.config import Config
from openhands.agent_server.persistence import (
    PersistedSettings,
)
from openhands.sdk.extensions.fetch import (
    ExtensionFetchError,
    SourceType,
    parse_extension_source,
)
from openhands.sdk.logger import get_logger
from openhands.sdk.marketplace import (
    MarketplaceRegistration,
    MarketplaceScope,
    ScopedMarketplace,
    compose_marketplaces,
)
from openhands.sdk.marketplace.catalog import (
    CatalogEntry,
    CatalogError,
    CatalogKind,
    MarketplaceCatalog,
    load_catalog,
)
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

CATALOG_KINDS: Final[tuple[CatalogKind, ...]] = (
    "skill",
    "plugin",
    "mcp",
    "app",
    "automation",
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


class CombinedMarketplaceCatalog(BaseModel):
    """Entries and errors of one or all marketplaces."""

    marketplaces: list[MarketplaceSource]
    entries: list[CatalogEntry]
    errors: list[CatalogError]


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
    """Instance and personal sources, combined by the SDK's scope rule."""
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
    sources: Sequence[ScopedSource], lookup: SecretLookup
) -> CombinedMarketplaceCatalog:
    """Entries and errors of every source; one failing source spoils nothing."""
    entries: list[CatalogEntry] = []
    errors: list[CatalogError] = []
    for source in sources:
        catalog = get_catalog(source, lookup)
        entries.extend(catalog.entries)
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
        return load_catalog(registration)

    token_url = _token_url(registration.source, source.token_secret)
    if token_url is None:
        return _error_catalog(
            source.name,
            "A token can only be used with a GitHub shorthand or an https git URL",
        )
    if lookup(source.token_secret) is None:
        return _error_catalog(source.name, f"Secret '{source.token_secret}' is not set")
    fetch_source = expand_plugin_source(token_url, lookup)
    fetched = load_catalog(registration.model_copy(update={"source": fetch_source}))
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


def _token_url(source: str, secret_name: str) -> str | None:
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
