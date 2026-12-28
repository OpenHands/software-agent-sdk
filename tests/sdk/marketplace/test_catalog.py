"""Tests for reading every kind a marketplace repository ships."""

import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from openhands.sdk.marketplace import Marketplace, MarketplaceRegistration
from openhands.sdk.marketplace.catalog import (
    CatalogContext,
    CatalogEntry,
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


def _manifest(
    root: Path,
    plugins: list | None = None,
    skills: list | None = None,
    catalogs: object = None,
) -> None:
    """Write a manifest; it declares ``notes/*.json`` unless told otherwise."""
    _write(
        root / ".plugin" / "marketplace.json",
        {
            "name": "m",
            "owner": {"name": "M"},
            "plugins": plugins or [],
            "skills": skills or [],
            "catalogs": {"note": "notes/*.json"} if catalogs is None else catalogs,
        },
    )


def _note(item: dict[str, Any], context: CatalogContext) -> CatalogEntry:
    """A made-up kind: ``{"id", "version"?, "source"?}``."""
    if not isinstance(item.get("id"), str):
        raise ValueError("Missing 'id'")
    source = item.get("source")
    return CatalogEntry(
        kind=context.kind,
        name=item["id"],
        marketplace=context.marketplace,
        title=item["id"],
        version=item.get("version"),
        runs_code=False,
        install_source=context.install_source(source) if source else None,
    )


READERS = {"note": _note}


def _local(root: Path, readers=READERS) -> MarketplaceCatalog:
    registration = MarketplaceRegistration(name="m", source=str(root))
    return load_catalog(registration, readers=readers)


def _git(root: Path, repo_path: str | None = None) -> MarketplaceCatalog:
    registration = MarketplaceRegistration(
        name="m", source="github:acme/m", ref="main", repo_path=repo_path
    )
    with patch(FETCH, return_value=(root, SHA)):
        return load_catalog(registration, readers=READERS)


def _by_id(catalog: MarketplaceCatalog) -> dict[str, Any]:
    return {entry.id: entry for entry in catalog.entries}


def _errors(catalog: MarketplaceCatalog) -> set[tuple[str | None, str | None]]:
    return {(error.kind, error.entry) for error in catalog.errors}


# -- what counts as a plugin, and what runs code ------------------------------


@pytest.mark.parametrize(
    ("listed_as", "source", "files", "kind", "runs_code"),
    [
        ("plugins", "./plugins/p", ["README.md"], "plugin", True),
        ("plugins", "./tools/p", ["hooks/hooks.json"], "plugin", True),
        ("plugins", "./tools/p", ["hooks.json"], "plugin", True),
        ("plugins", "./tools/p", [".mcp.json"], "plugin", True),
        ("plugins", "./tools/p", ["mcp.json"], "plugin", True),
        (
            "plugins",
            "./tools/p",
            ["dev.openhands/hooks/hooks.json"],
            "plugin",
            True,
        ),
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
    listed = [{"name": "p", "source": source}]
    _manifest(
        root,
        plugins=listed if listed_as == "plugins" else None,
        skills=listed if listed_as == "skills" else None,
    )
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


def test_load_catalog_fetches_the_registration(tmp_path: Path) -> None:
    registration = MarketplaceRegistration(
        name="m", source="github:acme/m", ref="v1", repo_path="ext"
    )
    with patch(FETCH, return_value=(tmp_path, SHA)) as fetch:
        catalog = load_catalog(registration)

    fetch.assert_called_once_with(source="github:acme/m", ref="v1", repo_path="ext")
    assert catalog.resolved_ref == SHA


def test_manifest_metadata_reaches_the_entry(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _manifest(
        root,
        plugins=[
            {
                "name": "p",
                "source": "./plugins/p",
                "description": "Does p",
                "version": "1.2.0",
                "category": "dev",
                "keywords": ["git", "dev"],
                "tags": ["git", "review"],
            }
        ],
    )

    (entry,) = _local(root).entries

    assert (entry.title, entry.description, entry.version, entry.tags) == (
        "p",
        "Does p",
        "1.2.0",
        ["dev", "git", "review"],
    )


# -- kinds the manifest declares ----------------------------------------------


def test_a_kind_file_holds_one_entry_or_a_list(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _manifest(root)
    _write(root / "notes" / "a.json", {"id": "a"})
    _write(root / "notes" / "b.json", [{"id": "b"}, {"id": "c"}])
    _write(root / "notes" / "README.md", "not an entry")
    (root / "notes" / "folder.json").mkdir()

    catalog = _local(root)

    assert catalog.errors == []
    assert [e.id for e in catalog.entries] == ["note:a@m", "note:b@m", "note:c@m"]


def test_a_declared_kind_without_a_reader_is_skipped(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _manifest(root, catalogs={"note": "notes/*.json", "newer": "/not a glob"})
    _write(root / "notes" / "a.json", {"id": "a"})

    catalog = _local(root, readers={})

    assert (catalog.entries, catalog.errors) == ([], [])


@pytest.mark.parametrize(
    ("catalogs", "error"),
    [
        (["note"], (None, None)),
        ("notes/*.json", (None, None)),
        ({"note": 5}, ("note", None)),
        ({"note": ["notes/*.json"]}, ("note", None)),
    ],
)
def test_a_badly_shaped_declaration_is_an_error_and_the_manifest_still_loads(
    tmp_path: Path, catalogs, error
) -> None:
    root = tmp_path / "repo"
    _manifest(root, skills=[{"name": "s", "source": "./skills/s"}], catalogs=catalogs)
    _skill(root / "skills" / "s", "s")
    _write(root / "notes" / "a.json", {"id": "a"})

    catalog = _local(root)

    assert [e.id for e in catalog.entries] == ["skill:s@m"]
    assert _errors(catalog) == {error}
    # Plugin and skill installs read the same manifest.
    assert [s.name for s in Marketplace.load(root).skills] == ["s"]


@pytest.mark.parametrize("directory", [".plugin", ".claude-plugin"])
def test_kinds_are_declared_in_either_manifest_folder(
    tmp_path: Path, directory
) -> None:
    root = tmp_path / "repo"
    _write(
        root / directory / "marketplace.json",
        {"name": "m", "owner": {"name": "M"}, "catalogs": {"note": "notes/*.json"}},
    )
    _write(root / "notes" / "a.json", {"id": "a"})

    assert [e.id for e in _local(root).entries] == ["note:a@m"]


def test_globs_are_relative_to_the_registration_repo_path(tmp_path: Path) -> None:
    root = tmp_path / "ext"  # what fetching repo_path="ext" gives
    _manifest(root)
    _write(root / "notes" / "x.json", {"id": "x", "source": "./notes/x"})
    (root / "notes" / "x").mkdir()

    (entry,) = _git(root, "ext").entries

    assert entry.install_source == CatalogInstallSource(
        source="github:acme/m", ref="main", repo_path="ext/notes/x"
    )


@pytest.mark.parametrize("catalogs", [{}, {"note": "docs/*.json"}])
def test_only_what_the_manifest_declares_is_read(tmp_path: Path, catalogs) -> None:
    root = tmp_path / "repo"
    _manifest(root, catalogs=catalogs)
    _write(root / "notes" / "a.json", {"id": "a"})

    catalog = _local(root)

    assert (catalog.entries, catalog.errors) == ([], [])


def test_without_a_manifest_no_kind_is_read(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(root / "notes" / "a.json", {"id": "a"})

    catalog = _local(root)

    assert (catalog.entries, catalog.errors) == ([], [])


@pytest.mark.parametrize(
    ("content", "entry", "message"),
    [
        ("{not json", "notes/bad.json", "Cannot read JSON"),
        ('"text"', "notes/bad.json", "Expected a JSON object"),
        ([5], "notes/bad.json[0]", "Expected a JSON object"),
        ({"name": "no id"}, "notes/bad.json", "Missing 'id'"),
        ([{"id": "ok"}, {"id": 5}], "notes/bad.json[1]", "Missing 'id'"),
        # The entry model rejects what the reader passes on: still one error.
        ({"id": "x", "version": 5}, "notes/bad.json", "version"),
        # JSON Python itself refuses to load.
        ("[" * 100_000, "notes/bad.json", "Cannot read JSON"),
        ("1" * 5000, "notes/bad.json", "Cannot read JSON"),
    ],
)
def test_bad_kind_files_are_errors_and_others_still_load(
    tmp_path: Path, content, entry, message
) -> None:
    root = tmp_path / "repo"
    _manifest(root)
    _write(root / "notes" / "bad.json", content)
    _write(root / "notes" / "good.json", {"id": "good"})

    catalog = _local(root)

    assert "note:good@m" in _by_id(catalog)
    (error,) = catalog.errors
    assert (error.kind, error.entry) == ("note", entry)
    assert message in error.message


def test_a_kind_file_linked_from_outside_is_an_error(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _manifest(root)
    _write(tmp_path / "outside.json", {"id": "secret", "token": "s3cret"})
    (root / "notes").mkdir(parents=True)
    (root / "notes" / "x.json").symlink_to(tmp_path / "outside.json")

    catalog = _local(root)

    assert catalog.entries == []
    (error,) = catalog.errors
    assert (error.kind, error.entry) == ("note", "notes/x.json")
    assert "outside the repo" in error.message
    assert "s3cret" not in catalog.model_dump_json()


def test_a_linked_folder_is_not_entered(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _write(tmp_path / "home" / ".ssh" / "id_rsa", "secret")
    _write(tmp_path / "home" / "x.json", {"id": "x"})
    root.mkdir()
    (root / "notes").symlink_to(tmp_path / "home")
    _manifest(root, catalogs={"note": "**"})

    catalog = _local(root)

    assert (catalog.entries, catalog.errors) == ([], [])


@pytest.mark.timeout(30)
def test_folders_linking_back_into_the_repo_cannot_blow_up_a_glob(
    tmp_path: Path,
) -> None:
    root = tmp_path / "repo"
    root.mkdir()
    (root / "a").symlink_to(".")
    (root / "b").symlink_to(".")
    _manifest(root, catalogs={"note": "/".join(["*"] * 31) + "/x"})

    catalog = _local(root)

    assert (catalog.entries, catalog.errors) == ([], [])


def test_globs_never_read_hidden_files(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _manifest(root, catalogs={"note": "**/*.json"})
    _write(root / ".hidden" / "h.json", {"id": "hidden"})
    _write(root / "notes" / ".h.json", {"id": "hidden-file"})
    _write(root / "notes" / "a.json", {"id": "a"})
    _write(root / "docs" / "deep" / "b.json", {"id": "b"})

    catalog = _local(root)

    assert catalog.errors == []
    assert [e.id for e in catalog.entries] == ["note:b@m", "note:a@m"]


@pytest.mark.parametrize(
    ("pattern", "path", "matches"),
    [
        ("notes/*.json", "notes/a.json", True),
        ("notes/*.json", "notes/deep/a.json", False),
        ("notes/*.json", "Notes/a.json", False),
        ("**/a.json", "a.json", True),
        ("**/a.json", "x/y/a.json", True),
        ("x/**/a.json", "x/a.json", True),
        ("x/**", "x/y/z", True),
        ("**", "anything/at/all", True),
        ("*/a.json", "x/y/a.json", False),
        ("notes/?.json", "notes/ab.json", False),
        ("notes/a.json/more", "notes/a.json", False),
    ],
)
def test_glob_matching(tmp_path: Path, pattern, path, matches) -> None:
    root = tmp_path / "repo"
    _manifest(root, catalogs={"note": pattern})
    _write(root / path, {"id": "x"})

    catalog = _local(root)

    assert [e.id for e in catalog.entries] == (["note:x@m"] if matches else [])


@pytest.mark.timeout(30)
def test_a_fifo_is_skipped_not_read(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _manifest(root)
    _write(root / "notes" / "a.json", {"id": "a"})
    os.mkfifo(root / "notes" / "pipe.json")

    catalog = _local(root)

    assert ([e.id for e in catalog.entries], catalog.errors) == (["note:a@m"], [])


def test_symlink_loops_are_outside_the_repo(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _manifest(root, skills=[{"name": "s", "source": "./loop"}])
    _write(root / "notes" / "x.json", {"id": "x", "source": "./loop"})
    (root / "loop").symlink_to("loop")

    catalog = _local(root)

    assert [(e.id, e.install_source) for e in catalog.entries] == [("note:x@m", None)]
    assert _errors(catalog) == {(None, "s")}


@pytest.mark.parametrize(
    ("source", "local", "git"),
    [
        ("./notes/x", "{root}/notes/x", ("github:acme/m", "notes/x")),
        ("../outside", None, None),
        ("/etc", None, None),
        # Another repository is not this marketplace's to vouch for.
        ("https://evil.example/x", None, None),
        ("github:evil/x", None, None),
        ("git@github.com:evil/x.git", None, None),
    ],
)
def test_readers_get_install_coordinates_inside_the_repo(
    tmp_path: Path, source, local, git
) -> None:
    root = tmp_path / "repo"
    _manifest(root)
    _write(root / "notes" / "x.json", {"id": "x", "source": source})
    (root / "notes" / "x").mkdir()

    local_entry = _by_id(_local(root))["note:x@m"]
    git_entry = _by_id(_git(root))["note:x@m"]

    resolved = str(root.resolve())
    assert local_entry.install_source == (
        local and CatalogInstallSource(source=local.format(root=resolved))
    )
    assert git_entry.install_source == (
        git and CatalogInstallSource(source=git[0], ref="main", repo_path=git[1])
    )


def test_an_id_listed_twice_is_one_entry_and_an_error(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _manifest(root)
    _write(root / "notes" / "a.json", {"id": "x", "version": "1"})
    _write(root / "notes" / "b.json", {"id": "x", "version": "2"})

    catalog = _local(root)

    assert [(e.id, e.version) for e in catalog.entries] == [("note:x@m", "1")]
    assert _errors(catalog) == {("note", "x")}


def test_files_are_read_in_name_order_whatever_the_filesystem_lists(
    tmp_path: Path, monkeypatch
) -> None:
    root = tmp_path / "repo"
    _manifest(root)
    _write(root / "notes" / "a.json", {"id": "x", "version": "1"})
    _write(root / "notes" / "b.json", [{"id": "x", "version": "2"}, {"id": "b"}])
    walk = os.walk

    def reversed_walk(top):
        for folder, folders, names in walk(top):
            folders.reverse()
            yield folder, folders, names[::-1]

    monkeypatch.setattr(os, "walk", reversed_walk)

    catalog = _local(root)

    assert [(e.id, e.version) for e in catalog.entries] == [
        ("note:x@m", "1"),
        ("note:b@m", None),
    ]


@pytest.mark.parametrize(
    "pattern",
    [
        "/etc/*.json",
        "../*.json",
        ".",
        "./notes/*.json",
        "notes//*.json",
        "notes/",
        "/".join(["*"] * 33),
        " ",
    ],
)
def test_a_bad_glob_is_an_error_and_other_kinds_still_load(
    tmp_path: Path, pattern
) -> None:
    root = tmp_path / "repo"
    _manifest(root, catalogs={"note": "notes/*.json", "bad": pattern})
    _write(root / "notes" / "a.json", {"id": "a"})

    catalog = _local(root, readers={"note": _note, "bad": _note})

    assert [e.id for e in catalog.entries] == ["note:a@m"]
    (error,) = catalog.errors
    assert (error.kind, error.entry) == ("bad", None)
    assert "Invalid glob" in error.message


# -- the manifest and the source as a whole -----------------------------------


@pytest.mark.parametrize(
    "manifest",
    [
        '{"plugins": "nope"}',
        "{not json",
        '{"plugins": ' + "[" * 100_000,
        '{"name": "m"}',
        # A structured source without its repository fails the whole manifest.
        '{"name": "m", "owner": {"name": "M"},'
        ' "plugins": [{"name": "b", "source": {"source": "github"}}]}',
    ],
)
def test_invalid_manifest_is_one_error(tmp_path: Path, manifest) -> None:
    root = tmp_path / "repo"
    _write(root / ".plugin" / "marketplace.json", manifest)
    _write(root / "notes" / "x.json", {"id": "x"})

    catalog = _local(root)

    assert catalog.entries == []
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
    _write(root / "notes" / "y.json", {"id": "y"})
    registration = MarketplaceRegistration(name="m", source="internal-api:acme")

    with patch(FETCH, side_effect=AssertionError("must not fetch")):
        catalog = read_catalog(registration, root, readers=READERS)

    assert catalog.errors == []
    assert catalog.resolved_ref is None
    assert sorted(_by_id(catalog)) == ["note:y@m", "skill:x@m"]
    assert _by_id(catalog)["skill:x@m"].install_source == CatalogInstallSource(
        source=str((root / "skills" / "x").resolve())
    )
