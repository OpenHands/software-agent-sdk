"""Tests for /api/marketplaces: sources, the combined catalog and trusted installs."""

import json
from collections.abc import AsyncIterator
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
from openhands.agent_server.marketplaces_service import conversation_marketplaces
from openhands.agent_server.persistence import (
    MarketplaceSourceSettings,
    PersistedSettings,
    ServerStores,
)
from openhands.sdk.marketplace import MarketplaceRegistration
from openhands.sdk.plugin import PluginFetchError


def _write(path: Path, content: str | dict | list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else json.dumps(content))


def _repo(root: Path, name: str) -> Path:
    """A marketplace with one skill, one plugin and one MCP server."""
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
        root / "integrations" / "catalog" / f"{name}-mcp.json",
        {"id": f"{name}-mcp", "name": "MCP", "connectionOptions": []},
    )
    return root


@pytest.fixture(autouse=True)
def default_marketplace(tmp_path: Path, monkeypatch) -> Path:
    root = _repo(tmp_path / "extensions", "default")
    monkeypatch.setenv("EXTENSIONS_PATH", str(root))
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

    monkeypatch.setattr(marketplaces_router, "install_skill_endpoint", fake("skill"))
    monkeypatch.setattr(marketplaces_router, "install_plugin_endpoint", fake("plugin"))
    return calls


@pytest.fixture
async def client(server_stores: ServerStores) -> AsyncIterator[httpx.AsyncClient]:
    app = FastAPI()
    add_domain_error_handler(app)
    app.dependency_overrides[get_settings_store] = lambda: server_stores.settings
    app.dependency_overrides[get_secrets_store] = lambda: server_stores.secrets
    app.dependency_overrides[get_config] = lambda: Config()
    app.include_router(marketplaces_router.marketplaces_router, prefix="/api")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


async def _add(client, root: Path, **body) -> httpx.Response:
    return await client.post("/api/marketplaces", json={"source": str(root), **body})


@pytest.mark.asyncio
async def test_default_marketplace_is_listed_and_trusted(client):
    response = await client.get("/api/marketplaces")

    assert response.status_code == 200
    (default,) = response.json()
    assert default["name"] == "openhands-extensions"
    assert (default["scope"], default["trusted"], default["is_default"]) == (
        "instance",
        True,
        True,
    )


@pytest.mark.asyncio
async def test_public_catalog_switch_hides_the_default(client, monkeypatch):
    monkeypatch.setenv("OH_PUBLIC_CATALOG_ENABLED", "false")

    assert (await client.get("/api/marketplaces")).json() == []


@pytest.mark.asyncio
async def test_added_marketplace_is_stored_and_shares_the_catalog(
    client, tmp_path, server_stores
):
    response = await _add(client, _repo(tmp_path / "acme", "acme"), name="acme")

    assert response.status_code == 201
    added = response.json()
    assert (added["scope"], added["trusted"]) == ("personal", False)
    assert added["counts"] == {
        "skill": 1,
        "plugin": 1,
        "mcp": 1,
        "app": 0,
        "automation": 0,
    }
    stored = server_stores.settings.load()
    assert stored is not None
    assert [m.name for m in stored.marketplaces] == ["acme"]

    combined = (await client.get("/api/marketplaces/catalog")).json()
    assert [m["name"] for m in combined["marketplaces"]] == [
        "openhands-extensions",
        "acme",
    ]
    assert {e["marketplace"] for e in combined["entries"]} == {
        "openhands-extensions",
        "acme",
    }
    only = (await client.get("/api/marketplaces/catalog?marketplace=acme")).json()
    assert sorted(e["id"] for e in only["entries"]) == [
        "mcp:acme-mcp@acme",
        "plugin:acme-plugin@acme",
        "skill:acme-skill@acme",
    ]


@pytest.mark.asyncio
async def test_names_stay_unique_and_derivable(client, tmp_path):
    root = _repo(tmp_path / "acme", "acme")

    assert (await _add(client, root, name="openhands-extensions")).status_code == 409
    assert (await _add(client, root)).json()["name"] == "acme"
    assert (await _add(client, root)).status_code == 409
    assert (await _add(client, root, name="a/b")).status_code == 422


