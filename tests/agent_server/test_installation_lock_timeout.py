"""How plugin, skill and Canvas requests answer when the installation metadata
can't be used as it is.

- The lock times out: 503, not a 500 or a 422. Another holder keeps the real
  lock file locked while each endpoint runs, with the timeout cut to 0.2 s.
- The file is unreadable: 409, and the file is left unchanged.
- The file is unparseable: it is moved aside and rebuilt, and requests work.

Goes through ``create_app`` because the mapping is an app-level exception
handler. No response shows the local path.
"""

import json
import os
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from filelock import FileLock

from openhands.agent_server.api import create_app
from openhands.agent_server.config import Config
from openhands.sdk.extensions.installation import metadata as metadata_module

from .canvas_extensions.conftest import write_extension


_BUSY_DETAIL = (
    "Another plugin, skill or extension operation is in progress. Please retry."
)
_UNLOADABLE_DETAIL = "Installation metadata file could not be loaded"

# Every route that opens a metadata write session.
_WRITE_SESSION_ROUTES = [
    ("plugins", "POST", "/api/plugins/install", "source"),
    ("plugins", "GET", "/api/plugins/installed", None),
    ("plugins", "PATCH", "/api/plugins/installed/demo-plugin", {"enabled": False}),
    ("plugins", "DELETE", "/api/plugins/installed/demo-plugin", None),
    ("plugins", "POST", "/api/plugins/installed/demo-plugin/refresh", None),
    ("plugins", "GET", "/api/plugins/marketplace", None),
    ("skills", "POST", "/api/skills/install", "source"),
    ("skills", "GET", "/api/skills/installed", None),
    ("skills", "PATCH", "/api/skills/installed/demo-skill", {"enabled": False}),
    ("skills", "DELETE", "/api/skills/installed/demo-skill", None),
    ("skills", "POST", "/api/skills/installed/demo-skill/refresh", None),
    ("skills", "GET", "/api/skills/marketplace", None),
    ("canvas", "POST", "/api/canvas-extensions/install", "source"),
    ("canvas", "GET", "/api/canvas-extensions/installed", None),
    (
        "canvas",
        "PATCH",
        "/api/canvas-extensions/installed/demo-canvas",
        {"enabled": True},
    ),
    ("canvas", "DELETE", "/api/canvas-extensions/installed/demo-canvas", None),
    (
        "canvas",
        "DELETE",
        "/api/canvas-extensions/installed/demo-canvas/backend/secret-grant",
        None,
    ),
]

_DEMO_NAMES = {
    "plugins": "demo-plugin",
    "skills": "demo-skill",
    "canvas": "demo-canvas",
}


def _request_body(
    store: str, json_body: dict | str | None, tmp_path: Path
) -> dict | None:
    if json_body == "source":
        # A force reinstall from a fresh source, so the request gets past the
        # "already installed" check and fetching, up to the lock.
        return {"source": str(tmp_path / "src" / _DEMO_NAMES[store]), "force": True}
    assert not isinstance(json_body, str)
    return json_body


@pytest.fixture
def stores(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    plugins = tmp_path / "plugins-installed"
    skills = tmp_path / "skills-installed"
    canvas = tmp_path / "canvas-installed"
    for store in (plugins, skills, canvas):
        store.mkdir()
    monkeypatch.setattr(
        "openhands.sdk.plugin.installed.DEFAULT_INSTALLED_PLUGINS_DIR", plugins
    )
    monkeypatch.setattr(
        "openhands.sdk.skills.installed.DEFAULT_INSTALLED_SKILLS_DIR", skills
    )
    monkeypatch.setattr(
        "openhands.agent_server.canvas_extensions.installed."
        "get_installed_canvas_extensions_dir",
        lambda: canvas,
    )
    # The marketplace routes clone their catalog with git before listing.
    empty_repo = tmp_path / "empty-marketplace-repo"
    empty_repo.mkdir()
    for service in ("plugins_service", "skills_service"):
        monkeypatch.setattr(
            f"openhands.agent_server.{service}.update_skills_repository",
            lambda *args, **kwargs: empty_repo,
        )
    return {"plugins": plugins, "skills": skills, "canvas": canvas}


@pytest.fixture
def client(tmp_path: Path, stores: dict[str, Path]) -> TestClient:
    client = TestClient(
        create_app(Config(session_api_keys=[])), raise_server_exceptions=False
    )
    plugin = tmp_path / "src" / "demo-plugin"
    (plugin / ".plugin").mkdir(parents=True)
    (plugin / ".plugin" / "plugin.json").write_text(
        json.dumps({"name": "demo-plugin", "version": "1.0.0", "description": "x"})
    )
    skill = tmp_path / "src" / "demo-skill"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: demo-skill\ndescription: A test skill\n---\nBody\n"
    )
    canvas = write_extension(tmp_path / "src" / "demo-canvas", name="demo-canvas")
    for route, source in (
        ("/api/plugins/install", plugin),
        ("/api/skills/install", skill),
        ("/api/canvas-extensions/install", canvas),
    ):
        response = client.post(route, json={"source": str(source)})
        assert response.status_code == 200, response.text
    return client


