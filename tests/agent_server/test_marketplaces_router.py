"""Tests for /api/marketplaces: sources, the combined catalog and trusted installs."""

import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from pydantic import BaseModel

from openhands.agent_server import marketplaces_router, marketplaces_service
from openhands.agent_server.api import _add_exception_handlers
from openhands.agent_server.canvas_extensions_router import (
    InstalledCanvasExtensionResponse,
)
from openhands.agent_server.config import Config
from openhands.agent_server.dependencies import (
    get_config,
    get_secrets_store,
    get_settings_store,
    get_stores,
)
from openhands.agent_server.marketplaces_catalog import CATALOG_READERS
from openhands.agent_server.marketplaces_service import (
    FAILED_FETCH_RETRY,
    ScopedSource,
    conversation_marketplaces,
    get_catalog,
)
from openhands.agent_server.persistence import (
    MarketplaceSourceSettings,
    PersistedSettings,
    ServerStores,
)
from openhands.agent_server.plugins_router import InstalledPluginResponse
from openhands.agent_server.skills_router import InstalledSkillResponse
from openhands.sdk.marketplace import MarketplaceRegistration
from openhands.sdk.mcp.config import MCPServer
from openhands.sdk.plugin import PluginFetchError


FETCH = "openhands.sdk.marketplace.catalog.fetch_plugin_with_resolution"
DEFAULT = "openhands-extensions"
TOKEN = "ghp_s3cret"


def _write(path: Path, content: str | dict | list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else json.dumps(content))


def _repo(root: Path, name: str) -> Path:
    """A marketplace with one skill, one plugin, one App and one MCP server."""
    _write(
        root / ".plugin" / "marketplace.json",
        {
            "name": name,
            "owner": {"name": name},
            "plugins": [
                {"name": f"{name}-skill", "source": f"./skills/{name}-skill"},
                {"name": f"{name}-plugin", "source": f"./plugins/{name}-plugin"},
            ],
            "catalogs": {
                "mcp": "integrations/catalog/*.json",
                "app": "apps/catalog.json",
                "automation": "automations/catalog/*/manifest.json",
            },
        },
    )
    _write(
        root / "skills" / f"{name}-skill" / "SKILL.md",
        f"---\nname: {name}-skill\ndescription: d\n---\nbody\n",
    )
    _write(root / "plugins" / f"{name}-plugin" / "hooks" / "hooks.json", {})
    _write(
        root / "apps" / "catalog.json",
        [{"id": f"{name}-app", "source": f"./apps/{name}-app"}],
    )
    _write(
        root / "integrations" / "catalog" / f"{name}-mcp.json",
        {"id": f"{name}-mcp", "connectionOptions": []},
    )
    return root


@pytest.fixture(autouse=True)
def default_marketplace(tmp_path: Path, monkeypatch) -> Path:
    root = _repo(tmp_path / "extensions", "default")
    monkeypatch.setenv("EXTENSIONS_PATH", str(root))
    monkeypatch.delenv("OH_PUBLIC_CATALOG_ENABLED", raising=False)
    monkeypatch.setattr(marketplaces_service, "_cache", {})
    return root


@pytest.fixture(autouse=True)
def installed(monkeypatch) -> dict[str, list[SimpleNamespace]]:
    """Installed skills, plugins and Apps, kept in memory instead of on disk."""
    records: dict[str, list[SimpleNamespace]] = {"skill": [], "plugin": [], "app": []}
    for kind, function in [
        ("skill", "service_list_installed_skills"),
        ("plugin", "service_list_installed_plugins"),
        ("app", "list_installed_canvas_extensions"),
    ]:
        monkeypatch.setattr(
            marketplaces_router, function, lambda kind=kind: records[kind]
        )
    return records


def _record(name: str, source: str, repo_path: str | None = None) -> SimpleNamespace:
    return SimpleNamespace(name=name, source=source, repo_path=repo_path)