@pytest.mark.asyncio
async def test_unreachable_marketplace_does_not_hide_the_others(client):
    with patch(
        "openhands.sdk.marketplace.catalog.fetch_plugin_with_resolution",
        side_effect=PluginFetchError("cannot clone"),
    ):
        response = await client.post(
            "/api/marketplaces", json={"source": "github:acme/gone"}
        )
    assert response.status_code == 201
    assert response.json()["error_count"] == 1

    combined = (await client.get("/api/marketplaces/catalog")).json()
    assert [(e["marketplace"], e["entry"]) for e in combined["errors"]] == [
        ("gone", None)
    ]
    assert {e["marketplace"] for e in combined["entries"]} == {"openhands-extensions"}


@pytest.mark.asyncio
async def test_entries_that_run_code_need_a_trusted_marketplace(
    client, tmp_path, installs
):
    await _add(client, _repo(tmp_path / "acme", "acme"), name="acme")
    plugin = {"kind": "plugin", "name": "acme-plugin"}

    skill = await client.post(
        "/api/marketplaces/acme/install", json={"kind": "skill", "name": "acme-skill"}
    )
    refused = await client.post("/api/marketplaces/acme/install", json=plugin)
    trusted = await client.patch("/api/marketplaces/acme", json={"trusted": True})
    allowed = await client.post("/api/marketplaces/acme/install", json=plugin)

    assert skill.status_code == 200
    assert refused.status_code == 403
    assert trusted.json()["trusted"] is True
    assert allowed.status_code == 200
    assert [kind for kind, _ in installs] == ["skill", "plugin"]
    _, plugin_request = installs[1]
    assert plugin_request["source"] == str(
        (tmp_path / "acme" / "plugins" / "acme-plugin").resolve()
    )


@pytest.mark.asyncio
async def test_unknown_entries_and_kinds(client, installs):
    missing = await client.post(
        "/api/marketplaces/openhands-extensions/install",
        json={"kind": "skill", "name": "nope"},
    )
    mcp = await client.post(
        "/api/marketplaces/openhands-extensions/install",
        json={"kind": "mcp", "name": "default-mcp"},
    )

    assert missing.status_code == 404
    assert mcp.status_code == 422
    assert installs == []


@pytest.mark.asyncio
async def test_instance_marketplaces_cannot_be_changed(client):
    name = "openhands-extensions"

    assert (await client.delete(f"/api/marketplaces/{name}")).status_code == 403
    patched = await client.patch(f"/api/marketplaces/{name}", json={"trusted": False})
    assert patched.status_code == 403
    assert (await client.delete("/api/marketplaces/unknown")).status_code == 404


@pytest.mark.asyncio
async def test_remove_keeps_other_marketplaces(client, tmp_path, server_stores):
    await _add(client, _repo(tmp_path / "acme", "acme"), name="acme")

    assert (await client.delete("/api/marketplaces/acme")).status_code == 204
    assert [m["name"] for m in (await client.get("/api/marketplaces")).json()] == [
        "openhands-extensions"
    ]
    stored = server_stores.settings.load()
    assert stored is not None and stored.marketplaces == []


@pytest.mark.asyncio
async def test_token_is_used_to_fetch_and_never_returned(
    client, tmp_path, server_stores
):
    root = _repo(tmp_path / "private", "private")
    missing = await client.post(
        "/api/marketplaces",
        json={"source": "github:acme/private", "token_secret": "ACME_TOKEN"},
    )
    assert missing.status_code == 422

    server_stores.secrets.set_secret("ACME_TOKEN", "ghp_s3cret")
    fetched: list[str] = []

    def fake_fetch(*, source, **_kwargs):
        fetched.append(source)
        return root, "b" * 40

    with patch(
        "openhands.sdk.marketplace.catalog.fetch_plugin_with_resolution",
        side_effect=fake_fetch,
    ):
        added = await client.post(
            "/api/marketplaces",
            json={"source": "github:acme/private", "token_secret": "ACME_TOKEN"},
        )
        catalog = await client.get("/api/marketplaces/catalog?marketplace=private")

    assert added.status_code == 201
    assert fetched == ["https://x-access-token:ghp_s3cret@github.com/acme/private.git"]
    assert "ghp_s3cret" not in added.text + catalog.text
    sources = {
        e["install_source"]["source"]
        for e in catalog.json()["entries"]
        if e["install_source"]
    }
    assert sources == {"github:acme/private"}

    install = await client.post(
        "/api/marketplaces/private/install",
        json={"kind": "skill", "name": "private-skill"},
    )
    assert install.status_code == 422


