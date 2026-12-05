import os
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import BaseModel, ValidationError

from openhands.sdk.extensions.fetch import ExtensionFetchError
from openhands.sdk.extensions.installation import (
    InstallationInfo,
    InstallationInterface,
    InstallationManager,
    InstallationMetadata,
    InstallationMetadataLoadError,
)


class MockExtension(BaseModel):
    name: str
    version: str
    description: str


class MockExtensionInstallationInterface(InstallationInterface):
    @staticmethod
    def load_from_dir(extension_dir: Path) -> MockExtension:
        return MockExtension.model_validate_json(
            (extension_dir / "extension.json").read_text()
        )


def _write_mock_extension(
    directory: Path,
    name: str = "mock-extension",
    version: str = "0.0.1",
    description: str = "Mock extension",
) -> Path:
    """Write a mock extension manifest to a directory."""
    directory.mkdir(parents=True, exist_ok=True)
    ext = MockExtension(name=name, version=version, description=description)
    with (directory / "extension.json").open("w") as f:
        f.write(ext.model_dump_json())
    return directory


@pytest.fixture
def mock_extension() -> MockExtension:
    """Builds an instance of the mock extension class."""
    return MockExtension(
        name="mock-extension", version="0.0.1", description="Mock extension"
    )


@pytest.fixture
def mock_extension_dir(mock_extension: MockExtension, tmp_path: Path) -> Path:
    """Builds a temporary directory for the mock extension, loadable using
    `load_from_dir` functions.
    """
    return _write_mock_extension(
        tmp_path / "mock-extension",
        name=mock_extension.name,
        version=mock_extension.version,
        description=mock_extension.description,
    )


@pytest.fixture
def installation_dir(tmp_path: Path) -> Path:
    """Builds an installation directory."""
    installation_dir: Path = tmp_path / "installed"
    installation_dir.mkdir(parents=True, exist_ok=True)
    return installation_dir


@pytest.fixture
def manager(installation_dir: Path) -> InstallationManager[MockExtension]:
    """Builds an InstallationManager with the mock interface."""
    return InstallationManager(
        installation_dir=installation_dir,
        installation_interface=MockExtensionInstallationInterface(),
    )


# ============================================================================
# Install Tests
# ============================================================================


def test_install_from_local_path(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
    installation_dir: Path,
    mock_extension: MockExtension,
):
    """Test extensions can be installed from local source."""
    extension_info = manager.install(str(mock_extension_dir))

    assert extension_info.name == mock_extension.name
    assert extension_info.version == mock_extension.version
    assert extension_info.description == mock_extension.description

    extension_dir = installation_dir / mock_extension.name
    assert extension_dir.exists()
    assert (extension_dir / "extension.json").exists()

    metadata = InstallationMetadata.load_from_dir(installation_dir)
    assert mock_extension.name in metadata.extensions


def test_install_records_requested_ref(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
):
    """Test that the ref passed to install() is recorded as requested_ref,
    separately from the resolved commit SHA."""
    with patch(
        "openhands.sdk.extensions.installation.manager.fetch_with_resolution",
        return_value=(mock_extension_dir, "abc123"),
    ):
        info = manager.install(source="github:org/repo", ref="v1.0.0")

    assert info.requested_ref == "v1.0.0"
    assert info.resolved_ref == "abc123"


def test_install_without_ref_leaves_requested_ref_none(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
):
    """Test that omitting ref leaves requested_ref unset, even though a
    resolved_ref is still recorded (tracking a moving ref)."""
    with patch(
        "openhands.sdk.extensions.installation.manager.fetch_with_resolution",
        return_value=(mock_extension_dir, "abc123"),
    ):
        info = manager.install(source="github:org/repo")

    assert info.requested_ref is None
    assert info.resolved_ref == "abc123"


