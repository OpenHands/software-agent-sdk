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
    list_installed_canvas_extensions_endpoint,
)
from openhands.agent_server.config import Config
from openhands.agent_server.dependencies import (
    get_config,
    get_secrets_store,
    get_settings_store,
    get_stores,
)
from openhands.agent_server.errors import error_responses
from openhands.agent_server.marketplaces_composition import (
    derive_marketplace_name,
    duplicate_marketplace_names,
)
from openhands.agent_server.marketplaces_service import (
    TOKEN_SOURCE_ERROR,
    CombinedMarketplaceCatalog,
    InstalledItem,
    Installs,
    MarketplaceSource,
    ScopedSource,
    SecretLookup,
    combined_catalog,
    describe,
    forget,
    get_catalog,
    list_sources,
    source_location,
    source_locations,
    token_url,
)
from openhands.agent_server.persistence import (
    SECRET_NAME_PATTERN,
    FileSecretsStore,
    FileSettingsStore,
    MarketplaceSourceSettings,
    PersistedSettings,
    ServerStores,
    run_store,
)
from openhands.agent_server.plugins_router import (
    InstalledPluginResponse,
    InstallPluginRequest,
    install_plugin_endpoint,
    list_installed_plugins_endpoint,
)
from openhands.agent_server.settings_router import create_mcp_server
from openhands.agent_server.skills_router import (
    InstalledSkillResponse,
    InstallSkillRequest,
    install_skill_endpoint,
    list_installed_skills_endpoint,
)
from openhands.sdk.errors import Conflict, Forbidden, NotFound, Unprocessable
from openhands.sdk.mcp.config import MCPServer


marketplaces_router = APIRouter(prefix="/marketplaces", tags=["Marketplaces"])

_CORRUPT_SETTINGS: Final[str] = (
    "Settings file is corrupted or encrypted with a different key"
)
_UNREADABLE: Final[str] = "The settings file cannot be read"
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


InstallKind = Literal["skill", "plugin", "app", "mcp"]


class InstallMarketplaceEntryRequest(BaseModel):
    """A catalog entry to install from a marketplace.

    Automation templates are set up through the automation service instead.
    """

    kind: InstallKind
    name: str = Field(min_length=1)
    force: bool = Field(
        default=False,
        description="Replace a skill, plugin or App installed under the same name",
    )
    settings_key: str | None = Field(
        default=None,
        min_length=1,
        description="MCP only: the key to store the server under in mcp_config",
    )
    mcp_server: MCPServer | None = Field(
        default=None,
        description=(
            "MCP only: the server the client configured from the entry's "
            "connection options, with credentials and OAuth state"
        ),
    )


class InstallMarketplaceEntryResponse(BaseModel):
    """The installed item; the field of its kind is set."""

    kind: InstallKind
    skill: InstalledSkillResponse | None = None
    plugin: InstalledPluginResponse | None = None
    app: InstalledCanvasExtensionResponse | None = None
    settings_key: str | None = None


@marketplaces_router.get(
    "",
    response_model=list[MarketplaceSource],
    responses=error_responses({Conflict: _UNREADABLE}),
)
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
            Conflict: (
                "A marketplace with this name or repository exists, or the "
                "settings file cannot be read"
            ),
            Unprocessable: (
                "The token secret is not set, or the source cannot take a token"
            ),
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
    if request.token_secret is not None:
        if token_url(request.source, request.token_secret) is None:
            raise Unprocessable(TOKEN_SOURCE_ERROR)
        if lookup(request.token_secret) is None:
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

    location = source_location(stored.source, stored.repo_path)

    def apply(settings: PersistedSettings) -> PersistedSettings:
        sources = list_sources(config, settings)
        taken = [source.name for source in sources]
        if duplicate_marketplace_names([stored], reserved_names=taken):
            raise Conflict(f"A marketplace named '{name}' already exists")
        for source in sources:
            if location in source_locations(source):
                raise Conflict(
                    f"Marketplace '{source.registration.name}' already lists "
                    "this repository"
                )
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
            Conflict: _UNREADABLE,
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
        if _require(list_sources(config, settings), name).scope != "personal":
            raise Forbidden(f"Marketplace '{name}' is set by the instance")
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
            Conflict: _UNREADABLE,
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
    responses=error_responses(
        {NotFound: "No marketplace with this name", Conflict: _UNREADABLE}
    ),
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
    responses=error_responses(
        {NotFound: "No marketplace with this name", Conflict: _UNREADABLE}
    ),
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
    settings = _load_settings(settings_store)
    sources = list_sources(config, settings)
    if marketplace is not None:
        sources = [_require(sources, marketplace)]
    return combined_catalog(sources, _secret_lookup(secrets_store), _installs(settings))


@marketplaces_router.post(
    "/{name}/install",
    response_model=InstallMarketplaceEntryResponse,
    responses=error_responses(
        {
            NotFound: "No marketplace or entry with this name",
            Forbidden: "The entry runs code and the marketplace is not trusted",
            Unprocessable: (
                "Installing files from a marketplace with a token, or an MCP "
                "server without its configuration"
            ),
            Conflict: (
                "Already installed (use force=true), or the settings file "
                "cannot be read"
            ),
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
    stores: ServerStores = Depends(get_stores),
) -> InstallMarketplaceEntryResponse:
    """Install any entry a marketplace lists, behind the same trust check.

    Skills, plugins and Apps are installed from the entry's coordinates. An
    MCP server is stored as the client configured it from the entry, since
    credentials and OAuth are entered in the client.
    """
    settings = await run_store(_load_settings, settings_store)
    source = _require(list_sources(config, settings), name)
    if request.kind == "mcp":
        if request.settings_key is None or request.mcp_server is None:
            raise Unprocessable("An MCP server needs settings_key and mcp_server")
    elif source.token_secret is not None:
        # Install records keep the source URL, which would need the token.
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
    if entry is None or (request.kind != "mcp" and entry.install_source is None):
        raise NotFound(f"No {request.kind} '{request.name}' in marketplace '{name}'")
    # The client builds the MCP server it sends; a local one runs code too.
    runs_code = entry.runs_code or (
        request.mcp_server is not None and request.mcp_server.command is not None
    )
    if runs_code and not source.trusted:
        raise Forbidden(
            f"'{entry.name}' runs code; trust marketplace '{name}' to install it"
        )

    if request.kind == "mcp":
        assert request.settings_key is not None and request.mcp_server is not None
        await create_mcp_server(
            http_request, request.settings_key, request.mcp_server, config, stores
        )
        return InstallMarketplaceEntryResponse(
            kind="mcp", settings_key=request.settings_key
        )
    assert entry.install_source is not None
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


def _installs(settings: PersistedSettings) -> Installs:
    """What is installed, read the way the per-kind pages read it."""

    def items(records) -> list[InstalledItem]:
        return [InstalledItem(r.name, r.source, r.repo_path) for r in records]

    return Installs(
        skills=items(list_installed_skills_endpoint().skills),
        plugins=items(list_installed_plugins_endpoint().plugins),
        apps=items(list_installed_canvas_extensions_endpoint().canvas_extensions),
        mcp_servers=settings.agent_settings.mcp_config,
    )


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