def test_conversations_load_trusted_auto_load_marketplaces_without_tokens():
    def stored(name: str, **kwargs) -> MarketplaceSourceSettings:
        return MarketplaceSourceSettings(
            name=name, source=f"github:acme/{name}", **kwargs
        )

    settings = PersistedSettings(
        marketplaces=[
            stored("loaded", trusted=True, auto_load=True),
            stored("untrusted", auto_load=True),
            stored("not-auto", trusted=True),
            stored("tokened", trusted=True, auto_load=True, token_secret="T"),
        ]
    )

    assert conversation_marketplaces(settings, []) == [
        MarketplaceRegistration(
            name="loaded", source="github:acme/loaded", auto_load=True
        )
    ]
    # An instance marketplace of the same name hides the personal one.
    hidden_by = [MarketplaceRegistration(name="loaded", source="github:ops/loaded")]
    assert conversation_marketplaces(settings, hidden_by) == []


@pytest.mark.asyncio
async def test_hidden_personal_marketplace_can_still_be_removed(server_stores):
    server_stores.settings.update(
        lambda s: s.model_copy(
            update={
                "marketplaces": [
                    MarketplaceSourceSettings(name="acme", source="github:me/acme")
                ]
            }
        )
    )
    app = FastAPI()
    add_domain_error_handler(app)
    app.dependency_overrides[get_settings_store] = lambda: server_stores.settings
    app.dependency_overrides[get_secrets_store] = lambda: server_stores.secrets
    app.dependency_overrides[get_config] = lambda: Config(
        registered_marketplaces=[
            MarketplaceRegistration(name="acme", source="github:ops/acme")
        ]
    )
    app.include_router(marketplaces_router.marketplaces_router, prefix="/api")
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        listed = (await c.get("/api/marketplaces")).json()
        removed = await c.delete("/api/marketplaces/acme")
        default = await c.delete("/api/marketplaces/openhands-extensions")

    assert [(m["name"], m["scope"]) for m in listed] == [
        ("openhands-extensions", "instance"),
        ("acme", "instance"),
    ]
    assert removed.status_code == 204
    assert default.status_code == 403
    stored = server_stores.settings.load()
    assert stored is not None and stored.marketplaces == []


def test_failed_fetch_is_retried_after_a_minute(monkeypatch):
    calls: list[str] = []

    def failing_fetch(*, source, **_kwargs):
        calls.append(source)
        raise PluginFetchError("network down")

    source = marketplaces_service.ScopedSource(
        registration=MarketplaceRegistration(name="x", source="github:acme/x"),
        scope="personal",
        trusted=False,
        token_secret=None,
        is_default=False,
    )
    now = marketplaces_service.utc_now()
    with patch(
        "openhands.sdk.marketplace.catalog.fetch_plugin_with_resolution",
        side_effect=failing_fetch,
    ):
        monkeypatch.setattr(marketplaces_service, "utc_now", lambda: now)
        marketplaces_service.get_catalog(source, lambda _: None)
        marketplaces_service.get_catalog(source, lambda _: None)
        later = now + marketplaces_service.FAILED_FETCH_RETRY * 2
        monkeypatch.setattr(marketplaces_service, "utc_now", lambda: later)
        marketplaces_service.get_catalog(source, lambda _: None)

    assert len(calls) == 2


def test_token_is_not_added_to_a_url_with_credentials():
    assert (
        marketplaces_service._token_url("https://u:p@example.com/a/b.git", "T") is None
    )
    assert (
        marketplaces_service._token_url("github:acme/x", "T")
        == "https://x-access-token:${T}@github.com/acme/x.git"
    )