def test_update_reclones_with_credentialed_source(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
    mock_extension: MockExtension,
):
    """update() re-clones using the real credential recorded in .installed.json.

    Extensions have no ${VAR} mechanism and the extensions layer has no cipher,
    so the source is kept intact at rest; redacting it here would make a private
    extension fail to re-clone on update (regression guard for issue #3752)."""
    cred = "https://oauth2:SUPER_SECRET@github.com/org/repo.git"
    with patch(
        "openhands.sdk.extensions.installation.manager.fetch_with_resolution",
        return_value=(mock_extension_dir, "abc123"),
    ) as mock_fetch:
        manager.install(source=cred, force=True)  # records cred in .installed.json
        mock_fetch.reset_mock()
        manager.update(mock_extension.name)  # re-fetch from the stored source

    assert mock_fetch.call_count == 1
    assert mock_fetch.call_args.kwargs["source"] == cred


def test_install_already_exist_raises_error(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
):
    """Test that installing an existing extension raises FileExistsError."""
    manager.install(mock_extension_dir)

    with pytest.raises(FileExistsError):
        manager.install(mock_extension_dir)

    assert manager.install(mock_extension_dir, force=True)


def test_install_with_force_overwrites(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
    installation_dir: Path,
    mock_extension: MockExtension,
):
    """Test that force=True overwrites existing installation."""
    manager.install(mock_extension_dir)

    marker_file = installation_dir / mock_extension.name / "marker.txt"
    marker_file.write_text("MARK")
    assert marker_file.exists()

    manager.install(mock_extension_dir, force=True)

    assert not marker_file.exists()


