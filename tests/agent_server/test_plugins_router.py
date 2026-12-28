"""Tests for the installed-plugin management router (plugins_router).

Drives the endpoints through a TestClient against a temp install store (the SDK
default install dir is redirected), so nothing touches the real ~/.openhands.
"""

import json
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import cast
from unittest.mock import patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openhands.agent_server.api import add_domain_error_handler
from openhands.agent_server.config import Config, WebhookSpec
from openhands.agent_server.dependencies import get_config
from openhands.agent_server.plugins_router import plugins_router
from openhands.sdk.plugin import Plugin, PluginFetchError


def _make_installable_plugin(plugin_dir: Path, name: str) -> Path:
    """Create a minimal installable plugin directory (manifest only)."""
    manifest_dir = plugin_dir / ".plugin"
    manifest_dir.mkdir(parents=True, exist_ok=True)
    (manifest_dir / "plugin.json").write_text(
        json.dumps({"name": name, "version": "1.0.0", "description": name})
    )
    return plugin_dir


@pytest.fixture
def client(tmp_path: Path, monkeypatch) -> TestClient:
    """A TestClient whose install store is an isolated temp directory."""
    store = tmp_path / "installed-store"
    store.mkdir()
    monkeypatch.setattr(
        "openhands.sdk.plugin.installed.DEFAULT_INSTALLED_PLUGINS_DIR", store
    )
    app = FastAPI()
    add_domain_error_handler(app)
    app.include_router(plugins_router)
    app.dependency_overrides[get_config] = lambda: Config()
    return TestClient(app)


def test_install_then_get_by_name(client: TestClient, tmp_path: Path):
    src = _make_installable_plugin(tmp_path / "src", "demo-plugin")

    install = client.post("/plugins/install", json={"source": str(src)})

    assert install.status_code == 200
    assert install.json()["name"] == "demo-plugin"
    assert install.json()["enabled"] is True

    got = client.get("/plugins/installed/demo-plugin")
    assert got.status_code == 200
    assert got.json()["name"] == "demo-plugin"


def test_patch_toggles_enabled_state(client: TestClient, tmp_path: Path):
    src = _make_installable_plugin(tmp_path / "src", "demo-plugin")
    client.post("/plugins/install", json={"source": str(src)})

    disabled = client.patch("/plugins/installed/demo-plugin", json={"enabled": False})
    assert disabled.status_code == 200
    assert disabled.json()["enabled"] is False
    assert client.get("/plugins/installed/demo-plugin").json()["enabled"] is False

    enabled = client.patch("/plugins/installed/demo-plugin", json={"enabled": True})
    assert enabled.json()["enabled"] is True


def test_uninstall_removes_from_installed_list(client: TestClient, tmp_path: Path):
    src = _make_installable_plugin(tmp_path / "src", "demo-plugin")
    client.post("/plugins/install", json={"source": str(src)})

    def installed_names() -> list[str]:
        return [p["name"] for p in client.get("/plugins/installed").json()["plugins"]]

    assert "demo-plugin" in installed_names()

    deleted = client.delete("/plugins/installed/demo-plugin")
    assert deleted.status_code == 200
    assert "demo-plugin" not in installed_names()


def test_install_existing_without_force_returns_409(client: TestClient, tmp_path: Path):
    src = _make_installable_plugin(tmp_path / "src", "demo-plugin")
    assert client.post("/plugins/install", json={"source": str(src)}).status_code == 200

    conflict = client.post("/plugins/install", json={"source": str(src)})
    assert conflict.status_code == 409


def test_install_fetch_error_returns_400(client: TestClient):
    with patch(
        "openhands.agent_server.plugins_router.service_install_plugin",
        side_effect=PluginFetchError("unknown ref"),
    ):
        response = client.post(
            "/plugins/install",
            json={"source": "github:owner/repo", "ref": "missing-ref"},
        )

    assert response.status_code == 400
    assert response.json()["detail"] == (
        "Failed to fetch plugin source. Check that the source is valid."
    )


def test_missing_plugin_returns_404(client: TestClient):
    assert client.get("/plugins/installed/ghost").status_code == 404
    assert (
        client.patch("/plugins/installed/ghost", json={"enabled": False}).status_code
        == 404
    )
    assert client.delete("/plugins/installed/ghost").status_code == 404
    assert client.post("/plugins/installed/ghost/refresh").status_code == 404