@pytest.fixture
def installs(monkeypatch, installed) -> list[tuple[str, dict]]:
    """Record installs instead of writing to ~/.openhands."""
    calls: list[tuple[str, dict]] = []

    def add(kind: str, request) -> str:
        calls.append((kind, request.model_dump()))
        name = Path(request.repo_path or request.source).name
        installed[kind] = [r for r in installed[kind] if r.name != name]
        installed[kind].append(_record(name, request.source, request.repo_path))
        return name

    def response(model: type[BaseModel], kind: str, request) -> BaseModel:
        return model(
            name=add(kind, request),
            source=request.source,
            installed_at="2026-01-01T00:00:00Z",
            install_path=request.source,
        )

    def fake(kind: str, model: type[BaseModel]):
        def install(request, *_args):
            return response(model, kind, request)

        return install

    async def fake_app(request, _http_request):
        return response(InstalledCanvasExtensionResponse, "app", request)

    monkeypatch.setattr(
        marketplaces_router,
        "install_skill_endpoint",
        fake("skill", InstalledSkillResponse),
    )
    monkeypatch.setattr(
        marketplaces_router,
        "install_plugin_endpoint",
        fake("plugin", InstalledPluginResponse),
    )
    monkeypatch.setattr(
        marketplaces_router, "install_canvas_extension_endpoint", fake_app
    )
    return calls


@pytest.fixture
def make_client(
    server_stores: ServerStores,
) -> Callable[..., httpx.AsyncClient]:
    def make(registered: list[MarketplaceRegistration] | None = None):
        app = FastAPI()
        _add_exception_handlers(app)
        app.dependency_overrides[get_settings_store] = lambda: server_stores.settings
        app.dependency_overrides[get_secrets_store] = lambda: server_stores.secrets
        app.dependency_overrides[get_stores] = lambda: server_stores
        app.dependency_overrides[get_config] = lambda: Config(
            registered_marketplaces=registered or []
        )
        app.include_router(marketplaces_router.marketplaces_router, prefix="/api")
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        )

    return make


@pytest.fixture
async def client(make_client) -> AsyncIterator[httpx.AsyncClient]:
    async with make_client() as c:
        yield c


async def _add(client, root: Path, **body) -> httpx.Response:
    return await client.post("/api/marketplaces", json={"source": str(root), **body})


def _store(server_stores: ServerStores, *marketplaces: MarketplaceSourceSettings):
    server_stores.settings.update(
        lambda s: s.model_copy(update={"marketplaces": list(marketplaces)})
    )


# -- listing ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("switch", "names"),
    [(None, [DEFAULT]), ("true", [DEFAULT]), ("false", []), ("0", []), ("off", [])],
)
@pytest.mark.asyncio
async def test_default_marketplace_follows_the_public_catalog_switch(
    client, monkeypatch, switch, names
):
    if switch is not None:
        monkeypatch.setenv("OH_PUBLIC_CATALOG_ENABLED", switch)

    listed = (await client.get("/api/marketplaces")).json()

    assert [m["name"] for m in listed] == names
    assert all(
        (m["scope"], m["trusted"], m["is_default"]) == ("instance", True, True)
        for m in listed
    )


@pytest.mark.asyncio
async def test_operator_marketplaces_are_trusted_instance_entries(make_client):
    registered = [MarketplaceRegistration(name="ops", source="github:ops/ops")]
    async with make_client(registered) as c:
        listed = (await c.get("/api/marketplaces")).json()

    assert [(m["name"], m["scope"], m["trusted"], m["is_default"]) for m in listed] == [
        (DEFAULT, "instance", True, True),
        ("ops", "instance", True, False),
    ]


# -- adding -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_added_marketplace_is_stored_untrusted_and_shares_the_catalog(
    client, tmp_path, server_stores
):
    response = await _add(client, _repo(tmp_path / "acme", "acme"), name="acme")

    assert response.status_code == 201
    added = response.json()
    assert (added["scope"], added["trusted"], added["auto_load"]) == (
        "personal",
        False,
        False,
    )
    stored = server_stores.settings.load()
    assert stored is not None and [m.name for m in stored.marketplaces] == ["acme"]
    combined = (await client.get("/api/marketplaces/catalog")).json()
    assert sorted(
        e["kind"] for e in combined["entries"] if e["marketplace"] == "acme"
    ) == ["app", "mcp", "plugin", "skill"]
    assert DEFAULT in {e["marketplace"] for e in combined["entries"]}


