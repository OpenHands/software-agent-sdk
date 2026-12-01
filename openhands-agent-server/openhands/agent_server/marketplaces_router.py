"""Marketplace sources and their combined catalog (``/api/marketplaces``).

The default OpenHands extensions marketplace and operator entries are listed
with scope ``instance``; marketplaces the user adds are ``personal`` and are
stored in the agent-server settings. Entries that run code can be installed
through this router only from a trusted source.
"""

import re
from collections.abc import Callable
from typing import Final, Literal

from fastapi import APIRouter, Depends, Request, Response, status
from pydantic import BaseModel, Field, ValidationError

from openhands.agent_server.canvas_extensions_router import (
    InstallCanvasExtensionRequest,
    InstalledCanvasExtensionResponse,
    install_canvas_extension_endpoint,
)
from openhands.agent_server.config import Config
from openhands.agent_server.dependencies import (
    get_config,
    get_secrets_store,
    get_settings_store,
)
from openhands.agent_server.errors import error_responses
from openhands.agent_server.marketplaces_service import (
    CombinedMarketplaceCatalog,
    MarketplaceSource,
    ScopedSource,
    SecretLookup,
    combined_catalog,
    describe,
    forget,
    get_catalog,
    list_sources,
)
from openhands.agent_server.persistence import (
    SECRET_NAME_PATTERN,
    FileSecretsStore,
    FileSettingsStore,
    MarketplaceSourceSettings,
    PersistedSettings,
    run_store,
)
from openhands.agent_server.plugins_router import (
    InstalledPluginResponse,
    InstallPluginRequest,
    install_plugin_endpoint,
)
from openhands.agent_server.skills_router import (
    InstalledSkillResponse,
    InstallSkillRequest,
    install_skill_endpoint,
)
from openhands.sdk.errors import Conflict, Forbidden, NotFound, Unprocessable
from openhands.sdk.marketplace import (
    derive_marketplace_name,
    duplicate_marketplace_names,
)


marketplaces_router = APIRouter(prefix="/marketplaces", tags=["Marketplaces"])

_CORRUPT_SETTINGS: Final[str] = (
    "Settings file is corrupted or encrypted with a different key"
)
MARKETPLACE_NAME_PATTERN: Final[str] = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"


class AddMarketplaceRequest(BaseModel):
    """A marketplace to add for this user."""

    name: str | None = Field(
        default=None,
        pattern=MARKETPLACE_NAME_PATTERN,
        description="Identifier; derived from the source when omitted",
    )
    source: str = Field(
        min_length=1, description="'github:owner/repo', a git URL or a local path"
    )
    ref: str | None = Field(default=None, description="Branch, tag or commit")
    repo_path: str | None = Field(
        default=None, description="Folder of the marketplace inside the repository"
    )
    trusted: bool = Field(
        default=False, description="Allow installing entries that run code"
    )
    auto_load: bool | list[str] = Field(
        default=False,
        description=(
            "Load plugins and skills at conversation start; takes effect while "
            "the source is trusted and has no token"
        ),
    )
    token_secret: str | None = Field(
        default=None,
        pattern=SECRET_NAME_PATTERN.pattern,
        description="Name of the secret holding a repository access token",
    )


class UpdateMarketplaceRequest(BaseModel):
    """Fields of a personal marketplace that can change after it is added."""

    trusted: bool | None = None
    auto_load: bool | list[str] | None = None


class InstallMarketplaceEntryRequest(BaseModel):
    """A catalog entry to install from a marketplace."""

    kind: Literal["skill", "plugin", "app"] = Field(
        description="Kinds installed by the agent-server itself"
    )
    name: str = Field(min_length=1)
    force: bool = Field(default=False, description="Replace an existing install")


class InstallMarketplaceEntryResponse(BaseModel):
    """The installed item; exactly one of the kind fields is set."""

    kind: Literal["skill", "plugin", "app"]
    skill: InstalledSkillResponse | None = None
    plugin: InstalledPluginResponse | None = None
    app: InstalledCanvasExtensionResponse | None = None


@marketplaces_router.get("", response_model=list[MarketplaceSource])
async def list_marketplaces(
    config: Config = Depends(get_config),
    store: FileSettingsStore = Depends(get_settings_store),
) -> list[MarketplaceSource]:
    """List the instance and personal marketplaces, default first."""
    settings = await run_store(_load_settings, store)
    return [describe(source) for source in list_sources(config, settings)]