def test_failed_force_git_install_preserves_files_and_metadata(
    manager: InstallationManager[MockExtension],
    installation_dir: Path,
    mock_extension: MockExtension,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    source = _write_mock_extension(tmp_path / "source")
    subprocess.run(["git", "init", "-q", "-b", "main"], cwd=source, check=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.invalid"],
        cwd=source,
        check=True,
    )
    subprocess.run(["git", "config", "user.name", "Test"], cwd=source, check=True)
    subprocess.run(["git", "config", "commit.gpgSign", "false"], cwd=source, check=True)
    subprocess.run(["git", "add", "."], cwd=source, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=source, check=True)
    monkeypatch.setattr(
        "openhands.sdk.extensions.installation.manager.DEFAULT_CACHE_DIR",
        tmp_path / "cache",
    )
    source_url = f"file://{source}"
    manager.install(source_url)

    installed_dir = installation_dir / mock_extension.name
    manifest_path = installed_dir / "extension.json"
    manifest_before = manifest_path.read_bytes()
    marker_file = installed_dir / "marker.txt"
    marker_file.write_text("original")
    metadata_path = installation_dir / ".installed.json"
    metadata_before = metadata_path.read_bytes()

    with pytest.raises(ExtensionFetchError, match="Failed to fetch extension"):
        manager.install(source=source_url, ref="missing-ref", force=True)

    assert marker_file.read_text() == "original"
    assert manifest_path.read_bytes() == manifest_before
    assert metadata_path.read_bytes() == metadata_before


def test_install_invalid_extension_name_raises_error(
    manager: InstallationManager[MockExtension],
    tmp_path: Path,
):
    """Test that installing an extension with an invalid manifest name fails."""
    bad_dir = _write_mock_extension(tmp_path / "bad-ext", name="bad_name")

    with pytest.raises(ValueError, match="Invalid extension name"):
        manager.install(str(bad_dir))


def test_install_force_preserves_enabled_state(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
):
    """Test that force reinstall preserves the existing enabled state."""
    manager.install(str(mock_extension_dir))
    manager.disable("mock-extension")

    info = manager.install(mock_extension_dir, force=True)

    assert info.enabled is False


def _write_stale_entry(installation_dir: Path, *, enabled: bool) -> None:
    """Track ``mock-extension`` without its directory, as after a manual delete."""
    with InstallationMetadata.open(installation_dir) as session:
        session.extensions["mock-extension"] = InstallationInfo(
            name="mock-extension",
            source="local",
            install_path=installation_dir / "mock-extension",
            enabled=enabled,
        )


def test_install_keeps_a_stale_entrys_enabled_state_by_default(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
    installation_dir: Path,
):
    """A tracked entry whose directory went missing still decides ``enabled``."""
    _write_stale_entry(installation_dir, enabled=False)

    info = manager.install(str(mock_extension_dir))

    assert info.enabled is False


@pytest.fixture
def disabled_by_default_manager(
    installation_dir: Path,
) -> InstallationManager[MockExtension]:
    return InstallationManager(
        installation_dir=installation_dir,
        installation_interface=MockExtensionInstallationInterface(),
        new_extensions_enabled=False,
    )


def test_new_extensions_disabled_records_a_new_install_disabled(
    disabled_by_default_manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
    installation_dir: Path,
):
    info = disabled_by_default_manager.install(str(mock_extension_dir))

    assert info.enabled is False
    on_disk = InstallationMetadata.load_from_dir(installation_dir)
    assert on_disk.extensions["mock-extension"].enabled is False


def test_new_extensions_disabled_ignores_a_stale_entrys_enabled_state(
    disabled_by_default_manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
    installation_dir: Path,
):
    """Without its directory the extension is not installed, so a leftover
    ``enabled: true`` must not carry over to a new install."""
    _write_stale_entry(installation_dir, enabled=True)

    info = disabled_by_default_manager.install(str(mock_extension_dir))

    assert info.enabled is False


def test_new_extensions_disabled_keeps_state_on_force_reinstall(
    disabled_by_default_manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
):
    disabled_by_default_manager.install(str(mock_extension_dir))
    assert disabled_by_default_manager.enable("mock-extension")

    info = disabled_by_default_manager.install(str(mock_extension_dir), force=True)

    assert info.enabled is True


def test_new_extensions_disabled_records_discovered_directories_disabled(
    disabled_by_default_manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
    installation_dir: Path,
):
    """Both listing and enable/disable discover untracked directories."""
    disabled_by_default_manager.install(str(mock_extension_dir))
    _write_mock_extension(installation_dir / "listed-ext", name="listed-ext")

    listed = disabled_by_default_manager.list_installed()
    _write_mock_extension(installation_dir / "toggled-ext", name="toggled-ext")
    assert disabled_by_default_manager.enable("mock-extension")

    assert {i.name: i.enabled for i in listed}["listed-ext"] is False
    on_disk = InstallationMetadata.load_from_dir(installation_dir).extensions
    assert on_disk["listed-ext"].enabled is False
    assert on_disk["toggled-ext"].enabled is False
    assert on_disk["mock-extension"].enabled is True


# ============================================================================
# Uninstall Tests
# ============================================================================


def test_uninstall_existing_extension(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
    installation_dir: Path,
):
    """Test uninstalling an existing extension."""
    manager.install(str(mock_extension_dir))

    result = manager.uninstall("mock-extension")

    assert result is True
    assert not (installation_dir / "mock-extension").exists()

    metadata = InstallationMetadata.load_from_dir(installation_dir)
    assert "mock-extension" not in metadata.extensions


def test_uninstall_nonexistent_extension(
    manager: InstallationManager[MockExtension],
):
    """Test uninstalling an extension that doesn't exist."""
    result = manager.uninstall("nonexistent")
    assert result is False


def test_uninstall_untracked_extension_does_not_delete(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
    installation_dir: Path,
):
    """Test that uninstall refuses to delete untracked extension directories."""
    dest = installation_dir / "untracked-ext"
    shutil.copytree(mock_extension_dir, dest)

    # Rewrite the manifest so the name matches the directory
    _write_mock_extension(dest, name="untracked-ext")

    result = manager.uninstall("untracked-ext")

    assert result is False
    assert dest.exists()


def test_uninstall_tracked_but_directory_missing(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
    installation_dir: Path,
):
    """Test that uninstall succeeds when tracked but directory was already deleted."""
    manager.install(str(mock_extension_dir))
    shutil.rmtree(installation_dir / "mock-extension")

    result = manager.uninstall("mock-extension")

    assert result is True
    metadata = InstallationMetadata.load_from_dir(installation_dir)
    assert "mock-extension" not in metadata.extensions


def test_uninstall_invalid_name_raises_error(
    manager: InstallationManager[MockExtension],
):
    """Test that invalid extension names are rejected."""
    with pytest.raises(ValueError, match="Invalid extension name"):
        manager.uninstall("../evil")


# ============================================================================
# List Installed Tests
# ============================================================================


def test_list_nonexistent_installation_dir(tmp_path: Path):
    """Test listing when installation_dir doesn't exist returns empty."""
    manager = InstallationManager(
        installation_dir=tmp_path / "does-not-exist",
        installation_interface=MockExtensionInstallationInterface(),
    )
    assert manager.list_installed() == []


def test_list_empty_directory(
    manager: InstallationManager[MockExtension],
):
    """Test listing extensions from empty directory."""
    extensions = manager.list_installed()
    assert extensions == []


def test_list_installed_extensions(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
):
    """Test listing installed extensions."""
    manager.install(str(mock_extension_dir))

    extensions = manager.list_installed()

    assert len(extensions) == 1
    assert extensions[0].name == "mock-extension"
    assert extensions[0].version == "0.0.1"


def test_list_discovers_untracked_extensions(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
    installation_dir: Path,
):
    """Test that list discovers extensions not in metadata."""
    dest = installation_dir / "manual-ext"
    shutil.copytree(mock_extension_dir, dest)
    _write_mock_extension(dest, name="manual-ext")

    extensions = manager.list_installed()

    assert len(extensions) == 1
    assert extensions[0].name == "manual-ext"
    assert extensions[0].source == "local"


def test_list_cleans_up_missing_extensions(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
    installation_dir: Path,
):
    """Test that list removes metadata for missing extensions."""
    manager.install(str(mock_extension_dir))

    shutil.rmtree(installation_dir / "mock-extension")

    extensions = manager.list_installed()

    assert len(extensions) == 0
    metadata = InstallationMetadata.load_from_dir(installation_dir)
    assert "mock-extension" not in metadata.extensions


# ============================================================================
# Load Installed Tests
# ============================================================================


def test_load_nonexistent_installation_dir(tmp_path: Path):
    """Test loading when installation_dir doesn't exist returns empty."""
    manager = InstallationManager(
        installation_dir=tmp_path / "does-not-exist",
        installation_interface=MockExtensionInstallationInterface(),
    )
    assert manager.load_installed() == []


def test_load_empty_directory(
    manager: InstallationManager[MockExtension],
):
    """Test loading extensions from empty directory."""
    extensions = manager.load_installed()
    assert extensions == []


def test_load_installed_extensions(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
):
    """Test loading installed extensions."""
    manager.install(str(mock_extension_dir))

    extensions = manager.load_installed()

    assert len(extensions) == 1
    assert extensions[0].name == "mock-extension"


def test_load_installed_skips_extension_that_fails_to_load(
    manager: InstallationManager[MockExtension],
    installation_dir: Path,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
):
    manager.install(str(_write_mock_extension(tmp_path / "broken", name="broken")))
    manager.install(str(_write_mock_extension(tmp_path / "working", name="working")))
    (installation_dir / "broken" / "extension.json").write_text("{not json")

    with caplog.at_level(
        "WARNING", logger="openhands.sdk.extensions.installation.manager"
    ):
        extensions = manager.load_installed()

    assert [extension.name for extension in extensions] == ["working"]
    assert "Failed to load installed extension 'broken'" in caplog.text


def test_load_installed_reconciles_without_writing_metadata(
    manager: InstallationManager[MockExtension],
    installation_dir: Path,
    tmp_path: Path,
):
    """A deleted directory is skipped and a copied-in one is loaded, but only
    ``list_installed()`` records either change."""
    manager.install(str(_write_mock_extension(tmp_path / "kept", name="kept")))
    manager.install(str(_write_mock_extension(tmp_path / "deleted", name="deleted")))
    shutil.rmtree(installation_dir / "deleted")
    _write_mock_extension(installation_dir / "copied-in", name="copied-in")
    metadata_path = InstallationMetadata.get_metadata_path(installation_dir)
    before = metadata_path.read_bytes()

    extensions = manager.load_installed()

    assert [extension.name for extension in extensions] == ["kept", "copied-in"]
    assert metadata_path.read_bytes() == before


def test_load_installed_with_corrupt_metadata_loads_directories_without_writing(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
    installation_dir: Path,
):
    manager.install(str(mock_extension_dir))
    metadata_path = InstallationMetadata.get_metadata_path(installation_dir)
    metadata_path.write_text("{invalid json")

    extensions = manager.load_installed()

    assert [extension.name for extension in extensions] == ["mock-extension"]
    assert metadata_path.read_text() == "{invalid json"


def test_get_leaves_corrupt_metadata_in_place(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
    installation_dir: Path,
):
    """Only a write session moves a corrupt file aside, never a lock-free read."""
    manager.install(str(mock_extension_dir))
    metadata_path = InstallationMetadata.get_metadata_path(installation_dir)
    metadata_path.write_text("{invalid json")

    assert manager.get("mock-extension") is None

    assert metadata_path.read_text() == "{invalid json"
    assert list(installation_dir.glob(".installed.json.corrupt-*")) == []


def test_strict_load_installed_raises_on_corrupt_metadata_without_writing(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
    installation_dir: Path,
):
    manager.install(str(mock_extension_dir))
    metadata_path = InstallationMetadata.get_metadata_path(installation_dir)
    metadata_path.write_text("{invalid json")

    with pytest.raises(ValidationError):
        manager.load_installed(strict=True)

    assert metadata_path.read_text() == "{invalid json"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
@pytest.mark.skipif(
    getattr(os, "geteuid", lambda: -1)() == 0,
    reason="root bypasses file permissions",
)
def test_load_installed_with_unreadable_metadata_loads_nothing(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
    installation_dir: Path,
):
    """Metadata that can't be read says nothing about which extensions are
    disabled, so loading every directory as a newly found one would enable
    them all."""
    manager.install(str(mock_extension_dir))
    manager.disable("mock-extension")
    metadata_path = InstallationMetadata.get_metadata_path(installation_dir)
    content = metadata_path.read_bytes()
    metadata_path.chmod(0)
    try:
        extensions = manager.load_installed()
        with pytest.raises(PermissionError):
            manager.load_installed(strict=True)
    finally:
        metadata_path.chmod(0o644)

    assert extensions == []
    assert metadata_path.read_bytes() == content


def test_strict_list_installed_raises_on_corrupt_metadata_without_moving_it(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
    installation_dir: Path,
):
    manager.install(str(mock_extension_dir))
    metadata_path = InstallationMetadata.get_metadata_path(installation_dir)
    metadata_path.write_text("{invalid json")

    with pytest.raises(ValidationError):
        manager.list_installed(strict=True)

    assert metadata_path.read_text() == "{invalid json"
    assert list(installation_dir.glob(".installed.json.corrupt-*")) == []


def test_disable_extension_filters_load(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
):
    """Test that disabled extensions are excluded from load."""
    manager.install(str(mock_extension_dir))

    assert manager.disable("mock-extension") is True

    extensions = manager.load_installed()
    assert extensions == []

    info = manager.get("mock-extension")
    assert info is not None
    assert info.enabled is False


def test_enable_extension_restores_load(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
):
    """Test that re-enabled extensions are loaded again."""
    manager.install(str(mock_extension_dir))
    manager.disable("mock-extension")

    assert manager.enable("mock-extension") is True

    extensions = manager.load_installed()
    assert len(extensions) == 1
    assert extensions[0].name == "mock-extension"


def test_enable_nonexistent_extension_returns_false(
    manager: InstallationManager[MockExtension],
):
    """Test that enabling a nonexistent extension returns False."""
    assert manager.enable("nonexistent") is False


def test_disable_nonexistent_extension_returns_false(
    manager: InstallationManager[MockExtension],
):
    """Test that disabling a nonexistent extension returns False."""
    assert manager.disable("nonexistent") is False


# ============================================================================
# Get Extension Tests
# ============================================================================


def test_get_existing_extension(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
):
    """Test getting info for an existing extension."""
    manager.install(str(mock_extension_dir))

    info = manager.get("mock-extension")

    assert info is not None
    assert info.name == "mock-extension"


def test_get_nonexistent_extension(
    manager: InstallationManager[MockExtension],
):
    """Test getting info for a nonexistent extension."""
    info = manager.get("nonexistent")
    assert info is None


def test_get_extension_with_missing_directory(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
    installation_dir: Path,
):
    """Test getting info when extension directory is missing."""
    manager.install(str(mock_extension_dir))

    shutil.rmtree(installation_dir / "mock-extension")

    info = manager.get("mock-extension")
    assert info is None


# ============================================================================
# Update Extension Tests
# ============================================================================


def test_update_existing_extension_local(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
):
    """Test updating an installed extension from local source."""
    manager.install(str(mock_extension_dir))
    manager.disable("mock-extension")

    # Modify the source to a new version
    _write_mock_extension(
        mock_extension_dir,
        name="mock-extension",
        version="0.0.2",
        description="Updated extension",
    )

    updated = manager.update("mock-extension")

    assert updated is not None
    assert updated.version == "0.0.2"
    assert updated.enabled is False


def test_update_nonexistent_extension(
    manager: InstallationManager[MockExtension],
):
    """Test updating an extension that doesn't exist."""
    info = manager.update("nonexistent")
    assert info is None


def test_update_clears_requested_ref_to_track_latest(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
):
    """update() re-fetches with ref=None, so a previously pinned requested_ref
    is cleared to reflect that the extension now tracks the latest version."""
    with patch(
        "openhands.sdk.extensions.installation.manager.fetch_with_resolution",
        return_value=(mock_extension_dir, "abc123"),
    ) as mock_fetch:
        info = manager.install(source="github:org/repo", ref="v1.0.0")
        assert info.requested_ref == "v1.0.0"

        mock_fetch.return_value = (mock_extension_dir, "def456")
        updated = manager.update("mock-extension")

    assert updated is not None
    assert updated.requested_ref is None
    assert updated.resolved_ref == "def456"


# ============================================================================
# Unloadable Metadata Tests
# ============================================================================


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
@pytest.mark.skipif(
    getattr(os, "geteuid", lambda: -1)() == 0,
    reason="root bypasses file permissions",
)
def test_list_installed_keeps_unreadable_metadata(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
    mock_extension: MockExtension,
):
    """list_installed() must not rewrite an unreadable file as local/enabled."""
    manager.install(str(mock_extension_dir))
    manager.disable(mock_extension.name)
    metadata_path = InstallationMetadata.get_metadata_path(manager.installation_dir)
    metadata_path.chmod(0)
    try:
        with pytest.raises(InstallationMetadataLoadError):
            manager.list_installed()
    finally:
        metadata_path.chmod(0o644)

    info = manager.get(mock_extension.name)
    assert info is not None
    assert info.source == str(mock_extension_dir)
    assert info.enabled is False


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
@pytest.mark.skipif(
    getattr(os, "geteuid", lambda: -1)() == 0,
    reason="root bypasses file permissions",
)
def test_get_reads_a_read_only_installation_dir(
    manager: InstallationManager[MockExtension],
    mock_extension_dir: Path,
    mock_extension: MockExtension,
):
    """get() is read-only, so it must not need to create the lock file."""
    manager.install(str(mock_extension_dir))
    manager.disable(mock_extension.name)
    lock_path = manager.installation_dir / ".metadata.lock"
    lock_path.unlink(missing_ok=True)
    manager.installation_dir.chmod(0o555)
    try:
        info = manager.get(mock_extension.name)
    finally:
        manager.installation_dir.chmod(0o755)

    assert info is not None
    assert info.source == str(mock_extension_dir)
    assert info.enabled is False
    assert not lock_path.exists()