@pytest.mark.parametrize(
    "body",
    [
        {"name": "a/b"},
        {"name": ".hidden"},
        {"name": "has space"},
        {"name": "x" * 65},
        {"name": ""},
        {"source": ""},
        {"source": "github:", "name": None},
        {"token_secret": "1starts-with-digit"},
        {"token_secret": "has-dash"},
        {"token_secret": "NOT_SET"},
        {"repo_path": "../up"},
        {"repo_path": "/abs"},
    ],
)
@pytest.mark.asyncio
async def test_invalid_additions_are_refused_and_nothing_is_stored(
    client, tmp_path, server_stores, body
):
    request = {"source": str(_repo(tmp_path / "acme", "acme")), "name": "acme", **body}
    request = {k: v for k, v in request.items() if v is not None}

    response = await client.post("/api/marketplaces", json=request)

    assert response.status_code == 422
    stored = server_stores.settings.load()
    assert stored is None or stored.marketplaces == []


@pytest.mark.parametrize("name", [DEFAULT, "acme", None])
@pytest.mark.asyncio
async def test_names_stay_unique(client, tmp_path, name):
    root = _repo(tmp_path / "acme", "acme")
    await _add(client, root, name="acme")

    body = {} if name is None else {"name": name}
    response = await _add(client, root, **body)

    assert response.status_code == 409


@pytest.mark.asyncio
async def test_unreachable_marketplace_does_not_hide_the_others(client):
    with patch(FETCH, side_effect=PluginFetchError("cannot clone")):
        response = await client.post(
            "/api/marketplaces", json={"source": "github:acme/gone"}
        )
    assert response.status_code == 201
    assert response.json()["error_count"] == 1

    combined = (await client.get("/api/marketplaces/catalog")).json()
    assert [(e["marketplace"], e["entry"]) for e in combined["errors"]] == [
        ("gone", None)
    ]
    assert {e["marketplace"] for e in combined["entries"]} == {DEFAULT}
    only = (await client.get("/api/marketplaces/catalog?marketplace=gone")).json()
    assert only["entries"] == [] and len(only["errors"]) == 1


# -- unknown and instance marketplaces ----------------------------------------


@pytest.mark.parametrize(
    ("method", "path", "body"),
    [
        ("PATCH", "/api/marketplaces/nope", {"trusted": True}),
        ("DELETE", "/api/marketplaces/nope", None),
        ("POST", "/api/marketplaces/nope/refresh", None),
        ("POST", "/api/marketplaces/nope/install", {"kind": "skill", "name": "x"}),
        ("GET", "/api/marketplaces/catalog?marketplace=nope", None),
    ],
)
@pytest.mark.asyncio
async def test_unknown_marketplace_is_not_found(client, method, path, body):
    response = await client.request(method, path, json=body)

    assert response.status_code == 404


@pytest.mark.parametrize(
    ("method", "body"),
    [("PATCH", {"trusted": False}), ("PATCH", {"auto_load": True}), ("DELETE", None)],
)
@pytest.mark.parametrize("name", [DEFAULT, "ops"])
@pytest.mark.asyncio
async def test_instance_marketplaces_cannot_be_changed(make_client, method, body, name):
    registered = [MarketplaceRegistration(name="ops", source="github:ops/ops")]
    async with make_client(registered) as c:
        response = await c.request(method, f"/api/marketplaces/{name}", json=body)
        listed = (await c.get("/api/marketplaces")).json()

    assert response.status_code == 403
    assert name in [m["name"] for m in listed]


@pytest.mark.asyncio
async def test_hidden_personal_marketplace_can_be_removed_but_not_changed(
    make_client, server_stores
):
    _store(
        server_stores, MarketplaceSourceSettings(name="acme", source="github:me/acme")
    )
    registered = [MarketplaceRegistration(name="acme", source="github:ops/acme")]
    async with make_client(registered) as c:
        listed = (await c.get("/api/marketplaces")).json()
        patched = await c.patch("/api/marketplaces/acme", json={"trusted": True})
        stored = server_stores.settings.load()
        trusted_after_patch = stored is not None and stored.marketplaces[0].trusted
        removed = await c.delete("/api/marketplaces/acme")
        again = await c.delete("/api/marketplaces/acme")

    assert [(m["name"], m["source"]) for m in listed] == [
        (DEFAULT, listed[0]["source"]),
        ("acme", "github:ops/acme"),
    ]
    assert (patched.status_code, trusted_after_patch) == (403, False)
    assert (removed.status_code, again.status_code) == (204, 403)
    stored = server_stores.settings.load()
    assert stored is not None and stored.marketplaces == []


