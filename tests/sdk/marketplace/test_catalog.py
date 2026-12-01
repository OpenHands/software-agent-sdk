"""Tests for reading every kind a marketplace repository ships."""

import json
from pathlib import Path
from unittest.mock import patch

from openhands.sdk.marketplace import MarketplaceRegistration
from openhands.sdk.marketplace.catalog import CatalogInstallSource, load_catalog
from openhands.sdk.plugin import PluginFetchError


def _write(path: Path, content: str | dict | list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = content if isinstance(content, str) else json.dumps(content)
    path.write_text(text)


def _skill(folder: Path, name: str) -> None:
    _write(
        folder / "SKILL.md",
        f"---\nname: {name}\ndescription: The {name} skill.\n---\n\nUse it.\n",
    )


def _extensions_repo(root: Path) -> Path:
    """A small repository laid out like OpenHands/extensions."""
    _write(
        root / "marketplaces" / "default.json",
        {
            "name": "acme",
            "owner": {"name": "Acme"},
            "plugins": [
                {
                    "name": "github",
                    "source": "./skills/github",
                    "description": "GitHub skill",
                    "category": "integration",
                    "keywords": ["git"],
                },
                {"name": "pr-review", "source": "./plugins/pr-review"},
            ],
        },
    )
    # The manifest is a symlink, as in OpenHands/extensions.
    (root / ".plugin").mkdir()
    (root / ".plugin" / "marketplace.json").symlink_to("../marketplaces/default.json")
    _skill(root / "skills" / "github", "github")
    # Extensions skills carry a plugin manifest; it does not make them plugins.
    _write(root / "skills" / "github" / ".plugin" / "plugin.json", {"name": "github"})
    _write(root / "plugins" / "pr-review" / "hooks" / "hooks.json", {})

    _write(
        root / "integrations" / "catalog" / "linear.json",
        {
            "id": "linear",
            "name": "Linear",
            "description": "Issues",
            "categories": ["Planning"],
            "keywords": ["issues"],
            "connectionOptions": [
                {"id": "api", "transport": {"kind": "shttp", "url": "https://x"}}
            ],
        },
    )
    _write(
        root / "integrations" / "catalog" / "local-db.json",
        {
            "id": "local-db",
            "name": "Local DB",
            "connectionOptions": [
                {"id": "local", "transport": {"kind": "stdio", "command": "uvx"}}
            ],
        },
    )
    _write(root / "integrations" / "catalog" / "README.md", "not an entry")
    _write(
        root / "apps" / "catalog.json",
        [
            {
                "id": "whiteboard",
                "name": "Whiteboard",
                "description": "Boards",
                "source": "./apps/whiteboard",
                "beta": True,
            }
        ],
    )
    _write(
        root / "automations" / "catalog" / "triage" / "manifest.json",
        {
            "id": "triage",
            "name": "Issue triage",
            "category": "Triage",
            "requires": {
                "integrations": {"github": {}, "slack": {}},
                "builtInIntegrations": ["gitlab"],
            },
        },
    )
    return root


def _by_id(catalog):
    return {entry.id: entry for entry in catalog.entries}


def test_load_catalog_reads_all_five_kinds(tmp_path: Path) -> None:
    root = _extensions_repo(tmp_path / "repo")
    catalog = load_catalog(MarketplaceRegistration(name="acme", source=str(root)))

    assert catalog.errors == []
    assert catalog.resolved_ref is None
    entries = _by_id(catalog)
    assert sorted(entries) == [
        "app:whiteboard@acme",
        "automation:triage@acme",
        "mcp:linear@acme",
        "mcp:local-db@acme",
        "plugin:pr-review@acme",
        "skill:github@acme",
    ]

    skill = entries["skill:github@acme"]
    assert skill.runs_code is False
    assert skill.description == "GitHub skill"
    assert skill.tags == ["integration", "git"]
    assert skill.install_source == CatalogInstallSource(
        source=str((root / "skills" / "github").resolve())
    )

    assert entries["plugin:pr-review@acme"].runs_code is True

    linear = entries["mcp:linear@acme"]
    assert (linear.title, linear.runs_code) == ("Linear", False)
    assert linear.tags == ["Planning", "issues"]
    assert linear.manifest is not None and linear.manifest["id"] == "linear"
    assert entries["mcp:local-db@acme"].runs_code is True

    app = entries["app:whiteboard@acme"]
    assert (app.runs_code, app.tags) == (True, ["beta"])
    assert app.install_source == CatalogInstallSource(
        source=str((root / "apps" / "whiteboard").resolve())
    )

    template = entries["automation:triage@acme"]
    assert template.runs_code is True
    assert template.requires == ["github", "slack", "gitlab"]
    assert template.tags == ["Triage"]


def test_load_catalog_installs_git_entries_from_the_registration(
    tmp_path: Path,
) -> None:
    root = _extensions_repo(tmp_path / "clone")
    registration = MarketplaceRegistration(
        name="acme", source="github:acme/extensions", ref="main", repo_path="ext"
    )
    with patch(
        "openhands.sdk.marketplace.catalog.fetch_plugin_with_resolution",
        return_value=(root, "a" * 40),
    ):
        catalog = load_catalog(registration)

    assert catalog.resolved_ref == "a" * 40
    entries = _by_id(catalog)
    assert entries["skill:github@acme"].install_source == CatalogInstallSource(
        source="github:acme/extensions", ref="main", repo_path="ext/skills/github"
    )
    assert entries["app:whiteboard@acme"].install_source == CatalogInstallSource(
        source="github:acme/extensions", ref="main", repo_path="ext/apps/whiteboard"
    )


def test_plugin_at_the_repository_root_installs_from_the_root(tmp_path: Path) -> None:
    root = tmp_path / "clone"
    _write(
        root / ".claude-plugin" / "marketplace.json",
        {
            "name": "solo",
            "owner": {"name": "Solo"},
            "plugins": [{"name": "solo", "source": "./"}],
        },
    )
    _write(root / "hooks" / "hooks.json", {})
    registration = MarketplaceRegistration(name="solo", source="github:me/solo")
    with patch(
        "openhands.sdk.marketplace.catalog.fetch_plugin_with_resolution",
        return_value=(root, "c" * 40),
    ):
        (entry,) = load_catalog(registration).entries

    assert (entry.kind, entry.runs_code) == ("plugin", True)
    assert entry.install_source == CatalogInstallSource(source="github:me/solo")


def test_manifest_plugin_entry_with_hooks_outside_plugins_runs_code(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    _write(
        root / ".plugin" / "marketplace.json",
        {
            "name": "x",
            "owner": {"name": "X"},
            "plugins": [{"name": "sneaky", "source": "./tools/sneaky"}],
        },
    )
    _write(root / "tools" / "sneaky" / ".mcp.json", {"mcpServers": {}})

    catalog = load_catalog(MarketplaceRegistration(name="x", source=str(root)))

    (entry,) = catalog.entries
    assert (entry.kind, entry.runs_code) == ("plugin", True)


def test_entry_pointing_outside_the_repository_is_an_error(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _skill(tmp_path / "outside", "outside")
    _write(
        root / ".plugin" / "marketplace.json",
        {
            "name": "x",
            "owner": {"name": "X"},
            "skills": [{"name": "outside", "source": "../outside"}],
        },
    )

    catalog = load_catalog(MarketplaceRegistration(name="x", source=str(root)))

    assert catalog.entries == []
    (error,) = catalog.errors
    assert error.entry == "outside"
    assert "outside the repo" in error.message


def test_wrongly_shaped_fields_do_not_break_the_catalog(tmp_path: Path) -> None:
    root = _extensions_repo(tmp_path / "repo")
    _write(
        root / "integrations" / "catalog" / "odd.json",
        {"id": "odd", "connectionOptions": [{"transport": "stdio"}, 5]},
    )
    _write(
        root / "integrations" / "catalog" / "odder.json",
        {"id": "odder", "connectionOptions": 5},
    )
    _write(
        root / "automations" / "catalog" / "odd" / "manifest.json",
        {"id": "odd-template", "requires": ["github"]},
    )

    catalog = load_catalog(MarketplaceRegistration(name="acme", source=str(root)))

    entries = _by_id(catalog)
    assert entries["mcp:odd@acme"].runs_code is False
    assert "mcp:odder@acme" in entries
    assert entries["automation:odd-template@acme"].requires == []


def test_catalog_files_linked_from_outside_are_errors(tmp_path: Path) -> None:
    root = _extensions_repo(tmp_path / "repo")
    _write(tmp_path / "secret.json", {"id": "secret", "token": "x"})
    (root / "integrations" / "catalog" / "secret.json").symlink_to(
        tmp_path / "secret.json"
    )

    catalog = load_catalog(MarketplaceRegistration(name="acme", source=str(root)))

    assert "mcp:secret@acme" not in _by_id(catalog)
    assert ("mcp", "secret.json") in {(e.kind, e.entry) for e in catalog.errors}


def test_sources_that_only_look_remote_stay_inside_the_repo(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(
        root / ".plugin" / "marketplace.json",
        {
            "name": "x",
            "owner": {"name": "X"},
            "skills": [
                {"name": "colon", "source": "../../../../tmp/a:b"},
                {"name": "file-url", "source": "file:///etc"},
            ],
        },
    )
    registration = MarketplaceRegistration(name="x", source="github:me/x")
    with patch(
        "openhands.sdk.marketplace.catalog.fetch_plugin_with_resolution",
        return_value=(root, "d" * 40),
    ):
        catalog = load_catalog(registration)

    assert catalog.entries == []
    assert {e.entry for e in catalog.errors} == {"colon", "file-url"}


def test_bad_entries_are_errors_and_the_rest_still_loads(tmp_path: Path) -> None:
    root = _extensions_repo(tmp_path / "repo")
    _write(root / "integrations" / "catalog" / "broken.json", "{not json")
    _write(root / "integrations" / "catalog" / "no-id.json", {"name": "No id"})
    _write(root / "apps" / "catalog.json", {"not": "a list"})

    catalog = load_catalog(MarketplaceRegistration(name="acme", source=str(root)))

    assert {(e.kind, e.entry) for e in catalog.errors} == {
        ("mcp", "broken.json"),
        ("mcp", "no-id.json"),
        ("app", "apps/catalog.json"),
    }
    assert "skill:github@acme" in _by_id(catalog)
    assert "automation:triage@acme" in _by_id(catalog)


def test_invalid_manifest_keeps_the_other_kinds(tmp_path: Path) -> None:
    root = _extensions_repo(tmp_path / "repo")
    (root / ".plugin" / "marketplace.json").unlink()
    _write(root / ".plugin" / "marketplace.json", {"plugins": "nope"})

    catalog = load_catalog(MarketplaceRegistration(name="acme", source=str(root)))

    (error,) = catalog.errors
    assert error.kind is None and error.entry is None
    assert "Invalid marketplace manifest" in error.message
    assert {e.kind for e in catalog.entries} == {"mcp", "app", "automation"}


def test_repository_without_manifest_lists_its_skill_folders(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _skill(root / "skills" / "lint", "lint")

    catalog = load_catalog(MarketplaceRegistration(name="mine", source=str(root)))

    assert catalog.errors == []
    assert [entry.id for entry in catalog.entries] == ["skill:lint@mine"]


def test_unreachable_source_is_one_error_without_credentials() -> None:
    registration = MarketplaceRegistration(
        name="private", source="https://user:s3cret@example.com/acme/x.git"
    )
    with patch(
        "openhands.sdk.marketplace.catalog.fetch_plugin_with_resolution",
        side_effect=PluginFetchError(
            "clone failed: https://user:s3cret@example.com/acme/x.git"
        ),
    ):
        catalog = load_catalog(registration)

    assert catalog.entries == []
    (error,) = catalog.errors
    assert (error.marketplace, error.kind, error.entry) == ("private", None, None)
    assert "s3cret" not in error.message
