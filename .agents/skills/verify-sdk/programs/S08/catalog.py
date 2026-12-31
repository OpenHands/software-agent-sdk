"""Marketplace catalogs: load_catalog() and read_catalog().

Usage: catalog.py

One local marketplace ships a plugin and a skill in its manifest and declares
three more kinds under `catalogs`: `app` (read by a caller reader, with a
bad entry, a list file and a hidden file), `deep` (a `**` glob over hidden
folders, a symlinked folder and a symlinked file out of the root) and `mcp`
(declared, no reader). The caller also passes a reader for `note`, which the
manifest does not declare. Then: two badly shaped `catalogs` values, a folder
read with read_catalog() under a source nothing can fetch, the same layout
served from a git repository, and an unreachable source whose URL carries
credentials. No model call is made.
"""

import socket
from pathlib import Path

from build import git_repo, head, skill_md, write
from sdk_verify import emit, run_paths

from openhands.sdk.marketplace import Marketplace, MarketplaceRegistration
from openhands.sdk.marketplace.catalog import (
    CatalogContext,
    CatalogEntry,
    MarketplaceCatalog,
    load_catalog,
    read_catalog,
)


base = run_paths()["run"] / "catalog"
out: dict = {"ok": True}


def read_item(item: dict, context: CatalogContext) -> CatalogEntry:
    """A caller's reader: `{"id": str, "path"?: str}`; anything else is refused."""
    if not isinstance(item.get("id"), str):
        raise ValueError("Missing 'id'")
    path = item.get("path")
    return CatalogEntry(
        kind=context.kind,
        name=item["id"],
        marketplace=context.marketplace,
        title=item["id"],
        runs_code=False,
        install_source=context.install_source(path) if path else None,
        manifest=item,
    )


READERS = {"app": read_item, "deep": read_item, "note": read_item}


def layout(root: Path, catalogs: object) -> Path:
    write(
        root / ".plugin" / "marketplace.json",
        {
            "name": "cat",
            "owner": {"name": "Verify Team"},
            "plugins": [{"name": "hooked", "source": "./plugins/hooked"}],
            "skills": [{"name": "solo", "source": "./skills/solo"}],
            "catalogs": catalogs,
        },
    )
    write(root / "plugins" / "hooked" / ".plugin" / "plugin.json", {"name": "hooked"})
    write(root / "plugins" / "hooked" / "hooks" / "hooks.json", {"hooks": {}})
    write(root / "skills" / "solo" / "SKILL.md", skill_md("solo", "SOLO"))
    write(root / "apps" / "a.json", {"id": "a", "path": "./apps"})
    write(root / "apps" / "list.json", [{"id": "b"}, {"id": "c"}])
    write(root / "apps" / "bad.json", {"id": 5})
    write(root / "apps" / ".hidden.json", {"id": "hidden-file"})
    write(root / "integrations" / "m.json", {"id": "m"})
    write(root / "notes" / "n.json", {"id": "n"})
    return root


def summary(catalog: MarketplaceCatalog) -> dict:
    return {
        "ids": [entry.id for entry in catalog.entries],
        "errors": [[e.kind, e.entry, e.message] for e in catalog.errors],
        "resolved_ref": catalog.resolved_ref,
    }


DECLARED = {"app": "apps/*.json", "deep": "deep/**", "mcp": "integrations/*.json"}

# 1. Declared kinds, readers, hidden files and links, on a local source.
root = layout(base / "local", DECLARED)
outside = base / "outside"
write(outside / "o.json", {"id": "outside-folder", "token": "OUTSIDE-SECRET"})
write(outside / "file.json", {"id": "outside-file", "token": "OUTSIDE-SECRET"})
write(root / "deep" / "x.json", {"id": "x"})
write(root / "deep" / "sub" / "y.json", {"id": "y"})
write(root / "deep" / ".hidden" / "h.json", {"id": "hidden-folder"})
write(root / "deep" / ".h.json", {"id": "hidden-dotfile"})
(root / "deep" / "linked").symlink_to(outside, target_is_directory=True)
(root / "deep" / "link.json").symlink_to(outside / "file.json")
local = load_catalog(
    MarketplaceRegistration(name="cat", source=str(root)), readers=READERS
)
entries = {entry.id: entry for entry in local.entries}
out["local"] = summary(local)
out["local"]["plugin_runs_code"] = entries["plugin:hooked@cat"].runs_code
out["local"]["skill_runs_code"] = entries["skill:solo@cat"].runs_code
out["local"]["app_a_install"] = (
    entries["app:a@cat"].install_source.source
    if entries["app:a@cat"].install_source
    else None
)
out["local"]["app_a_manifest"] = entries["app:a@cat"].manifest
out["local"]["outside_secret_seen"] = "OUTSIDE-SECRET" in local.model_dump_json()
out["local"]["no_readers"] = summary(
    load_catalog(MarketplaceRegistration(name="cat", source=str(root)))
)

# 2. A badly shaped `catalogs` is one catalog error; plugins and skills load.
for label, catalogs in {
    "string": "apps/*.json",
    "list": ["app"],
    "bad_glob": {"app": 5, "deep": "../escape/*.json"},
}.items():
    shaped = layout(base / f"shape-{label}", catalogs)
    out[f"shape_{label}"] = summary(
        load_catalog(
            MarketplaceRegistration(name="cat", source=str(shaped)), readers=READERS
        )
    )
    out[f"shape_{label}"]["manifest_plugins"] = [
        p.name for p in Marketplace.load(shaped).plugins
    ]

# 3. read_catalog: a folder on disk under a source nothing can fetch.
generated = layout(base / "generated", {"app": "apps/*.json"})
on_disk = read_catalog(
    MarketplaceRegistration(name="cat", source="internal-api:acme"),
    generated,
    readers=READERS,
)
out["on_disk"] = summary(on_disk)
out["on_disk"]["skill_install"] = next(
    e.install_source.source
    for e in on_disk.entries
    if e.id == "skill:solo@cat" and e.install_source
)
out["on_disk"]["skill_install_is_folder"] = out["on_disk"]["skill_install"] == str(
    (generated / "skills" / "solo").resolve()
)

# 4. load_catalog fetches a git source; entries install from the registration.
repo = layout(base / "gitrepo", {"app": "apps/*.json"})
url = git_repo(repo, tag="v1")
fetched = load_catalog(
    MarketplaceRegistration(name="cat", source=url, ref="v1"), readers=READERS
)
git_entries = {entry.id: entry for entry in fetched.entries}
out["git"] = summary(fetched)
out["git"]["resolved_is_head"] = fetched.resolved_ref == head(repo)
solo = git_entries["skill:solo@cat"].install_source
out["git"]["skill_install"] = solo.model_dump() if solo else None
app_a = git_entries["app:a@cat"].install_source
out["git"]["app_a_install"] = app_a.model_dump() if app_a else None
out["git"]["source_url"] = url

# 5. An unreachable source with credentials in its URL.
with socket.socket() as probe:
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
unreachable = load_catalog(
    MarketplaceRegistration(
        name="private", source=f"http://user:s3cret-pw@127.0.0.1:{port}/x.git"
    ),
    readers=READERS,
)
out["unreachable"] = summary(unreachable)
out["unreachable"]["error_scope"] = [
    [e.marketplace, e.kind, e.entry] for e in unreachable.errors
]
out["unreachable"]["credential_seen"] = "s3cret-pw" in unreachable.model_dump_json()
emit(out)