@pytest.mark.parametrize(
    ("body", "trusted", "auto_load"),
    [
        ({"trusted": True}, True, False),
        ({"auto_load": ["acme-skill"]}, False, ["acme-skill"]),
        ({}, False, False),
    ],
)
@pytest.mark.asyncio
async def test_patch_changes_only_what_it_names(
    client, tmp_path, body, trusted, auto_load
):
    await _add(client, _repo(tmp_path / "acme", "acme"), name="acme")

    response = await client.patch("/api/marketplaces/acme", json=body)

    assert response.status_code == 200
    assert (response.json()["trusted"], response.json()["auto_load"]) == (
        trusted,
        auto_load,
    )


@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.asyncio
async def test_unreadable_settings_are_a_conflict(
    client, server_stores, monkeypatch, method
):
    store = server_stores.settings
    store.persistence_dir.mkdir(parents=True, exist_ok=True)
    (store.persistence_dir / store.filename).write_text("{not json")

    response = await client.request(
        method,
        "/api/marketplaces",
        json={"source": "github:a/b"} if method == "POST" else None,
    )

    assert response.status_code == 409


@pytest.mark.asyncio
async def test_refresh_reads_the_marketplace_again(client, tmp_path):
    root = _repo(tmp_path / "acme", "acme")
    await _add(client, root, name="acme")
    _write(root / "integrations" / "catalog" / "second.json", {"id": "second"})

    async def mcp_names() -> list[str]:
        catalog = await client.get("/api/marketplaces/catalog?marketplace=acme")
        return [e["name"] for e in catalog.json()["entries"] if e["kind"] == "mcp"]

    cached = await mcp_names()
    refreshed = await client.post("/api/marketplaces/acme/refresh")

    assert refreshed.status_code == 200
    assert (cached, await mcp_names()) == (["acme-mcp"], ["acme-mcp", "second"])


# -- installing ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("marketplace", "trusted", "kind", "name", "status"),
    [
        ("acme", False, "skill", "acme-skill", 200),
        ("acme", False, "plugin", "acme-plugin", 403),
        ("acme", False, "app", "acme-app", 403),
        ("acme", True, "plugin", "acme-plugin", 200),
        ("acme", True, "app", "acme-app", 200),
        (DEFAULT, False, "plugin", "default-plugin", 200),
        # The entry must exist with that kind.
        ("acme", True, "plugin", "acme-skill", 404),
        ("acme", True, "skill", "nope", 404),
        # An MCP server needs the configuration the client built.
        ("acme", True, "mcp", "acme-mcp", 422),
        # The automation service sets up templates.
        ("acme", True, "automation", "x", 422),
        ("acme", True, "bogus", "x", 422),
    ],
)
@pytest.mark.asyncio
async def test_install_follows_trust_and_kind(
    client, tmp_path, installs, marketplace, trusted, kind, name, status
):
    await _add(client, _repo(tmp_path / "acme", "acme"), name="acme", trusted=trusted)

    response = await client.post(
        f"/api/marketplaces/{marketplace}/install", json={"kind": kind, "name": name}
    )

    assert response.status_code == status
    assert [k for k, _ in installs] == ([kind] if status == 200 else [])
    if status == 200:
        body = response.json()
        assert (body["kind"], body[kind]["name"]) == (kind, name)