@marketplaces_router.post(
    "",
    response_model=MarketplaceSource,
    status_code=status.HTTP_201_CREATED,
    responses=error_responses(
        {
            Conflict: "A marketplace with this name already exists",
            Unprocessable: "The token secret is not set",
        }
    ),
)
def add_marketplace(
    request: AddMarketplaceRequest,
    config: Config = Depends(get_config),
    settings_store: FileSettingsStore = Depends(get_settings_store),
    secrets_store: FileSecretsStore = Depends(get_secrets_store),
) -> MarketplaceSource:
    """Add a personal marketplace and fetch its catalog once."""
    name = request.name or derive_marketplace_name(request.source)
    if not re.fullmatch(MARKETPLACE_NAME_PATTERN, name):
        raise Unprocessable("Cannot derive a valid name from the source; give one")
    lookup = _secret_lookup(secrets_store)
    if request.token_secret is not None and lookup(request.token_secret) is None:
        raise Unprocessable(f"Secret '{request.token_secret}' is not set")
    try:
        stored = MarketplaceSourceSettings(
            name=name,
            source=request.source,
            ref=request.ref,
            repo_path=request.repo_path,
            auto_load=request.auto_load,
            trusted=request.trusted,
            token_secret=request.token_secret,
        )
    except ValidationError as error:
        # repo_path must stay inside the repository (no absolute path, no "..").
        raise Unprocessable(str(error.errors()[0]["msg"]))

    def apply(settings: PersistedSettings) -> PersistedSettings:
        taken = [source.name for source in list_sources(config, settings)]
        if duplicate_marketplace_names([stored], reserved_names=taken):
            raise Conflict(f"A marketplace named '{name}' already exists")
        settings.marketplaces = [*settings.marketplaces, stored]
        return settings

    settings = _update_settings(settings_store, apply)
    source = _require(list_sources(config, settings), name)
    forget(name)
    get_catalog(source, lookup)
    return describe(source)


@marketplaces_router.patch(
    "/{name}",
    response_model=MarketplaceSource,
    responses=error_responses(
        {
            NotFound: "No marketplace with this name",
            Forbidden: "Instance marketplaces cannot be changed here",
        }
    ),
)
def update_marketplace(
    name: str,
    request: UpdateMarketplaceRequest,
    config: Config = Depends(get_config),
    store: FileSettingsStore = Depends(get_settings_store),
) -> MarketplaceSource:
    """Mark a personal marketplace trusted or not, or change ``auto_load``."""

    def apply(settings: PersistedSettings) -> PersistedSettings:
        _require_personal(config, settings, name)
        settings.marketplaces = [
            source.model_copy(update=request.model_dump(exclude_none=True))
            if source.name == name
            else source
            for source in settings.marketplaces
        ]
        return settings

    settings = _update_settings(store, apply)
    source = next(s for s in list_sources(config, settings) if s.name == name)
    return describe(source)


@marketplaces_router.delete(
    "/{name}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses=error_responses(
        {
            NotFound: "No marketplace with this name",
            Forbidden: "Instance marketplaces cannot be removed here",
        }
    ),
)
def remove_marketplace(
    name: str,
    config: Config = Depends(get_config),
    store: FileSettingsStore = Depends(get_settings_store),
) -> Response:
    """Remove a personal marketplace. Installed items stay installed."""

    def apply(settings: PersistedSettings) -> PersistedSettings:
        _require_personal(config, settings, name)
        settings.marketplaces = [m for m in settings.marketplaces if m.name != name]
        return settings

    _update_settings(store, apply)
    forget(name)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@marketplaces_router.post(
    "/{name}/refresh",
    response_model=MarketplaceSource,
    responses=error_responses({NotFound: "No marketplace with this name"}),
)
def refresh_marketplace(
    name: str,
    config: Config = Depends(get_config),
    settings_store: FileSettingsStore = Depends(get_settings_store),
    secrets_store: FileSecretsStore = Depends(get_secrets_store),
) -> MarketplaceSource:
    """Fetch the marketplace again and return its new state."""
    source = _require(list_sources(config, _load_settings(settings_store)), name)
    get_catalog(source, _secret_lookup(secrets_store), refresh=True)
    return describe(source)