def test_refresh_returns_updated_plugin(client: TestClient, tmp_path: Path):
    src = _make_installable_plugin(tmp_path / "src", "demo-plugin")
    client.post("/plugins/install", json={"source": str(src)})

    refreshed = client.post("/plugins/installed/demo-plugin/refresh")

    assert refreshed.status_code == 200
    assert refreshed.json()["plugin"]["name"] == "demo-plugin"


def test_refresh_with_a_concurrent_list_keeps_a_disabled_plugin_disabled(
    client: TestClient, tmp_path: Path, monkeypatch
):
    """#5985 through the API: a GET /plugins/installed while a refresh copies
    the new version must not prune the plugin's entry, which would make the
    refresh re-enable a disabled plugin.
    """
    src = _make_installable_plugin(tmp_path / "src", "demo-plugin")
    client.post("/plugins/install", json={"source": str(src)})
    client.patch("/plugins/installed/demo-plugin", json={"enabled": False})
    store = (tmp_path / "installed-store").resolve()
    real_copytree = shutil.copytree
    listed = []

    def copytree(source, destination, *args, **kwargs):
        if Path(destination).is_relative_to(store) and not listed:
            thread = threading.Thread(
                target=lambda: listed.append(client.get("/plugins/installed"))
            )
            thread.start()
            thread.join(10)
        return real_copytree(source, destination, *args, **kwargs)

    monkeypatch.setattr(shutil, "copytree", copytree)

    refreshed = client.post("/plugins/installed/demo-plugin/refresh")

    assert refreshed.status_code == 200
    assert len(listed) == 1, "the refresh did not copy into the install store"
    assert listed[0].status_code == 200
    assert [(p["name"], p["enabled"]) for p in listed[0].json()["plugins"]] == [
        ("demo-plugin", False)
    ]
    plugin = client.get("/plugins/installed/demo-plugin").json()
    assert (plugin["enabled"], plugin["source"]) == (False, str(src))


def test_refresh_of_a_plugin_uninstalled_meanwhile_is_404(
    client: TestClient, tmp_path: Path, monkeypatch
):
    """A DELETE that lands while a refresh copies the new version wins: the
    refresh answers 404 instead of reinstalling the plugin as enabled."""
    src = _make_installable_plugin(tmp_path / "src", "demo-plugin")
    client.post("/plugins/install", json={"source": str(src)})
    client.patch("/plugins/installed/demo-plugin", json={"enabled": False})
    store = (tmp_path / "installed-store").resolve()
    real_copytree = shutil.copytree
    deleted = []

    def copytree(source, destination, *args, **kwargs):
        if Path(destination).is_relative_to(store) and not deleted:
            thread = threading.Thread(
                target=lambda: deleted.append(
                    client.delete("/plugins/installed/demo-plugin")
                )
            )
            thread.start()
            thread.join(10)
        return real_copytree(source, destination, *args, **kwargs)

    monkeypatch.setattr(shutil, "copytree", copytree)

    refreshed = client.post("/plugins/installed/demo-plugin/refresh")

    assert [response.status_code for response in deleted] == [200]
    assert refreshed.status_code == 404
    assert client.get("/plugins/installed/demo-plugin").status_code == 404


def test_refresh_vanished_source_is_400_and_keeps_plugin(
    client: TestClient, tmp_path: Path
):
    src = _make_installable_plugin(tmp_path / "src", "demo-plugin")
    assert client.post("/plugins/install", json={"source": str(src)}).status_code == 200
    shutil.rmtree(src)

    refreshed = client.post("/plugins/installed/demo-plugin/refresh")

    assert refreshed.status_code == 400
    assert "fetch" in refreshed.json()["detail"].lower()
    kept = client.get("/plugins/installed/demo-plugin")
    assert kept.status_code == 200
    assert kept.json()["enabled"] is True