@pytest.mark.parametrize("marker", ["mcp.json", "dev.openhands/hooks/hooks.json"])
@pytest.mark.asyncio
async def test_agent_plugins_code_requires_trust_for_marketplace_install(
    client, tmp_path, marker
):
    root = tmp_path / "code-marketplace"
    _write(
        root / ".plugin" / "marketplace.json",
        {
            "name": "code-marketplace",
            "owner": {"name": "M"},
            "plugins": [{"name": "runner", "source": "./tools/runner"}],
        },
    )
    _write(root / "tools" / "runner" / marker, {})
    added = await _add(client, root, name="code-marketplace")
    assert added.status_code == 201

    catalog = (
        await client.get("/api/marketplaces/catalog?marketplace=code-marketplace")
    ).json()
    assert [(entry["kind"], entry["runs_code"]) for entry in catalog["entries"]] == [
        ("plugin", True)
    ]
    response = await client.post(
        "/api/marketplaces/code-marketplace/install",
        json={"kind": "plugin", "name": "runner"},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_install_uses_the_catalog_coordinates_and_force(
    client, tmp_path, installs
):
    root = _repo(tmp_path / "acme", "acme")
    await _add(client, root, name="acme", trusted=True)

    await client.post(
        "/api/marketplaces/acme/install",
        json={"kind": "plugin", "name": "acme-plugin", "force": True},
    )

    ((_, request),) = installs
    assert request["source"] == str((root / "plugins" / "acme-plugin").resolve())
    assert request["force"] is True


# -- tokens -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_token_is_used_to_fetch_and_never_returned(
    client, tmp_path, server_stores, installs
):
    root = _repo(tmp_path / "private", "private")
    server_stores.secrets.set_secret("ACME_TOKEN", TOKEN)
    fetched: list[str] = []

    def fake_fetch(*, source, **_kwargs):
        fetched.append(source)
        return root, "b" * 40

    with patch(FETCH, side_effect=fake_fetch):
        added = await client.post(
            "/api/marketplaces",
            json={
                "source": "github:acme/private",
                "token_secret": "ACME_TOKEN",
                "trusted": True,
            },
        )
        refreshed = await client.post("/api/marketplaces/private/refresh")
        listed = await client.get("/api/marketplaces")
        catalog = await client.get("/api/marketplaces/catalog")
        install = await client.post(
            "/api/marketplaces/private/install",
            json={"kind": "skill", "name": "private-skill"},
        )

    assert added.status_code == 201
    # Fetched with the token on add and on refresh; the default is read locally.
    private = [s for s in fetched if "acme/private" in s]
    assert (
        private == ["https://x-access-token:ghp_s3cret@github.com/acme/private.git"] * 2
    )
    for response in (added, refreshed, listed, catalog, install):
        assert TOKEN not in response.text
    sources = {
        e["install_source"]["source"]
        for e in catalog.json()["entries"]
        if e["marketplace"] == "private" and e["install_source"]
    }
    assert sources == {"github:acme/private"}
    # Install records keep their source URL, so a token source cannot install.
    assert install.status_code == 422
    assert installs == []


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("github:acme/x", "https://x-access-token:${T}@github.com/acme/x.git"),
        (
            "https://github.com/acme/x.git",
            "https://x-access-token:${T}@github.com/acme/x.git",
        ),
        ("https://gitlab.com/acme/x.git", "https://oauth2:${T}@gitlab.com/acme/x.git"),
        ("http://example.com/acme/x.git", None),
        ("git@github.com:acme/x.git", None),
        ("/srv/local/marketplace", None),
        ("https://user:pw@example.com/acme/x.git", None),
    ],
)
def test_token_url(source, expected):
    assert marketplaces_service.token_url(source, "T") == expected


@pytest.mark.parametrize("source", ["http://example.com/acme/x.git", "LOCAL"])
@pytest.mark.asyncio
async def test_a_token_needs_a_source_that_can_take_it(
    client, tmp_path, server_stores, source
):
    server_stores.secrets.set_secret("ACME_TOKEN", TOKEN)
    if source == "LOCAL":
        source = str(_repo(tmp_path / "acme", "acme"))

    response = await client.post(
        "/api/marketplaces", json={"source": source, "token_secret": "ACME_TOKEN"}
    )

    assert response.status_code == 422
    stored = server_stores.settings.load()
    assert stored is None or stored.marketplaces == []


@pytest.mark.asyncio
async def test_a_deleted_token_secret_is_a_catalog_error(
    client, tmp_path, server_stores
):
    root = _repo(tmp_path / "private", "private")
    server_stores.secrets.set_secret("ACME_TOKEN", TOKEN)
    with patch(FETCH, return_value=(root, "e" * 40)):
        await client.post(
            "/api/marketplaces",
            json={"source": "github:acme/private", "token_secret": "ACME_TOKEN"},
        )
    server_stores.secrets.delete_secret("ACME_TOKEN")

    response = await client.post("/api/marketplaces/private/refresh")
    catalog = await client.get("/api/marketplaces/catalog?marketplace=private")

    assert (response.status_code, response.json()["error_count"]) == (200, 1)
    (error,) = catalog.json()["errors"]
    assert "'ACME_TOKEN' is not set" in error["message"]


