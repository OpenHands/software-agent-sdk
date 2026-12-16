import os
import secrets
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Final

from openhands.sdk.logger import get_logger


logger = get_logger(__name__)

# Suffix that marks a file as still being written. ``atomic_write_text`` writes
# to ``.<name>.<random>.tmp`` next to ``path`` and then renames it to ``<name>``.
_TEMP_SUFFIX: Final[str] = ".tmp"

# On Windows, a file being replaced cannot be opened by anyone else for an
# instant: ``os.replace`` holds the destination open with delete access, and
# Python opens files without delete sharing. So a replace fails while a reader
# has the destination open, and a read fails while a replace is in progress.
# Both raise ``PermissionError``, and both are retried every 10 ms for about
# 1 s before the error is raised. Readers hold the file only for one read, so
# under a steady stream of reads many short attempts get through where a few
# spaced-out ones can each land on a read. On other platforms neither fails
# that way, and neither is retried.
_RETRY_ON_PERMISSION_ERROR: Final[bool] = os.name == "nt"
_PERMISSION_ERROR_RETRY_DELAYS: Final[tuple[float, ...]] = (0.01,) * 100


def is_temp_file(path: Path) -> bool:
    """Return True if ``path`` is named like a file that is still being written.

    That is any ``*.tmp`` name: ``atomic_write_text``'s temp files, and those of
    other writers that use the same suffix for a file they rename into place.
    """
    return path.suffix == _TEMP_SUFFIX


def _retry_on_permission_error[T](operation: Callable[[], T]) -> T:
    """Run ``operation``, retried while a concurrent replace or read blocks it."""
    if _RETRY_ON_PERMISSION_ERROR:
        for delay in _PERMISSION_ERROR_RETRY_DELAYS:
            try:
                return operation()
            except PermissionError:
                time.sleep(delay)
    return operation()


def read_text_retrying(path: Path) -> str:
    """Read ``path`` as UTF-8, retried while a replace is in progress.

    For reading, without a lock, a file that ``atomic_write_text`` may replace
    at any moment.
    """
    return _retry_on_permission_error(lambda: path.read_text(encoding="utf-8"))


def replace_retrying(source: Path, destination: Path) -> None:
    """``os.replace`` ``source`` onto ``destination``, retried while a read or
    replace is in progress.

    For moving a file that lock-free readers (``read_text_retrying``) may have
    open at any moment.
    """
    _retry_on_permission_error(lambda: os.replace(source, destination))


# ``tempfile.mkstemp``'s flags, for a temp file it can't create: one whose mode
# the umask decides. Windows has no ``O_NOFOLLOW`` and needs ``O_BINARY`` to
# keep the C runtime from translating newlines a second time.
_TEMP_OPEN_FLAGS: Final[int] = (
    os.O_RDWR
    | os.O_CREAT
    | os.O_EXCL
    | (os.O_BINARY if sys.platform == "win32" else os.O_NOFOLLOW)
)


def _create_temp_file_with_umask_mode(path: Path) -> tuple[int, str]:
    """Create a temp file next to ``path`` the way ``open()`` creates a file.

    Like ``tempfile.mkstemp``, but the file starts as ``0o666`` and the umask
    removes bits from it, where ``mkstemp`` always creates ``0o600``. The umask
    itself can only be read by setting it, which would change it for every
    thread in the process for that moment.
    """
    for _ in range(100):
        name = os.path.join(
            path.parent, f".{path.name}.{secrets.token_hex(8)}{_TEMP_SUFFIX}"
        )
        try:
            return os.open(name, _TEMP_OPEN_FLAGS, 0o666), name
        except FileExistsError:
            continue
    raise FileExistsError(f"No unused temporary file name next to {path}")


def atomic_write_text(
    path: Path,
    value: str,
    mode: int | None = 0o600,
    owner: tuple[int, int] | None = None,
) -> None:
    """Atomically write text to ``path`` by replacing it.

    ``mode`` is the permission bits ``path`` ends up with: owner-only by
    default. ``None`` leaves them to the umask, as for a file ``open()`` creates.

    ``owner`` is a ``(uid, gid)`` for ``path`` to end up with, on POSIX. It is
    best effort: if it can't be applied, ``path`` keeps the writer's owner and
    a warning is logged.
    """
    if mode is None:
        fd, temporary_name = _create_temp_file_with_umask_mode(path)
    else:
        fd, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=_TEMP_SUFFIX, dir=path.parent
        )
    temporary_path = Path(temporary_name)
    try:
        if mode is not None:
            fchmod = getattr(os, "fchmod", None)
            if fchmod is None:
                os.chmod(temporary_path, mode)
            else:
                fchmod(fd, mode)
        if owner is not None and sys.platform != "win32":
            try:
                os.fchown(fd, *owner)
            except OSError as e:
                logger.warning(f"Could not keep the owner of {path}: {e}")
        file = os.fdopen(fd, "w", encoding="utf-8")
        fd = -1
        with file:
            file.write(value)
            file.flush()
            os.fsync(file.fileno())
        replace_retrying(temporary_path, path)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    if os.name == "posix":
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
