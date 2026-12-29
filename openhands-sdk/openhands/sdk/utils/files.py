import os
import tempfile
from pathlib import Path
from typing import Final
from uuid import uuid4


# Suffix that marks a file as still being written. ``atomic_write_text`` writes
# to ``.<name>.<random>.tmp`` next to ``path`` and then renames it to ``<name>``.
_TEMP_SUFFIX: Final[str] = ".tmp"


def is_temp_file(path: Path) -> bool:
    """Return True if ``path`` is named like a file that is still being written.

    That is any ``*.tmp`` name: ``atomic_write_text``'s temp files, and those of
    other writers that use the same suffix for a file they rename into place.
    """
    return path.suffix == _TEMP_SUFFIX


def atomic_write_text(
    path: Path, value: str, mode: int = 0o600, *, dir_fd: int | None = None
) -> None:
    """Atomically write text, optionally relative to an open POSIX directory.

    With dir_fd, pass a single filename. The caller retains the directory
    descriptor so validation, locking and publication use the same directory.
    """
    if dir_fd is None:
        fd, temporary_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=_TEMP_SUFFIX, dir=path.parent
        )
        temporary_path = Path(temporary_name)
    else:
        if len(path.parts) != 1 or path.name in ("", ".."):
            raise ValueError("Expected a single filename with dir_fd")
        temporary_path = Path(f".{path.name}.{uuid4().hex}{_TEMP_SUFFIX}")
        fd = os.open(
            temporary_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=dir_fd
        )
    try:
        fchmod = getattr(os, "fchmod", None)
        if fchmod is None:
            os.chmod(temporary_path, mode, dir_fd=dir_fd)
        else:
            fchmod(fd, mode)
        file = os.fdopen(fd, "w", encoding="utf-8")
        fd = -1
        with file:
            file.write(value)
            file.flush()
            os.fsync(file.fileno())
        if dir_fd is None:
            os.replace(temporary_path, path)
        else:
            os.replace(temporary_path, path, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(temporary_path, dir_fd=dir_fd)
        except OSError:
            pass
        raise

    if dir_fd is not None:
        os.fsync(dir_fd)
    elif os.name == "posix":
        directory_fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