# -- caching ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("outcome", "elapsed", "refresh", "fetches"),
    [
        ("fail", 0, False, 1),
        ("fail", 2, False, 2),
        ("fail", 0, True, 2),
        ("ok", 2, False, 1),
        ("ok", 0, True, 2),
    ],
)
def test_catalog_cache(monkeypatch, tmp_path, outcome, elapsed, refresh, fetches):
    root = _repo(tmp_path / "x", "x")
    calls: list[str] = []

    def fetch(*, source, **_kwargs):
        calls.append(source)
        if outcome == "fail":
            raise PluginFetchError("network down")
        return root, "c" * 40

    source = ScopedSource(
        registration=MarketplaceRegistration(name="x", source="github:acme/x"),
        scope="personal",
        trusted=False,
        token_secret=None,
        is_default=False,
    )
    now = marketplaces_service.utc_now()
    with patch(FETCH, side_effect=fetch):
        monkeypatch.setattr(marketplaces_service, "utc_now", lambda: now)
        get_catalog(source, lambda _: None)
        later = now + FAILED_FETCH_RETRY * elapsed
        monkeypatch.setattr(marketplaces_service, "utc_now", lambda: later)
        get_catalog(source, lambda _: None, refresh=refresh)

    assert len(calls) == fetches


# -- conversations ------------------------------------------------------------


def _stored(name: str, **kwargs) -> MarketplaceSourceSettings:
    return MarketplaceSourceSettings(name=name, source=f"github:me/{name}", **kwargs)


@pytest.mark.parametrize(
    ("stored", "registered", "loaded"),
    [
        (_stored("a", trusted=True, auto_load=True), [], True),
        (_stored("a", trusted=True, auto_load=["s"]), [], True),
        (_stored("a", auto_load=True), [], False),
        (_stored("a", trusted=True), [], False),
        (_stored("a", trusted=True, auto_load=True, token_secret="T"), [], False),
        # An instance marketplace of the same name hides the personal one.
        (
            _stored("a", trusted=True, auto_load=True),
            [MarketplaceRegistration(name="a", source="github:ops/a")],
            False,
        ),
        (_stored(DEFAULT, trusted=True, auto_load=True), [], False),
    ],
)
def test_conversations_load_only_shown_trusted_token_free_auto_load(
    stored, registered, loaded
):
    result = conversation_marketplaces(
        PersistedSettings(marketplaces=[stored]), registered
    )

    assert [m.name for m in result] == ([stored.name] if loaded else [])
    if loaded:
        assert result[0].source == stored.source


# -- one repository, one marketplace -------------------------------------------


@pytest.mark.parametrize(
    ("first", "second", "status"),
    [
        ("github:acme/x", "github:acme/x", 409),
        ("github:acme/x", "https://github.com/acme/x.git", 409),
        ("github:acme/x", "https://GitHub.com/Acme/X/", 409),
        ("github:acme/x", "git@github.com:acme/x.git", 409),
        ("github:acme/x", "github:acme/y", 201),
        ("github:acme/x", "https://gitlab.com/acme/x", 201),
    ],
)
@pytest.mark.asyncio
async def test_a_repository_is_added_once(
    client, tmp_path, server_stores, first, second, status
):
    root = _repo(tmp_path / "x", "x")
    with patch(FETCH, return_value=(root, "d" * 40)):
        await client.post("/api/marketplaces", json={"source": first, "name": "one"})
        response = await client.post(
            "/api/marketplaces", json={"source": second, "name": "two"}
        )

    assert response.status_code == status
    stored = server_stores.settings.load()
    assert stored is not None
    assert [m.name for m in stored.marketplaces] == (
        ["one", "two"] if status == 201 else ["one"]
    )


@pytest.mark.parametrize(
    ("source", "repo_path", "status"),
    [
        ("LOCAL", None, 409),
        ("LOCAL", "./", 409),
        ("LOCAL", "skills", 201),
        # A local copy of the default marketplace is still the public repository.
        ("github:OpenHands/extensions", None, 409),
        ("https://github.com/openhands/extensions.git", None, 409),
        ("github:OpenHands/extensions", "plugins", 201),
    ],
)
@pytest.mark.asyncio
async def test_the_default_repository_cannot_be_added_again(
    client, default_marketplace, source, repo_path, status
):
    body = {"name": "again"} | ({"repo_path": repo_path} if repo_path else {})
    with patch(FETCH, return_value=(default_marketplace, "f" * 40)):
        response = await client.post(
            "/api/marketplaces",
            json={
                "source": str(default_marketplace) if source == "LOCAL" else source,
                **body,
            },
        )

    assert response.status_code == status


