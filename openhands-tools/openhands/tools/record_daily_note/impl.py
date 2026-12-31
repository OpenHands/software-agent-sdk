import os
import stat
import time
from contextlib import ExitStack, suppress
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from openhands.sdk.tool import ToolCallContext


if os.name == "posix":
    import fcntl


_MAX_BYTES = 1024 * 1024


def _lock(directory: int) -> None:
    deadline = time.monotonic() + 2
    while True:
        try:
            fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.01)


def _read(directory: int, name: str) -> bytes:
    try:
        fd = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
    except FileNotFoundError:
        return b""
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("Expected a regular daily log with one link")
        data = stream.read(_MAX_BYTES + 1)
        if len(data) > _MAX_BYTES:
            raise ValueError("Daily log too large")
        return data


def _replace(directory: int, name: str, data: bytes) -> None:
    temp = f".{uuid4().hex}.tmp"
    fd = os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(fd)
        os.replace(temp, name, src_dir_fd=directory, dst_dir_fd=directory)
        os.fsync(directory)
    except BaseException:
        with suppress(FileNotFoundError):
            os.unlink(temp, dir_fd=directory)
        raise


def save_note(root: Path, note: str, context: ToolCallContext) -> str:
    instant = datetime.fromisoformat(context.timestamp)
    if instant.tzinfo is None:
        raise ValueError("Expected an event time with a timezone")
    name = f"{instant.astimezone(UTC).date()}.md"
    identity = f"{context.conversation_id}:{context.action_id}".encode()
    marker = f"<!-- openhands:{sha256(identity).hexdigest()} -->".encode()
    entry = b"- " + note.encode() + b" " + marker
    path = f".openhands/memory/{name}"

    with ExitStack() as stack:
        flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
        directory = os.open(root, flags)
        stack.callback(os.close, directory)
        for part in (".openhands", "memory"):
            if not context.is_replay:
                with suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=directory)
            directory = os.open(part, flags, dir_fd=directory)
            stack.callback(os.close, directory)

        _lock(directory)
        data = _read(directory, name)
        if marker in data:
            if entry not in data.splitlines():
                raise ValueError("Conflicting daily note")
            return path
        if context.is_replay:
            raise ValueError("Cannot create notes from replayed actions")
        if data and not data.endswith(b"\n"):
            data += b"\n"
        data += entry + b"\n"
        if len(data) > _MAX_BYTES:
            raise ValueError("Daily log too large")
        _replace(directory, name, data)
    return path