def test_refresh_invalid_manifest_is_422_and_keeps_plugin(
    client: TestClient, tmp_path: Path
):
    src = _make_installable_plugin(tmp_path / "src", "demo-plugin")
    assert client.post("/plugins/install", json={"source": str(src)}).status_code == 200
    (src / ".plugin" / "plugin.json").write_text("{bad json")

    refreshed = client.post("/plugins/installed/demo-plugin/refresh")

    assert refreshed.status_code == 422
    kept = client.get("/plugins/installed/demo-plugin")
    assert kept.status_code == 200
    assert kept.json()["version"] == "1.0.0"

    _make_installable_plugin(src, "demo-plugin")
    assert client.post("/plugins/installed/demo-plugin/refresh").status_code == 200


def test_refresh_adopted_local_plugin_is_400(client: TestClient, tmp_path: Path):
    store = tmp_path / "installed-store"
    _make_installable_plugin(store / "demo-plugin", "demo-plugin")
    # Listing adopts the hand-copied directory with source "local".
    assert client.get("/plugins/installed").status_code == 200
    assert client.get("/plugins/installed/demo-plugin").json()["source"] == "local"

    refreshed = client.post("/plugins/installed/demo-plugin/refresh")

    assert refreshed.status_code == 400
    assert client.get("/plugins/installed/demo-plugin").status_code == 200


def test_installed_plugin_carries_bundled_skills(client: TestClient, tmp_path: Path):
    src = _make_installable_plugin(tmp_path / "src", "demo-plugin")
    commands = src / "commands"
    commands.mkdir()
    (commands / "greet.md").write_text("---\ndescription: Say hello\n---\nHello!")
    client.post("/plugins/install", json={"source": str(src)})

    listed = client.get("/plugins/installed")

    assert listed.status_code == 200
    assert listed.json()["plugins"][0]["skills"] == [
        {"name": "demo-plugin:greet", "description": "Say hello"}
    ]


def test_installed_plugin_lists_files_excluding_git_internals(
    client: TestClient, tmp_path: Path
):
    src = _make_installable_plugin(tmp_path / "src", "demo-plugin")
    (src / "README.md").write_text("# Demo")
    (src / ".git").mkdir()
    (src / ".git" / "config").write_text("[core]")
    client.post("/plugins/install", json={"source": str(src)})

    got = client.get("/plugins/installed/demo-plugin")

    assert got.status_code == 200
    assert got.json()["files"] == [".plugin/plugin.json", "README.md"]


def test_corrupt_installed_plugin_degrades_to_metadata_only(
    client: TestClient, tmp_path: Path
):
    src = _make_installable_plugin(tmp_path / "src", "demo-plugin")
    install = client.post("/plugins/install", json={"source": str(src)})
    manifest = Path(install.json()["install_path"]) / ".plugin" / "plugin.json"
    manifest.write_text("{not json")

    got = client.get("/plugins/installed/demo-plugin")

    assert got.status_code == 200
    assert got.json()["name"] == "demo-plugin"
    assert got.json()["skills"] is None
    assert got.json()["files"] is None


def test_list_available_returns_plugin_summaries(
    client: TestClient, tmp_path: Path, monkeypatch
):
    # load_available_plugins ships with a different ticket; inject a stub so the
    # lazily-imported symbol resolves here.
    plugin = Plugin.load(
        _make_installable_plugin(tmp_path / "avail", "available-plugin")
    )
    monkeypatch.setattr(
        "openhands.sdk.plugin.load_available_plugins",
        lambda **kwargs: {plugin.name: plugin},
        raising=False,
    )

    resp = client.post("/plugins", json={"load_user": True, "load_project": False})

    assert resp.status_code == 200
    assert resp.json() == {
        "plugins": [
            {
                "name": "available-plugin",
                "version": "1.0.0",
                "description": "available-plugin",
                "path": plugin.path,
                "skills": [],
                "files": [".plugin/plugin.json"],
            }
        ]
    }


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _make_git_plugin_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "git-plugin"
    plugin = repo / "plugins" / "demo"
    (plugin / ".plugin").mkdir(parents=True)
    (plugin / "commands").mkdir()
    (plugin / ".plugin" / "plugin.json").write_text(
        json.dumps(
            {
                "name": "demo-plugin",
                "version": "1.0.0",
                "automation": {"runner": "conversation"},
            }
        )
    )
    (plugin / "commands" / "run.md").write_text("---\ndescription: Run\n---\nRun it")
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test")
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")
    return repo, _git(repo, "rev-parse", "HEAD")