@marketplaces_router.get(
    "/catalog",
    response_model=CombinedMarketplaceCatalog,
    responses=error_responses({NotFound: "No marketplace with this name"}),
)
def get_marketplace_catalog(
    marketplace: str | None = None,
    config: Config = Depends(get_config),
    settings_store: FileSettingsStore = Depends(get_settings_store),
    secrets_store: FileSecretsStore = Depends(get_secrets_store),
) -> CombinedMarketplaceCatalog:
    """Entries of one marketplace, or of all when ``marketplace`` is omitted.

    A marketplace that cannot be fetched contributes an error and no entries;
    the others are still returned.
    """
    sources = list_sources(config, _load_settings(settings_store))
    if marketplace is not None:
        sources = [_require(sources, marketplace)]
    return combined_catalog(sources, _secret_lookup(secrets_store))


@marketplaces_router.post(
    "/{name}/install",
    response_model=InstallMarketplaceEntryResponse,
    responses=error_responses(
        {
            NotFound: "No marketplace or entry with this name",
            Forbidden: "The entry runs code and the marketplace is not trusted",
            Unprocessable: "Installing from a marketplace with a token",
            Conflict: "Already installed (use force=true)",
        }
    ),
)
async def install_marketplace_entry(
    name: str,
    request: InstallMarketplaceEntryRequest,
    http_request: Request,
    config: Config = Depends(get_config),
    settings_store: FileSettingsStore = Depends(get_settings_store),
    secrets_store: FileSecretsStore = Depends(get_secrets_store),
) -> InstallMarketplaceEntryResponse:
    """Install a skill, plugin or App listed by a marketplace.

    MCP servers and automation templates are configured by the client, which
    reads their catalog entries.
    """
    settings = await run_store(_load_settings, settings_store)
    source = _require(list_sources(config, settings), name)
    if source.token_secret is not None:
        raise Unprocessable(
            "Installing from a marketplace that needs a token is not supported yet"
        )
    catalog = await run_store(get_catalog, source, _secret_lookup(secrets_store))
    entry = next(
        (
            e
            for e in catalog.entries
            if e.kind == request.kind and e.name == request.name
        ),
        None,
    )
    if entry is None or entry.install_source is None:
        raise NotFound(f"No {request.kind} '{request.name}' in marketplace '{name}'")
    if entry.runs_code and not source.trusted:
        raise Forbidden(
            f"'{entry.name}' runs code; trust marketplace '{name}' to install it"
        )

    coordinates = entry.install_source.model_dump()
    if request.kind == "skill":
        skill = await run_store(
            install_skill_endpoint,
            InstallSkillRequest(**coordinates, force=request.force),
        )
        return InstallMarketplaceEntryResponse(kind="skill", skill=skill)
    if request.kind == "plugin":
        plugin = await run_store(
            install_plugin_endpoint,
            InstallPluginRequest(**coordinates, force=request.force),
        )
        return InstallMarketplaceEntryResponse(kind="plugin", plugin=plugin)
    app = await install_canvas_extension_endpoint(
        InstallCanvasExtensionRequest(**coordinates, force=request.force),
        http_request,
    )
    return InstallMarketplaceEntryResponse(kind="app", app=app)


def _load_settings(store: FileSettingsStore) -> PersistedSettings:
    try:
        return store.load() or PersistedSettings()
    except RuntimeError:
        raise Conflict(_CORRUPT_SETTINGS)


def _update_settings(
    store: FileSettingsStore,
    apply: Callable[[PersistedSettings], PersistedSettings],
) -> PersistedSettings:
    try:
        return store.update(apply)
    except RuntimeError:
        raise Conflict(_CORRUPT_SETTINGS)


def _require(sources: list[ScopedSource], name: str) -> ScopedSource:
    source = next((s for s in sources if s.name == name), None)
    if source is None:
        raise NotFound(f"No marketplace named '{name}'")
    return source


def _require_personal(config: Config, settings: PersistedSettings, name: str) -> None:
    """A marketplace the user stored, even one an instance entry now hides."""
    if any(m.name == name for m in settings.marketplaces):
        return
    _require(list_sources(config, settings), name)
    raise Forbidden(f"Marketplace '{name}' is set by the instance")


def _secret_lookup(store: FileSecretsStore) -> SecretLookup:
    return store.get_secret
