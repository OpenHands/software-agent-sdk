"""Tests for reading every kind a marketplace repository ships."""

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from openhands.sdk.marketplace import MarketplaceRegistration
from openhands.sdk.marketplace.catalog import (
    CatalogInstallSource,
    MarketplaceCatalog,
    load_catalog,
    read_catalog,
)
from openhands.sdk.plugin import PluginFetchError


FETCH = "openhands.sdk.marketplace.catalog.fetch_plugin_with_resolution"
SHA = "a" * 40


def _write(path: Path, content: str | dict | list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content if isinstance(content, str) else json.dumps(content))


def _skill(folder: Path, name: str) -> None:
    _write(
        folder / "SKILL.md",
        f"---\nname: {name}\ndescription: The {name} skill.\n---\n\nUse it.\n",
    )


def _manifest(root: Path, plugins: list | None = None, skills: list | None = None):
    _write(
        root / ".plugin" / "marketplace.json",
        {
            "name": "m",
            "owner": {"name": "M"},
            "plugins": plugins or [],
            "skills": skills or [],
        },
    )


def _local(root: Path) -> MarketplaceCatalog:
    return load_catalog(MarketplaceRegistration(name="m", source=str(root)))


def _git(root: Path, repo_path: str | None = None) -> MarketplaceCatalog:
    registration = MarketplaceRegistration(
        name="m", source="github:acme/m", ref="main", repo_path=repo_path
    )
    with patch(FETCH, return_value=(root, SHA)):
        return load_catalog(registration)


def _by_id(catalog: MarketplaceCatalog) -> dict[str, Any]:
    return {entry.id: entry for entry in catalog.entries}


def _errors(catalog: MarketplaceCatalog) -> set[tuple[str | None, str | None]]:
    return {(error.kind, error.entry) for error in catalog.errors}


# -- the whole layout --------------------------------------------------------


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
        },
    )
    (root / ".plugin").mkdir()
    (root / ".plugin" / "marketplace.json").symlink_to("../marketplaces/m.json")
    _skill(root / "skills" / "github", "github")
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

    catalog = _local(root)

    assert catalog.errors == []
    assert catalog.resolved_ref is None
    assert sorted(_by_id(catalog)) == [
        "app:whiteboard@m",
        "automation:triage@m",
        "mcp:linear@m",
        "plugin:pr-review@m",
        "skill:github@m",
    ]
    entries = _by_id(catalog)
    assert entries["skill:github@m"].install_source == CatalogInstallSource(
        source=str((root / "skills" / "github").resolve())
    )
    assert entries["app:whiteboard@m"].tags == ["beta"]
    assert entries["automation:triage@m"].requires == ["github"]


# -- what counts as a plugin, and what runs code ------------------------------


@pytest.mark.parametrize(
    ("listed_as", "source", "files", "kind", "runs_code"),
    [
        ("plugins", "./plugins/p", ["README.md"], "plugin", True),
        ("plugins", "./tools/p", ["hooks/hooks.json"], "plugin", True),
        ("plugins", "./tools/p", ["hooks.json"], "plugin", True),
        ("plugins", "./tools/p", [".mcp.json"], "plugin", True),
        # OpenHands/extensions skills carry a plugin manifest; it runs nothing.
        ("plugins", "./skills/p", ["SKILL.md", ".plugin/plugin.json"], "skill", False),
        # The skills list only ever loads skills, so hooks there never run.
        ("skills", "./skills/p", ["SKILL.md", "hooks/hooks.json"], "skill", False),
    ],
)
def test_entries_that_run_code_are_plugins(
    tmp_path: Path, listed_as, source, files, kind, runs_code
) -> None:
    root = tmp_path / "repo"
    _manifest(root, **{listed_as: [{"name": "p", "source": source}]})
    for name in files:
        _write(root / source / name, "{}")

    (entry,) = _local(root).entries

    assert (entry.kind, entry.runs_code) == (kind, runs_code)


@pytest.mark.parametrize(
    ("source", "kind", "install_source"),
    [
        (
            {"source": "github", "repo": "o/other"},
            "plugin",
            CatalogInstallSource(source="github:o/other"),
        ),
        (
            {"source": "github", "repo": "o/other", "path": "skills/x", "ref": "v1"},
            "skill",
            CatalogInstallSource(
                source="github:o/other", ref="v1", repo_path="skills/x"
            ),
        ),
        (
            {"source": "url", "url": "https://git.example/r.git"},
            "plugin",
            CatalogInstallSource(source="https://git.example/r.git"),
        ),
    ],
)
def test_entries_in_another_repository_keep_their_coordinates(
    tmp_path: Path, source, kind, install_source
) -> None:
    root = tmp_path / "repo"
    _manifest(root, plugins=[{"name": "x", "source": source}])

    (entry,) = _git(root).entries

    assert entry.kind == kind
    assert entry.runs_code is (kind == "plugin")
    assert entry.install_source == install_source