def test_fetch_endpoint_pins_without_installing(
    client: TestClient, tmp_path: Path, monkeypatch
):
    repo, sha = _make_git_plugin_repo(tmp_path)
    monkeypatch.setattr(
        "openhands.sdk.plugin.strict_fetch.DEFAULT_CACHE_DIR", tmp_path / "cache"
    )

    before = client.get("/plugins/installed").json()
    resp = client.post(
        "/plugins/fetch",
        json={
            "source": f"file://{repo}",
            "ref": "HEAD",
            "repo_path": "plugins/demo",
        },
    )
    after = client.get("/plugins/installed").json()

    assert resp.status_code == 200
    body = resp.json()
    assert body["resolved_ref"] == sha
    assert sha in body["path"]
    assert body["source"] == f"file://{repo}"
    assert body["repo_path"] == "plugins/demo"
    assert body["manifest"]["automation"] == {"runner": "conversation"}
    assert body["commands"] == ["run"]
    assert before == after


def test_fetch_endpoint_returns_structured_error(client: TestClient):
    resp = client.post(
        "/plugins/fetch",
        json={"source": "https://x-access-token:${TOKEN}@example.invalid/repo.git"},
    )

    assert resp.status_code == 422
    assert resp.json()["detail"] == {
        "code": "missing_secret",
        "message": "Missing secret: TOKEN",
    }


def test_fetch_endpoint_invalid_expanded_source_is_structured_and_redacted(
    client: TestClient,
):
    secret_value = "supersecretvalue"

    resp = client.post(
        "/plugins/fetch",
        json={
            "source": "${TOKEN}",
            "secrets": {
                "TOKEN": {"kind": "StaticSecret", "value": secret_value},
            },
        },
    )

    assert resp.status_code == 422
    assert resp.json()["detail"] == {
        "code": "invalid_source",
        "message": "Invalid plugin source.",
    }
    assert secret_value not in resp.text


CALLBACK_KEY = "fake-callback-key"


@pytest.fixture
def lookup_server():
    """A server that answers a lookup only for the callback key, like Enterprise."""
    answers: dict[str, str] = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers.get("X-Callback-Key") != CALLBACK_KEY:
                self.send_response(401)
                self.end_headers()
                return
            self.send_response(200)
            self.end_headers()
            self.wfile.write(answers["value"].encode())

        def log_message(self, format, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", answers
    server.shutdown()


def _fetch_with_lookup(client: TestClient, lookup_url: str, webhooks):
    app = cast(FastAPI, client.app)
    app.dependency_overrides[get_config] = lambda: Config(webhooks=webhooks)
    return client.post(
        "/plugins/fetch",
        json={
            "source": "${SRC}",
            "repo_path": "plugins/demo",
            "secrets": {
                "SRC": {
                    "kind": "LookupSecret",
                    "url": f"{lookup_url}/api/v1/webhooks/secrets",
                }
            },
        },
    )


def test_fetch_redeems_a_lookup_secret_with_its_webhook_headers(
    client: TestClient, tmp_path: Path, monkeypatch, lookup_server
):
    repo, sha = _make_git_plugin_repo(tmp_path)
    monkeypatch.setattr(
        "openhands.sdk.plugin.strict_fetch.DEFAULT_CACHE_DIR", tmp_path / "cache"
    )
    base_url, answers = lookup_server
    answers["value"] = f"file://{repo}"
    webhook = WebhookSpec(
        base_url=f"{base_url}/api/v1/webhooks",
        headers={"X-Callback-Key": CALLBACK_KEY},
    )

    resp = _fetch_with_lookup(client, base_url, [webhook])

    assert resp.status_code == 200
    assert resp.json()["resolved_ref"] == sha


def test_fetch_sends_no_webhook_headers_to_another_server(
    client: TestClient, tmp_path: Path, monkeypatch, lookup_server
):
    repo, _ = _make_git_plugin_repo(tmp_path)
    base_url, answers = lookup_server
    answers["value"] = f"file://{repo}"
    other = WebhookSpec(
        base_url="http://other.invalid/api/v1/webhooks",
        headers={"X-Callback-Key": CALLBACK_KEY},
    )

    with pytest.raises(httpx.HTTPStatusError) as exc:
        _fetch_with_lookup(client, base_url, [other])

    assert exc.value.response.status_code == 401