@pytest.mark.parametrize(
    ("store", "method", "path", "json_body"), _WRITE_SESSION_ROUTES
)
def test_lock_timeout_returns_503(
    client: TestClient,
    stores: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    store: str,
    method: str,
    path: str,
    json_body: dict | str | None,
):
    monkeypatch.setattr(metadata_module, "_LOCK_TIMEOUT_SECONDS", 0.2)

    held = FileLock(stores[store] / ".metadata.lock")
    with held:
        response = client.request(
            method, path, json=_request_body(store, json_body, tmp_path)
        )

    assert response.status_code == 503, response.text
    # The client is told to retry and never sees the local path.
    assert _BUSY_DETAIL in response.json()["exception"]
    assert str(stores[store]) not in response.text


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
@pytest.mark.skipif(
    getattr(os, "geteuid", lambda: -1)() == 0,
    reason="root bypasses file permissions",
)
@pytest.mark.parametrize(
    ("store", "method", "path", "json_body"),
    # A refresh looks the extension up without the lock first, and an
    # unreadable file reads as empty there, so it answers 404.
    [route for route in _WRITE_SESSION_ROUTES if not route[2].endswith("/refresh")],
)
def test_unreadable_metadata_returns_409_and_is_left_unchanged(
    client: TestClient,
    stores: dict[str, Path],
    tmp_path: Path,
    store: str,
    method: str,
    path: str,
    json_body: dict | str | None,
):
    metadata_path = stores[store] / ".installed.json"
    content = metadata_path.read_bytes()
    metadata_path.chmod(0)
    try:
        response = client.request(
            method, path, json=_request_body(store, json_body, tmp_path)
        )
    finally:
        metadata_path.chmod(0o644)

    assert response.status_code == 409, response.text
    assert response.json() == {"detail": _UNLOADABLE_DETAIL}
    assert str(stores[store]) not in response.text
    assert metadata_path.read_bytes() == content


@pytest.mark.parametrize(
    ("store", "prefix", "list_key"),
    [
        ("plugins", "/api/plugins", "plugins"),
        ("skills", "/api/skills", "skills"),
        ("canvas", "/api/canvas-extensions", "canvas_extensions"),
    ],
)
def test_truncated_metadata_is_moved_aside_and_rebuilt(
    client: TestClient,
    stores: dict[str, Path],
    tmp_path: Path,
    store: str,
    prefix: str,
    list_key: str,
):
    """A torn file no longer blocks every write: listing moves it aside and
    rebuilds it from the installed directories, and later writes work."""
    name = _DEMO_NAMES[store]
    metadata_path = stores[store] / ".installed.json"
    original = metadata_path.read_bytes()
    truncated = original[: len(original) // 2]
    metadata_path.write_bytes(truncated)

    listed = client.get(f"{prefix}/installed")

    assert listed.status_code == 200, listed.text
    assert [item["name"] for item in listed.json()[list_key]] == [name]
    backups = list(stores[store].glob(".installed.json.corrupt-*"))
    assert [backup.read_bytes() for backup in backups] == [truncated]
    for method, path, json_body in (
        ("PATCH", f"{prefix}/installed/{name}", {"enabled": False}),
        ("POST", f"{prefix}/install", "source"),
        ("DELETE", f"{prefix}/installed/{name}", None),
    ):
        response = client.request(
            method, path, json=_request_body(store, json_body, tmp_path)
        )
        assert response.status_code == 200, f"{method} {path}: {response.text}"