def test_structured_source_of_unknown_type_is_an_error(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _manifest(
        root,
        plugins=[
            {"name": "broken", "source": {"source": "svn", "repo": "x"}},
            {"name": "ok", "source": "./plugins/ok"},
        ],
    )

    catalog = _local(root)

    assert [e.id for e in catalog.entries] == ["plugin:ok@m"]
    assert _errors(catalog) == {(None, "broken")}


# -- containment --------------------------------------------------------------


@pytest.mark.parametrize(
    "source",
    [
        "../outside",
        "./a/../../outside",
        "/etc",
        "../../../../tmp/a:b",
        "file:///etc",
        "ftp://example.com/x",
    ],
)
def test_sources_outside_the_repository_are_errors(tmp_path: Path, source) -> None:
    root = tmp_path / "repo"
    _skill(tmp_path / "outside", "outside")
    _manifest(root, skills=[{"name": "x", "source": source}])

    for catalog in (_local(root), _git(root)):
        assert catalog.entries == []
        assert _errors(catalog) == {(None, "x")}


def test_symlinked_folder_out_of_the_repository_is_an_error(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _skill(tmp_path / "outside", "x")
    _manifest(root, skills=[{"name": "x", "source": "./skills/x"}])
    (root / "skills").mkdir()
    (root / "skills" / "x").symlink_to(tmp_path / "outside")

    catalog = _git(root)

    assert catalog.entries == []
    assert _errors(catalog) == {(None, "x")}


@pytest.mark.parametrize(
    ("repo_path", "source", "expected"),
    [
        (None, "./skills/x", "skills/x"),
        (None, "./a/../skills/x", "skills/x"),
        ("ext", "./skills/x", "ext/skills/x"),
        # The repository root itself installs without a repo_path.
        (None, "./", None),
        ("ext", "./", "ext"),
    ],
)
def test_git_entries_install_from_the_registration(
    tmp_path: Path, repo_path, source, expected
) -> None:
    root = tmp_path / "repo"
    _manifest(root, skills=[{"name": "x", "source": source}])

    (entry,) = _git(root, repo_path).entries

    assert entry.install_source == CatalogInstallSource(
        source="github:acme/m", ref="main", repo_path=expected
    )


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
    outside = tmp_path / "secret.json"
    _write(outside, {"id": "secret", "token": "s3cret"})
    (root / path).parent.mkdir(parents=True)
    (root / path).symlink_to(outside)

    catalog = _local(root)

    assert catalog.entries == []
    assert len(catalog.errors) == 1
    assert "outside the repo" in catalog.errors[0].message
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
    _write(
        root / "integrations" / "catalog" / "x.json",
        {"id": "x", "connectionOptions": options},
    )

    catalog = _local(root)

    assert catalog.errors == []
    assert _by_id(catalog)["mcp:x@m"].runs_code is runs_code


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{not json", "Cannot read JSON"),
        ("[]", "Expected a JSON object"),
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
    _write(root / "integrations" / "catalog" / "bad.json", content)
    _write(root / "integrations" / "catalog" / "good.json", {"id": "good"})

    catalog = _local(root)

    assert [e.id for e in catalog.entries] == ["mcp:good@m"]
    (error,) = catalog.errors
    assert (error.kind, error.entry) == ("mcp", "bad.json")
    assert message in error.message


# -- Apps ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "entry", "message"),
    [
        ("{not json", "catalog.json", "Cannot read JSON"),
        ({"id": "x"}, "apps/catalog.json", "Expected a list"),
        ([5], "apps/catalog.json", "Expected an object"),
        ([{"id": "x"}], "x", "Missing 'id' or 'source'"),
        ([{"source": "./apps/x"}], "?", "Missing 'id' or 'source'"),
        ([{"id": "x", "source": "../outside"}], "x", "outside the repo"),
    ],
)
def test_bad_app_catalogs_are_errors(tmp_path: Path, content, entry, message) -> None:
    root = tmp_path / "repo"
    _write(root / "apps" / "catalog.json", content)

    catalog = _local(root)

    assert catalog.entries == []
    (error,) = catalog.errors
    assert (error.kind, error.entry) == ("app", entry)
    assert message in error.message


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
    _write(
        root / "automations" / "catalog" / "t" / "manifest.json",
        {"id": "t", "requires": requires},
    )

    catalog = _local(root)

    assert catalog.errors == []
    entry = _by_id(catalog)["automation:t@m"]
    assert (entry.requires, entry.runs_code) == (expected, True)


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ("{not json", "Cannot read JSON"),
        ([], "Expected a JSON object"),
        ({}, "Missing 'id'"),
    ],
)
def test_bad_template_manifests_are_errors(tmp_path: Path, content, message) -> None:
    root = tmp_path / "repo"
    _write(root / "automations" / "catalog" / "bad" / "manifest.json", content)
    (root / "automations" / "catalog" / "no-manifest").mkdir(parents=True)

    catalog = _local(root)

    assert catalog.entries == []
    (error,) = catalog.errors
    assert error.kind == "automation"
    assert message in error.message


