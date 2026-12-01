"""Tests for /api/marketplaces: sources, the combined catalog and trusted installs."""

import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI

from openhands.agent_server import marketplaces_router, marketplaces_service
from openhands.agent_server.api import add_domain_error_handler
from openhands.agent_server.config import Config
from openhands.agent_server.dependencies import (
    get_config,
    get_secrets_store,
    get_settings_store,
)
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
from openhands.sdk.marketplace import MarketplaceRegistration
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


@pytest.fixture
def installs(monkeypatch) -> list[tuple[str, dict]]:
    """Record installs instead of writing to ~/.openhands."""
    calls: list[tuple[str, dict]] = []

    def fake(kind: str):
        def install(request, *_args):
            calls.append((kind, request.model_dump()))

        return install

    async def fake_app(request, _http_request):
        calls.append(("app", request.model_dump()))

    monkeypatch.setattr(marketplaces_router, "install_skill_endpoint", fake("skill"))
    monkeypatch.setattr(marketplaces_router, "install_plugin_endpoint", fake("plugin"))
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
        add_domain_error_handler(app)
        app.dependency_overrides[get_settings_store] = lambda: server_stores.settings
        app.dependency_overrides[get_secrets_store] = lambda: server_stores.secrets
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
    assert added["counts"] == {
        "skill": 1,
        "plugin": 1,
        "mcp": 1,
        "app": 1,
        "automation": 0,
    }
    stored = server_stores.settings.load()
    assert stored is not None and [m.name for m in stored.marketplaces] == ["acme"]
    combined = (await client.get("/api/marketplaces/catalog")).json()
    assert {e["marketplace"] for e in combined["entries"]} == {DEFAULT, "acme"}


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
    assert all(m["trusted"] for m in listed)


@pytest.mark.asyncio
async def test_hidden_personal_marketplace_can_still_be_removed(
    make_client, server_stores
):
    _store(
        server_stores, MarketplaceSourceSettings(name="acme", source="github:me/acme")
    )
    registered = [MarketplaceRegistration(name="acme", source="github:ops/acme")]
    async with make_client(registered) as c:
        listed = (await c.get("/api/marketplaces")).json()
        removed = await c.delete("/api/marketplaces/acme")
        again = await c.delete("/api/marketplaces/acme")

    assert [(m["name"], m["source"]) for m in listed] == [
        (DEFAULT, listed[0]["source"]),
        ("acme", "github:ops/acme"),
    ]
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
    def broken(*_args, **_kwargs):
        raise RuntimeError("wrong key")

    monkeypatch.setattr(server_stores.settings, "load", broken)
    monkeypatch.setattr(server_stores.settings, "update", broken)

    response = await client.request(
        method,
        "/api/marketplaces",
        json={"source": "github:a/b"} if method == "POST" else None,
    )

    assert response.status_code == 409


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
        # MCP servers and templates are configured by the client.
        ("acme", True, "mcp", "acme-mcp", 422),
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
    assert marketplaces_service._token_url(source, "T") == expected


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
