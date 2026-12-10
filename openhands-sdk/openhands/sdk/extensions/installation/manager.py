from __future__ import annotations

import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from openhands.sdk.extensions.fetch import (
    SourceType,
    fetch_with_resolution,
    resolve_extension_source,
)
from openhands.sdk.extensions.installation.info import InstallationInfo
from openhands.sdk.extensions.installation.interface import (
    ExtensionProtocol,
    InstallationInterface,
)
from openhands.sdk.extensions.installation.metadata import (
    InstallationMetadata,
    MetadataSession,
)
from openhands.sdk.extensions.installation.utils import validate_extension_name
from openhands.sdk.git.utils import extract_repo_name
from openhands.sdk.logger import get_logger
from openhands.sdk.utils.files import replace_retrying
from openhands.sdk.utils.path import get_user_persistence_dir
from openhands.sdk.utils.redact import redact_url_credentials


logger = get_logger(__name__)

DEFAULT_CACHE_DIR = get_user_persistence_dir() / "cache" / "extensions"


@dataclass
class InstallationManager[T: ExtensionProtocol]:
    """Generic manager for installing, tracking, and loading extensions.

    Parameterised by any type ``T`` that satisfies ``ExtensionProtocol``.
    The companion ``InstallationInterface[T]`` tells the manager how to
    load ``T`` from a directory on disk; everything else (fetching, copying,
    metadata bookkeeping) is handled generically.

    Attributes:
        installation_dir: Root directory where extensions are installed.
        installation_interface: Knows how to load ``T`` from a directory.
        new_extensions_enabled: Enabled state recorded for an extension the
            manager starts tracking: a new install, or a directory found by
            discovery. A reinstall over an installed extension keeps its state.
    """

    installation_dir: Path
    installation_interface: InstallationInterface[T]
    new_extensions_enabled: bool = True

    def __post_init__(self) -> None:
        self.installation_dir = self.installation_dir.resolve()

    def metadata_session(self) -> MetadataSession:
        """Open a metadata session bound to this manager's dir and interface.

        Takes the metadata lock when called; use it in a ``with`` statement.
        """
        return InstallationMetadata.open(
            self.installation_dir, interface=self.installation_interface
        )

    def install(
        self,
        source: str | Path,
        ref: str | None = None,
        repo_path: str | None = None,
        force: bool = False,
    ) -> InstallationInfo:
        """Install an extension from a source.

        Fetches the extension from the source, copies it to the installation
        directory, and records installation metadata.  When ``force=True``
        overwrites an existing installation, the previous ``enabled`` state is
        preserved.

        Args:
            source: Extension source — can be a ``"github:owner/repo"``
                shorthand, any git URL, or a local filesystem path.
            ref: Optional branch, tag, or commit to install.
            repo_path: Subdirectory path within the repository (for monorepos).
            force: If True, overwrite existing installation.  If False, raise
                an error if the extension is already installed.

        Returns:
            InstallationInfo with details about the installation.

        Raises:
            ExtensionFetchError: If fetching the extension fails.
            FileExistsError: If extension is already installed and force=False.
            ValueError: If the extension name is invalid.
        """
        info = self._install(source, ref=ref, repo_path=repo_path, force=force)
        assert info is not None, "only an update can find its extension gone"
        return info

    def _install(
        self,
        source: str | Path,
        ref: str | None = None,
        repo_path: str | None = None,
        force: bool = False,
        root_name: str | None = None,
    ) -> InstallationInfo | None:
        """Install as ``install`` does; ``root_name`` marks an update.

        Only ``update`` passes ``root_name``: the installed name. It replaces
        the repository's name as the directory name a remote source without
        ``repo_path`` is loaded from (see ``_load_fetched``), so an extension
        installed under another name keeps it. If that name is no longer
        tracked once the lock is taken (it was uninstalled while the update
        fetched), nothing is installed and ``None`` is returned.
        """
        if isinstance(source, Path):
            source = str(source)

        logger.info(f"Fetching extension from {redact_url_credentials(source)}")
        fetched_path, resolved_ref = fetch_with_resolution(
            source=source,
            cache_dir=DEFAULT_CACHE_DIR,
            ref=ref,
            repo_path=repo_path,
            update=True,
        )

        extension = self._load_fetched(fetched_path, source, repo_path, root_name)
        validate_extension_name(extension.name)

        install_path = self.installation_dir / extension.name
        if install_path.exists() and not force:
            raise FileExistsError(
                f"Extension '{extension.name}' is already installed"
                f" at {install_path}. Use force=True to overwrite."
            )

        info = InstallationInfo.from_extension(
            extension,
            source=source,
            install_path=install_path,
            requested_ref=ref,
            resolved_ref=resolved_ref,
            repo_path=repo_path,
        )

        # Copy outside the lock into a dot-prefixed directory, which discovery
        # skips: a concurrent list never sees a partly copied extension, and
        # lock time doesn't grow with its size. Only the swap into place and
        # the metadata write happen under the lock. Staging inside the
        # installation directory keeps the swap a same-filesystem rename.
        logger.info(f"Installing extension '{extension.name}' to {install_path}")
        self.installation_dir.mkdir(parents=True, exist_ok=True)
        staging_dir = Path(
            tempfile.mkdtemp(
                prefix=f".{extension.name}.installing-", dir=self.installation_dir
            )
        )
        backup_path = staging_dir / "previous"
        # Set under the lock, and only when the rollback rename fails: then
        # backup_path holds the only copy of the previous version.
        previous_kept = False
        try:
            staged_path = staging_dir / "new"
            shutil.copytree(fetched_path, staged_path)

            with self.metadata_session() as session:
                if root_name is not None and root_name not in session.extensions:
                    logger.warning(
                        f"Extension '{root_name}' was uninstalled during its"
                        " update; not reinstalling it"
                    )
                    return None
                if install_path.exists() and not force:
                    raise FileExistsError(
                        f"Extension '{extension.name}' is already installed"
                        f" at {install_path}. Use force=True to overwrite."
                    )
                existing = session.extensions.get(extension.name)
                was_installed = existing is not None and install_path.exists()
                if existing is not None and (
                    was_installed or self.new_extensions_enabled
                ):
                    info.enabled = existing.enabled
                else:
                    info.enabled = self.new_extensions_enabled
                # POSIX rename() can't replace a non-empty directory, so the
                # installed version moves aside first; roll back if the second
                # rename fails. On Windows the renames wait for lock-free
                # readers holding a file inside the directory open.
                replacing = install_path.exists()
                if replacing:
                    replace_retrying(install_path, backup_path)
                try:
                    replace_retrying(staged_path, install_path)
                except OSError:
                    if replacing:
                        try:
                            replace_retrying(backup_path, install_path)
                        except OSError:
                            previous_kept = True
                            raise
                    raise
                session.extensions[extension.name] = info
        finally:
            # The previous version is deleted after the lock is released.
            if previous_kept:
                logger.error(
                    f"Could not restore {install_path} after a failed install;"
                    f" the previous version was kept at {backup_path}"
                )
            else:
                shutil.rmtree(staging_dir, ignore_errors=True)

        logger.info(
            f"Successfully installed extension '{extension.name}' v{info.version}"
        )
        return info

    def _load_fetched(
        self,
        fetched_path: Path,
        source: str,
        repo_path: str | None,
        root_name: str | None = None,
    ) -> T:
        """Load the fetched extension, named after its repository if it is one.

        A remote source without an explicit or embedded subpath is fetched to its
        clone cache, ``<repo>-<hash>``.  A loader that infers the name from the
        directory (a plugin without a manifest) must see ``<repo>`` instead, as
        it would for a local directory, so load from a copy with that name.
        """
        source_type, url, repo_path = resolve_extension_source(source, repo_path)
        if repo_path or source_type == SourceType.LOCAL:
            return self.installation_interface.load_from_dir(fetched_path)

        with tempfile.TemporaryDirectory() as staging:
            load_path = Path(staging) / (root_name or extract_repo_name(url))
            shutil.copytree(
                fetched_path,
                load_path,
                symlinks=True,
                ignore=shutil.ignore_patterns(".git"),
            )
            return self.installation_interface.load_from_dir(load_path)

    def uninstall(self, name: str) -> bool:
        """Uninstall an extension by name.

        Only extensions tracked in the metadata can be uninstalled.  This
        prevents accidentally deleting arbitrary directories that happen to
        exist inside the installation directory.  If the extension's directory
        has already been removed, the metadata entry is still cleaned up.

        Under the lock, the directory is only moved into a dot-prefixed
        directory, which discovery skips; it is deleted after the lock is
        released, so lock time doesn't grow with the extension's size. If the
        move fails (on Windows: a file in the directory is open), the extension
        stays installed and tracked.

        Args:
            name: Name of the extension to uninstall.

        Returns:
            True if the extension was uninstalled, False if it wasn't tracked.

        Raises:
            ValueError: If *name* is not valid kebab-case.
        """
        validate_extension_name(name)

        trash_dir: Path | None = None
        try:
            with self.metadata_session() as session:
                if name not in session.extensions:
                    logger.warning(f"Extension '{name}' is not installed")
                    return False

                extension_path = self.installation_dir / name
                if extension_path.exists():
                    logger.info(
                        f"Uninstalling extension '{name}' from {extension_path}"
                    )
                    trash_dir = Path(
                        tempfile.mkdtemp(
                            prefix=f".{name}.uninstalling-", dir=self.installation_dir
                        )
                    )
                    replace_retrying(extension_path, trash_dir / name)
                else:
                    logger.warning(
                        f"Extension '{name}' was tracked but {extension_path}"
                        " is missing"
                    )

                del session.extensions[name]
        finally:
            if trash_dir is not None:
                shutil.rmtree(trash_dir, ignore_errors=True)

        logger.info(f"Successfully uninstalled extension '{name}'")
        return True

    def _set_enabled(
        self,
        name: str,
        enabled: bool,
    ) -> bool:
        """Set the enabled state of an installed extension.

        Syncs metadata before checking, so stale or untracked entries are
        reconciled first.  Returns False if the extension is not installed
        or its directory is missing.
        """
        validate_extension_name(name)

        if not self.installation_dir.exists():
            logger.warning(
                f"Installation directory does not exist: {self.installation_dir}"
            )
            return False

        with self.metadata_session() as session:
            session.sync(discovered_enabled=self.new_extensions_enabled)

            info = session.extensions.get(name)
            if info is None:
                logger.warning(f"Extension '{name}' is not installed")
                return False

            extension_path = self.installation_dir / name
            if not extension_path.exists():
                logger.warning(
                    f"Extension '{name}' was tracked but {extension_path} is missing"
                )
                return False

            if info.enabled == enabled:
                return True

            info.enabled = enabled
            session.extensions[name] = info

        state = "enabled" if enabled else "disabled"
        logger.info(f"Successfully {state} extension '{name}'")
        return True

    def enable(self, name: str) -> bool:
        """Enable an installed extension by name."""
        return self._set_enabled(name, True)

    def disable(self, name: str) -> bool:
        """Disable an installed extension by name."""
        return self._set_enabled(name, False)

    def list_installed(self, *, strict: bool = False) -> list[InstallationInfo]:
        """List all installed extensions.

        Self-healing: the metadata file is updated to remove entries whose
        directories have been deleted and to add entries for extension
        directories that were manually copied into the installation directory.

        Returns:
            List of InstallationInfo for each installed extension.
        """
        if not self.installation_dir.exists():
            return []

        with InstallationMetadata.open(
            self.installation_dir,
            interface=self.installation_interface,
            strict=strict,
        ) as session:
            return session.sync(
                strict=strict, discovered_enabled=self.new_extensions_enabled
            )

    def load_installed(self, *, strict: bool = False) -> list[T]:
        """Load all enabled extensions as ``T`` objects.

        Reconciles metadata with the disk like ``list_installed()``, but only
        in memory: it takes no lock and never writes the metadata file. A
        tracked extension whose directory is missing is skipped, not pruned:
        it may be between an update's two renames, and pruning it would let
        discovery load it back as a newly found one. Then loads each enabled
        extension via the installation interface. Disabled
        extensions are skipped, and so is an extension that fails to load, so
        that one broken installation does not hide the others. Strict callers
        receive metadata and load failures instead of a partial result.

        A metadata file that cannot be read loads nothing: it may record
        disabled extensions, which discovery would load as newly found ones.
        A file that is read but cannot be parsed loads the directories found,
        as the write session that rebuilds it would record them.

        Returns:
            List of loaded extension objects of type ``T``.
        """
        if not self.installation_dir.exists():
            return []

        try:
            metadata = InstallationMetadata.load_from_dir(
                self.installation_dir, strict=True
            )
        except FileNotFoundError:
            metadata = InstallationMetadata()
        except OSError as e:
            if strict:
                raise
            logger.warning(
                f"Could not read installation metadata in {self.installation_dir}"
                f" ({e}); loading no installed extensions"
            )
            return []
        except Exception as e:
            if strict:
                raise
            logger.warning(f"Failed to load installed extension metadata: {e}")
            metadata = InstallationMetadata()
        installed = metadata.validate_tracked(
            self.installation_dir, prune_missing=False
        )
        installed += metadata.discover_untracked(
            self.installation_dir,
            self.installation_interface,
            strict=strict,
            enabled=self.new_extensions_enabled,
        )
        extensions: list[T] = []

        for info in installed:
            if not info.enabled:
                continue

            extension_path = self.installation_dir / info.name
            if not extension_path.exists():
                continue
            try:
                extensions.append(
                    self.installation_interface.load_from_dir(extension_path)
                )
            except Exception:
                if strict:
                    raise
                logger.warning(
                    "Failed to load installed extension '%s'; skipping it",
                    info.name,
                    exc_info=True,
                )

        return extensions

    def get(self, name: str) -> InstallationInfo | None:
        """Get information about a specific installed extension.

        Returns ``None`` if the extension is not tracked in metadata or if
        its directory no longer exists on disk.

        Args:
            name: Name of the extension to look up.

        Returns:
            InstallationInfo if the extension is installed, None otherwise.

        Raises:
            ValueError: If *name* is not valid kebab-case.
        """
        validate_extension_name(name)

        metadata = InstallationMetadata.load_from_dir(self.installation_dir)
        info = metadata.extensions.get(name)

        if info is not None:
            extension_path = self.installation_dir / name
            if not extension_path.exists():
                return None

        return info

    def update(self, name: str) -> InstallationInfo | None:
        """Update an installed extension to the latest version.

        Re-fetches the extension from its original source with ``ref=None``
        (i.e. the latest available) and force-reinstalls it.  The previous
        ``enabled`` state is preserved because ``install(force=True)``
        carries it over.  A repository root without a manifest keeps its
        installed name.

        Args:
            name: Name of the extension to update.

        Returns:
            Updated InstallationInfo if successful, None if the extension is
            not installed, or was uninstalled while the update fetched.

        Raises:
            ExtensionFetchError: If fetching the updated extension fails.
            ValueError: If *name* is not valid kebab-case.
        """
        validate_extension_name(name)

        current_info = self.get(name)
        if current_info is None:
            logger.warning(f"Extension {name} not installed")
            return None

        redacted = redact_url_credentials(current_info.source)
        logger.info(f"Updating extension {name} from {redacted}")
        return self._install(
            source=current_info.source,
            ref=None,
            repo_path=current_info.repo_path,
            force=True,
            root_name=name,
        )
