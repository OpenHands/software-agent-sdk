# Installation

Generic framework for installing, tracking, and loading extensions from local
or remote sources.

## Overview

The installation module is **extension-type agnostic**.  It is parameterised by
a type `T` (any object with `name`, `version`, and `description` attributes)
and an `InstallationInterface[T]` that knows how to load `T` from a directory.
Everything else — fetching, copying, metadata bookkeeping, enable/disable
state — is handled generically.

## Usage

### 1. Define your extension type and loader

```python
from pathlib import Path
from pydantic import BaseModel
from openhands.sdk.extensions.installation import (
    InstallationInterface,
    InstallationManager,
)


class Widget(BaseModel):
    name: str
    version: str
    description: str


class WidgetLoader(InstallationInterface[Widget]):
    @staticmethod
    def load_from_dir(extension_dir: Path) -> Widget:
        return Widget.model_validate_json((extension_dir / "widget.json").read_text())
```

### 2. Create a manager

```python
manager = InstallationManager(
    installation_dir=Path("~/.myapp/widgets/installed").expanduser(),
    installation_interface=WidgetLoader(),
)
```

### 3. Manage extensions

```python
# Install from a local path or remote source
info = manager.install("github:owner/my-widget", ref="v1.0.0")
info = manager.install("/path/to/local/widget")

# Force-overwrite an existing installation (preserves enabled state)
info = manager.install("github:owner/my-widget", force=True)

# List / load
all_info = manager.list_installed()  # List[InstallationInfo]
widgets = manager.load_installed()  # List[Widget]  (enabled only)

# Enable / disable
manager.disable("my-widget")  # excluded from load_installed()
manager.enable("my-widget")  # included again

# Look up a single extension
info = manager.get("my-widget")  # InstallationInfo | None

# Update to latest from the original source
info = manager.update("my-widget")

# Remove completely
manager.uninstall("my-widget")
```

## Self-healing metadata

`list_installed()` automatically reconciles the `.installed.json` metadata
with what is actually on disk:

- **Stale entries** — if a tracked extension's directory has been manually
  deleted, the metadata entry is pruned.
- **Untracked directories** — if a valid extension directory exists but is not
  in metadata, it is discovered and added with `source="local"`, enabled
  unless the manager was created with `new_extensions_enabled=False` (as
  Canvas extensions are, which also makes new installs land disabled).
- **Unparseable metadata** — a list or any other write moves a
  `.installed.json` it can read but not parse to
  `.installed.json.corrupt-<UTC time>` and rebuilds it from the directories on
  disk, so every entry comes back with `source="local"`. The rebuilt file keeps
  the old file's permissions (and its owner when root rebuilds it). A file it
  cannot read at all is left unchanged, and `InstallationMetadataLoadError` is
  raised. `list_installed(strict=True)` raises the parser's error instead of
  moving the file aside.

This means the metadata file is always the single source of truth *after* a
list call, even if the filesystem was modified externally.

`load_installed()` applies the same rules in memory only. It takes no lock and
never writes the file, so loading never waits on an install or toggle in
progress. A directory copied in by hand is loaded right away, but it is recorded
in the metadata file only on the next `list_installed()`. One rule differs: a
tracked extension whose directory is missing is skipped, not pruned. Without the
lock, a load can run between an update's two renames, and a pruned entry would
come back as a newly found (enabled) extension. A metadata file it cannot read
loads no extensions; a file it can read but not parse loads the directories it
finds, as the rebuild would record them.

The Canvas loader, `load_installed_canvas_extensions()` in the agent server, is
the exception: it goes through the locked listing, so it records discovered
directories disabled, and it can wait for the lock and time out
(`InstallationMetadataLockTimeoutError`). Nothing in the server calls it.

## Extension naming

Extension names must be **kebab-case** (`^[a-z0-9]+(-[a-z0-9]+)*$`).  This is
enforced on install, uninstall, enable, disable, get, and update to prevent
path-traversal attacks (e.g. `../evil`).
