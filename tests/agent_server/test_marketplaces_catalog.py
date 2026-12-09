"""Tests for the OpenHands kinds read from a marketplace repository."""

import json
from pathlib import Path
from typing import Any

import pytest

from openhands.agent_server.marketplaces_catalog import CATALOG_READERS
from openhands.sdk.marketplace import MarketplaceRegistration
from openhands.sdk.marketplace.catalog import (
    CatalogInstallSource,
    MarketplaceCatalog,
    read_catalog,
)


def _write(path: Path, content: str | dict | list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else json.dumps(content))


# Where OpenHands/extensions keeps the OpenHands kinds.
EXTENSIONS_CATALOGS = {
    "mcp": "integrations/catalog/*.json",
    "app": "apps/catalog.json",
    "automation": "automations/catalog/*/manifest.json",
}


def _declare(root: Path) -> None:
    _write(
        root / ".plugin" / "marketplace.json",
        {"name": "m", "owner": {"name": "M"}, "catalogs": EXTENSIONS_CATALOGS},
    )


def _read(root: Path) -> MarketplaceCatalog:
    registration = MarketplaceRegistration(name="m", source=str(root))
    return read_catalog(registration, root, readers=CATALOG_READERS)


def _by_id(catalog: MarketplaceCatalog) -> dict[str, Any]:
    return {entry.id: entry for entry in catalog.entries}


def test_reads_all_five_kinds_of_an_extensions_layout(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    # The manifest is a symlink, as in OpenHands/extensions.
    _write(
        root / "marketplaces" / "m.json",
        {
            "name": "m",
            "owner": {"name": "M"},
            "plugins": [
                {"name": "github", "source": "./skills/github", "category": "git"},
                {"name": "pr-review", "source": "./plugins/pr-review"},
            ],
            "catalogs": EXTENSIONS_CATALOGS,
        },
    )
    (root / ".plugin").mkdir()
    (root / ".plugin" / "marketplace.json").symlink_to("../marketplaces/m.json")
    _write(root / "skills" / "github" / "SKILL.md", "---\nname: github\n---\n")
    _write(root / "plugins" / "pr-review" / "hooks" / "hooks.json", {})
    _write(root / "integrations" / "catalog" / "linear.json", {"id": "linear"})
    _write(root / "integrations" / "catalog" / "README.md", "not an entry")
    _write(
        root / "apps" / "catalog.json",
        [{"id": "whiteboard", "source": "./apps/whiteboard", "beta": True}],
    )
    _write(
        root / "automations" / "catalog" / "triage" / "manifest.json",
        {"id": "triage", "requires": {"integrations": {"github": {}}}},
    )

    catalog = _read(root)

    assert catalog.errors == []
    entries = _by_id(catalog)
    assert sorted(entries) == [
        "app:whiteboard@m",
        "automation:triage@m",
        "mcp:linear@m",
        "plugin:pr-review@m",
        "skill:github@m",
    ]
    assert entries["app:whiteboard@m"].install_source == CatalogInstallSource(
        source=str((root / "apps" / "whiteboard").resolve())
    )
    assert entries["app:whiteboard@m"].tags == ["beta"]
    assert entries["automation:triage@m"].requires == ["github"]


@pytest.mark.parametrize(
    "path",
    [
        "integrations/catalog/x.json",
        "apps/catalog.json",
        "automations/catalog/x/manifest.json",
    ],
)
def test_catalog_files_linked_from_outside_are_errors(tmp_path: Path, path) -> None:
    root = tmp_path / "repo"
    _declare(root)
    outside = tmp_path / "secret.json"
    _write(outside, {"id": "secret", "token": "s3cret"})
    (root / path).parent.mkdir(parents=True)
    (root / path).symlink_to(outside)

    catalog = _read(root)

    assert catalog.entries == []
    (error,) = catalog.errors
    assert (error.entry, "outside the repo" in error.message) == (path, True)
    assert "s3cret" not in catalog.model_dump_json()


# -- MCP servers --------------------------------------------------------------


@pytest.mark.parametrize(
    ("options", "runs_code"),
    [
        ([], False),
        ([{"transport": {"kind": "shttp", "url": "https://x"}}], False),
        ([{"transport": {"kind": "stdio", "command": "uvx"}}], True),
        ([{"transport": {"kind": "shttp"}}, {"transport": {"kind": "stdio"}}], True),
        # Wrongly shaped options are ignored, never raised.
        (5, False),
        ("stdio", False),
        ([5, None], False),
        ([{"transport": "stdio"}], False),
        ([{"transport": None}], False),
    ],
)
def test_mcp_runs_code_only_with_a_stdio_option(
    tmp_path: Path, options, runs_code
) -> None:
    root = tmp_path / "repo"
    _declare(root)
    _write(
        root / "integrations" / "catalog" / "x.json",
        {"id": "x", "connectionOptions": options},
    )

    catalog = _read(root)

    assert catalog.errors == []
    assert _by_id(catalog)["mcp:x@m"].runs_code is runs_code


def test_mcp_text_fields(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _declare(root)
    _write(
        root / "integrations" / "catalog" / "x.json",
        {
            "id": "x",
            "name": "X Server",
            "description": "Does X",
            "categories": ["dev", 5, ""],
            "keywords": ["dev", "x"],
        },
    )

    entry = _by_id(_read(root))["mcp:x@m"]

    assert (entry.title, entry.description, entry.tags) == (
        "X Server",
        "Does X",
        ["dev", "x"],
    )
    assert entry.manifest is not None and entry.manifest["name"] == "X Server"


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{not json", "Cannot read JSON"),
        ('"text"', "Expected a JSON object"),
        ({"name": "No id"}, "Missing 'id'"),
        ({"id": ""}, "Missing 'id'"),
        ({"id": 5}, "Missing 'id'"),
    ],
)
def test_bad_integration_files_are_errors_and_others_still_load(
    tmp_path: Path, content, message
) -> None:
    root = tmp_path / "repo"
    _declare(root)
    _write(root / "integrations" / "catalog" / "bad.json", content)
    _write(root / "integrations" / "catalog" / "good.json", {"id": "good"})

    catalog = _read(root)

    assert [e.id for e in catalog.entries] == ["mcp:good@m"]
    (error,) = catalog.errors
    assert (error.kind, error.entry) == ("mcp", "integrations/catalog/bad.json")
    assert message in error.message


# -- Apps ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "entry", "message"),
    [
        ("{not json", "apps/catalog.json", "Cannot read JSON"),
        ([5], "apps/catalog.json[0]", "Expected a JSON object"),
        ([{"id": "x"}], "apps/catalog.json[0]", "Missing 'source'"),
        ([{"id": "x", "source": ""}], "apps/catalog.json[0]", "Missing 'source'"),
        ([{"source": "./apps/x"}], "apps/catalog.json[0]", "Missing 'id'"),
        (
            [{"id": "x", "source": "../outside"}],
            "apps/catalog.json[0]",
            "outside the repo",
        ),
    ],
)
def test_bad_app_catalogs_are_errors(tmp_path: Path, content, entry, message) -> None:
    root = tmp_path / "repo"
    _declare(root)
    _write(root / "apps" / "catalog.json", content)

    catalog = _read(root)

    assert catalog.entries == []
    (error,) = catalog.errors
    assert (error.kind, error.entry) == ("app", entry)
    assert message in error.message