@pytest.mark.parametrize(
    ("left", "right", "same"),
    [
        (("github:a/b", None), ("https://github.com/a/b.git", ""), True),
        (("github:a/b", "plugins/x"), ("github:a/b", "./plugins/x/"), True),
        (("github:a/b", "plugins/x"), ("github:a/b", "plugins/y"), False),
        (("https://user:pw@github.com/a/b", None), ("github:a/b", None), True),
        (("/srv/repo/", None), ("/srv/repo", None), True),
        (("/srv/repo", None), ("/srv/other", None), False),
        (("/srv/repo", "plugins/x"), ("/srv/repo/plugins/x", None), True),
    ],
)
def test_source_location(left, right, same):
    assert (
        marketplaces_service.source_location(*left)
        == marketplaces_service.source_location(*right)
    ) is same


# -- install state --------------------------------------------------------------


async def _states(client, marketplace: str) -> dict[str, tuple]:
    response = await client.get(f"/api/marketplaces/catalog?marketplace={marketplace}")
    return {
        f"{e['kind']}:{e['name']}": (e["install_state"], e["installed_from"])
        for e in response.json()["entries"]
    }


@pytest.mark.parametrize(
    ("kind", "name", "record_source", "record_path", "expected"),
    [
        ("plugin", "acme-plugin", None, None, ("not_installed", None)),
        ("plugin", "acme-plugin", "ROOT", "plugins/acme-plugin", ("installed", None)),
        (
            "plugin",
            "acme-plugin",
            "github:other/repo",
            "plugins/acme-plugin",
            ("other_source", "github:other/repo"),
        ),
        ("skill", "acme-skill", "ROOT", "skills/acme-skill", ("installed", None)),
        (
            "app",
            "acme-app",
            "github:other/apps",
            None,
            ("other_source", "github:other/apps"),
        ),
    ],
)
@pytest.mark.asyncio
async def test_catalog_says_what_is_installed_from_where(
    client, tmp_path, installed, kind, name, record_source, record_path, expected
):
    root = _repo(tmp_path / "acme", "acme")
    await _add(client, root, name="acme")
    if record_source is not None:
        source = str(root) if record_source == "ROOT" else record_source
        installed[kind].append(_record(name, source, record_path))

    states = await _states(client, "acme")

    assert states[f"{kind}:{name}"] == expected


@pytest.mark.asyncio
async def test_public_skills_count_as_installed_and_templates_have_no_state(
    client, default_marketplace
):
    _write(
        default_marketplace / "automations" / "catalog" / "nightly" / "manifest.json",
        {"id": "nightly", "name": "Nightly"},
    )

    states = await _states(client, DEFAULT)

    assert states["skill:default-skill"] == ("installed", None)
    assert states["automation:nightly"] == (None, None)


@pytest.mark.asyncio
async def test_installing_flips_the_catalog_state(client, tmp_path, installs):
    root = _repo(tmp_path / "acme", "acme")
    await _add(client, root, name="acme", trusted=True)
    before = await _states(client, "acme")

    await client.post(
        "/api/marketplaces/acme/install",
        json={"kind": "plugin", "name": "acme-plugin"},
    )

    assert before["plugin:acme-plugin"][0] == "not_installed"
    assert (await _states(client, "acme"))["plugin:acme-plugin"][0] == "installed"


# -- MCP servers ------------------------------------------------------------------

HTTP = {"kind": "shttp", "url": "https://mcp.acme.test/v1"}
SSE = {"kind": "sse", "url": "https://mcp.acme.test/v1"}
STDIO = {"kind": "stdio", "command": "npx", "args": ["-y", "@acme/mcp"]}
HTTP_SERVER = {"url": HTTP["url"]}
STDIO_SERVER = {"command": "npx", "args": STDIO["args"]}


def _mcp_repo(root: Path, transport: dict | None) -> Path:
    _repo(root, "acme")
    options = (
        []
        if transport is None
        else [{"provider": "mcp", "transport": transport, "auth": {"strategy": "none"}}]
    )
    _write(
        root / "integrations" / "catalog" / "acme-mcp.json",
        {"id": "acme-mcp", "name": "Acme", "connectionOptions": options},
    )
    return root