# -- the manifest and the source as a whole -----------------------------------


@pytest.mark.parametrize(
    "manifest",
    [
        '{"plugins": "nope"}',
        "{not json",
        '{"name": "m"}',
        # A structured source without its repository fails the whole manifest.
        '{"name": "m", "owner": {"name": "M"},'
        ' "plugins": [{"name": "b", "source": {"source": "github"}}]}',
    ],
)
def test_invalid_manifest_is_one_error_and_other_kinds_load(
    tmp_path: Path, manifest
) -> None:
    root = tmp_path / "repo"
    _write(root / ".plugin" / "marketplace.json", manifest)
    _write(root / "integrations" / "catalog" / "x.json", {"id": "x"})

    catalog = _local(root)

    assert [e.id for e in catalog.entries] == ["mcp:x@m"]
    (error,) = catalog.errors
    assert (error.kind, error.entry) == (None, None)
    assert "Invalid marketplace manifest" in error.message


def test_a_name_listed_as_plugin_and_skill_appears_once(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _manifest(
        root,
        plugins=[{"name": "dup", "source": "./plugins/dup"}],
        skills=[{"name": "dup", "source": "./skills/dup"}],
    )

    assert [e.id for e in _local(root).entries] == ["plugin:dup@m"]


@pytest.mark.parametrize(
    ("layout", "expected"),
    [
        ({"skills/lint/SKILL.md": "lint"}, ["skill:lint@m"]),
        ({"lint/SKILL.md": "lint"}, ["skill:lint@m"]),
        ({"README.md": None}, []),
        ({}, []),
    ],
)
def test_repository_without_manifest(tmp_path: Path, layout, expected) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    for path, name in layout.items():
        if name is None:
            _write(root / path, "# docs")
        else:
            _skill((root / path).parent, name)

    catalog = _local(root)

    assert catalog.errors == []
    assert [e.id for e in catalog.entries] == expected


@pytest.mark.parametrize(
    "error",
    [
        PluginFetchError("clone failed: https://user:s3cret@example.com/x.git"),
        RuntimeError("git crashed for https://oauth2:s3cret@example.com/x.git"),
        OSError("disk full"),
    ],
)
def test_unreachable_source_is_one_error_without_credentials(error) -> None:
    registration = MarketplaceRegistration(
        name="private", source="https://user:s3cret@example.com/x.git"
    )
    with patch(FETCH, side_effect=error):
        catalog = load_catalog(registration)

    assert catalog.entries == []
    (only,) = catalog.errors
    assert (only.marketplace, only.kind, only.entry) == ("private", None, None)
    assert "s3cret" not in only.message


def test_a_folder_on_disk_is_read_without_fetching(tmp_path: Path) -> None:
    root = tmp_path / "generated"
    _manifest(root, skills=[{"name": "x", "source": "./skills/x"}])
    _skill(root / "skills" / "x", "x")
    _write(root / "integrations" / "catalog" / "y.json", {"id": "y"})
    registration = MarketplaceRegistration(name="m", source="internal-api:acme")

    with patch(FETCH, side_effect=AssertionError("must not fetch")):
        catalog = read_catalog(registration, root)

    assert catalog.errors == []
    assert catalog.resolved_ref is None
    assert sorted(_by_id(catalog)) == ["mcp:y@m", "skill:x@m"]
    assert _by_id(catalog)["skill:x@m"].install_source == CatalogInstallSource(
        source=str((root / "skills" / "x").resolve())
    )