def test_apps_run_code_and_only_true_beta_is_a_tag(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _declare(root)
    _write(
        root / "apps" / "catalog.json",
        [
            {"id": "a", "source": "./apps/a", "beta": True},
            {"id": "b", "source": "./apps/b", "beta": "yes"},
            {"id": "c", "source": "./apps/c"},
        ],
    )

    entries = _by_id(_read(root))

    assert [(e.tags, e.runs_code) for e in entries.values()] == [
        (["beta"], True),
        ([], True),
        ([], True),
    ]


# -- automation templates -----------------------------------------------------


@pytest.mark.parametrize(
    ("requires", "expected"),
    [
        ({"integrations": {"github": {}, "slack": {}}}, ["github", "slack"]),
        (
            {
                "integrations": {"github": {}},
                "builtInIntegrations": ["gitlab", "github"],
            },
            ["github", "gitlab"],
        ),
        # Wrongly shaped requirements are ignored, never raised.
        (["github"], []),
        ("github", []),
        ({"integrations": ["github"]}, []),
        ({"builtInIntegrations": "gitlab"}, []),
    ],
)
def test_template_requirements(tmp_path: Path, requires, expected) -> None:
    root = tmp_path / "repo"
    _declare(root)
    _write(
        root / "automations" / "catalog" / "t" / "manifest.json",
        {"id": "t", "requires": requires, "category": "ops"},
    )

    catalog = _read(root)

    assert catalog.errors == []
    entry = _by_id(catalog)["automation:t@m"]
    assert (entry.requires, entry.runs_code, entry.tags) == (expected, True, ["ops"])


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{not json", "Cannot read JSON"),
        ('"text"', "Expected a JSON object"),
        ({}, "Missing 'id'"),
    ],
)
def test_bad_template_manifests_are_errors(tmp_path: Path, content, message) -> None:
    root = tmp_path / "repo"
    _declare(root)
    _write(root / "automations" / "catalog" / "bad" / "manifest.json", content)
    (root / "automations" / "catalog" / "no-manifest").mkdir(parents=True)

    catalog = _read(root)

    assert catalog.entries == []
    (error,) = catalog.errors
    assert (error.kind, error.entry) == (
        "automation",
        "automations/catalog/bad/manifest.json",
    )
    assert message in error.message