@pytest.mark.parametrize(
    ("transport", "server", "state"),
    [
        (HTTP, {"url": "https://mcp.acme.test/v1/"}, "installed"),
        ({**HTTP, "url": HTTP["url"] + "/"}, HTTP_SERVER, "installed"),
        (HTTP, {"url": HTTP["url"], "transport": "sse"}, "not_installed"),
        (SSE, {"url": HTTP["url"], "transport": "sse"}, "installed"),
        (HTTP, {"url": "https://mcp.other.test/v1"}, "not_installed"),
        (
            STDIO,
            {"command": "npx", "args": [*STDIO["args"], "--repo", "/r"]},
            "installed",
        ),
        (STDIO, {"command": "npx", "args": ["-y"]}, "not_installed"),
        (STDIO, {"command": "uvx", "args": STDIO["args"]}, "not_installed"),
        (None, HTTP_SERVER, "not_installed"),
    ],
)
@pytest.mark.asyncio
async def test_mcp_state_matches_what_the_server_runs(
    client, tmp_path, server_stores, transport, server, state
):
    await _add(client, _mcp_repo(tmp_path / "acme", transport), name="acme")

    def configure(settings: PersistedSettings) -> PersistedSettings:
        settings.agent_settings.mcp_config = {"renamed": MCPServer(**server)}
        return settings

    server_stores.settings.update(configure)

    states = await _states(client, "acme")

    assert states["mcp:acme-mcp"] == (state, None)


@pytest.mark.parametrize(
    ("transport", "trusted", "body", "status"),
    [
        (HTTP, False, {"settings_key": "acme", "mcp_server": HTTP_SERVER}, 200),
        (STDIO, True, {"settings_key": "acme", "mcp_server": STDIO_SERVER}, 200),
        # A local server runs code on this machine.
        (STDIO, False, {"settings_key": "acme", "mcp_server": STDIO_SERVER}, 403),
        (HTTP, False, {"settings_key": "acme", "mcp_server": STDIO_SERVER}, 403),
        (HTTP, True, {"settings_key": "acme"}, 422),
        (HTTP, True, {"mcp_server": HTTP_SERVER}, 422),
    ],
)
@pytest.mark.asyncio
async def test_mcp_servers_install_through_the_marketplace(
    client, tmp_path, server_stores, transport, trusted, body, status
):
    root = _mcp_repo(tmp_path / "acme", transport)
    await _add(client, root, name="acme", trusted=trusted)

    response = await client.post(
        "/api/marketplaces/acme/install",
        json={"kind": "mcp", "name": "acme-mcp", **body},
    )

    assert response.status_code == status
    stored = server_stores.settings.load()
    config = stored.agent_settings.mcp_config if stored else {}
    assert list(config) == (["acme"] if status == 200 else [])
    if status == 200:
        assert (await _states(client, "acme"))["mcp:acme-mcp"][0] == "installed"


@pytest.mark.asyncio
async def test_an_mcp_key_is_not_overwritten(client, tmp_path):
    await _add(client, _mcp_repo(tmp_path / "acme", HTTP), name="acme")
    body = {
        "kind": "mcp",
        "name": "acme-mcp",
        "settings_key": "acme",
        "mcp_server": HTTP_SERVER,
    }

    first = await client.post("/api/marketplaces/acme/install", json=body)
    second = await client.post("/api/marketplaces/acme/install", json=body)

    assert (first.status_code, second.status_code) == (200, 409)


@pytest.mark.asyncio
async def test_mcp_servers_install_from_a_marketplace_with_a_token(
    client, tmp_path, server_stores
):
    root = _mcp_repo(tmp_path / "private", HTTP)
    server_stores.secrets.set_secret("ACME_TOKEN", TOKEN)
    with patch(FETCH, return_value=(root, "e" * 40)):
        await client.post(
            "/api/marketplaces",
            json={"source": "github:acme/private", "token_secret": "ACME_TOKEN"},
        )
        response = await client.post(
            "/api/marketplaces/private/install",
            json={
                "kind": "mcp",
                "name": "acme-mcp",
                "settings_key": "acme",
                "mcp_server": HTTP_SERVER,
            },
        )

    assert response.status_code == 200


def test_the_api_lists_exactly_the_kinds_the_server_reads():
    app = FastAPI()
    app.include_router(marketplaces_router.marketplaces_router, prefix="/api")

    schema = app.openapi()["components"]["schemas"]["MarketplaceCatalogEntry"]

    assert set(schema["properties"]["kind"]["enum"]) == {
        "skill",
        "plugin",
        *CATALOG_READERS,
    }
