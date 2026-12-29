"""Local daily Markdown logs. A stable event date also covers retries after midnight."""

from __future__ import annotations

import os
import re
import stat
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from hashlib import sha256
from pathlib import Path
from typing import TYPE_CHECKING

from openhands.sdk.tool import ToolCallContext
from openhands.sdk.utils.files import atomic_write_text
from openhands.sdk.utils.redact import (
    redact_text_secrets,
    redact_url_credentials_in_text,
)


if TYPE_CHECKING:
    from openhands.tools.record_learning.definition import RecordLearningAction


_MAX_LOG_BYTES = 4 * 1024 * 1024


# Supplement the SDK's config, provider token and URL checks with explicit
# assignments and command-line options. Don't infer secrets from sentences.
_CREDENTIAL_FIELD = (
    r"(?:password|passwd|passphrase|pwd(?!\s*=\s*[/~.$])|[_-]pass(?=\s*=)|"
    r"(?:api|access|private|secret|signing|auth)[ _-]?key|session[_-]?id|"
    r"(?-i:\b[A-Z][A-Z0-9_]*_(?:KEY|PASS))|"
    r"token|secrets?|credentials?|authorization|cookie)"
)
_CREDENTIAL_PATTERN = re.compile(
    rf"""{_CREDENTIAL_FIELD}["']?\s*[:=](?!=)\s*\S|"""
    rf"""(?<![\w-])--[\w-]*{_CREDENTIAL_FIELD}(?:\s+|["']\s*,\s*["'])\S|"""
    r"\bsession=(?!=)\S|"
    r"\b(?:AKIA|ASIA)[A-Z0-9]{16}\b|\bsk-[A-Za-z0-9_-]{20,}|"
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|://[^/@\s:]*:[^/@\s]+@",
    re.I,
)


def _contains_credentials(note: str) -> bool:
    # The SDK treats any suffix "key=" as a URL parameter. Disambiguate
    # identifiers, keyword arguments and comparisons without hiding values.
    text = re.sub(r"((?<!\S)[a-z0-9_]+_key|[(,]\s*key)=", r"\1 =", note)
    text = re.sub(r"(?<!\S)(\w+)==", r"\1 ==", text)
    return (
        redact_text_secrets(text) != text
        or redact_url_credentials_in_text(note) != note
        or _CREDENTIAL_PATTERN.search(note) is not None
    )


@dataclass(frozen=True)
class DailyMarkdownWriter:
    """Append beneath a trusted, absolute project root on a local POSIX filesystem.

    Writers share a directory lock. A temporary recovery file lets the next
    writer finish an interrupted append before starting a new entry. Keep
    the root and original action timestamp stable across retries.
    """

    root: Path
    timezone: tzinfo = UTC

    def __call__(
        self, action: RecordLearningAction, context: ToolCallContext
    ) -> str | None:
        if len(action.note) > 4096:
            return None
        note = action.single_line
        if (
            not self.root.is_absolute()
            or not note
            or "\x00" in note
            or _contains_credentials(note)
        ):
            return None
        instant = datetime.fromisoformat(context.timestamp)
        if instant.tzinfo is None:
            raise ValueError("Expected a timezone-aware event timestamp")
        day = instant.astimezone(self.timezone).date()
        key = sha256(
            f"{context.conversation_id}:{context.action_id}".encode()
        ).hexdigest()
        marker = f"- <!-- learning:{key} --> ".encode()
        entry = marker + note.encode() + b"\n"
        with ExitStack() as stack:
            directory = _memory_directory(self.root, stack)
            name = f"{day.isoformat()}.md"
            # An instant can fall on at most three calendar dates worldwide.
            # Check the other two before creating a log in a changed time zone.
            utc_day = instant.astimezone(UTC).date()
            for delta in (0, -1, 1):
                candidate = utc_day + timedelta(days=delta)
                if candidate != day and _has_action(
                    directory, candidate.isoformat() + ".md", marker
                ):
                    name = candidate.isoformat() + ".md"
                    break
            if not _append(directory, name, marker, entry):
                return None
        return f".openhands/memory/{name}"


def _check_file(fd: int) -> os.stat_result:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Unsafe log")
    return info


def _read(directory: int, name: str, limit: int) -> bytes | None:
    try:
        fd = os.open(
            name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory
        )
    except FileNotFoundError:
        return None
    with os.fdopen(fd, "rb") as file:
        _check_file(fd)
        data = file.read(limit + 1)
        if len(data) > limit:
            raise ValueError("Oversized memory file")
        return data


# One 4096-character UTF-8 note plus marker, offset and newline.
_MAX_PENDING = 4096 * 4 + 256


def _has_action(directory: int, name: str, marker: bytes) -> bool:
    # Other dates are optional hints for time-zone changes. Never relax
    # validation of the log we actually open for writing.
    try:
        log = _read(directory, name, _MAX_LOG_BYTES) or b""
    except (OSError, ValueError):
        return False
    if log.startswith(marker) or b"\n" + marker in log:
        return True
    try:
        pending = _read_pending(directory, f".{name}.pending")
    except (OSError, ValueError):
        return False
    return pending is not None and pending[2].lstrip(b"\n").startswith(marker)


def _write_all(fd: int, data: bytes) -> None:
    while data:
        count = os.write(fd, data)
        if not count:
            raise OSError("Incomplete daily entry")
        data = data[count:]


def _read_pending(directory: int, name: str) -> tuple[int, int, bytes] | None:
    data = _read(directory, name, _MAX_PENDING)
    if data is None:
        return None
    match = re.fullmatch(
        rb"([0-9]{1,20}) ([0-9]{1,7})\n"
        rb"(\n?- <!-- learning:[a-f0-9]{64} --> [^\r\n\x00]+\n)",
        data,
    )
    if not match:
        raise ValueError("Invalid pending entry")
    return int(match[1]), int(match[2]), match[3]


def _recover(directory: int, name: str, fd: int, previous: bytes) -> bytes:
    """Only complete a verified tail. Never truncate or overwrite other writers."""
    pending = _read_pending(directory, name)
    if pending is None:
        return previous
    inode, start, entry = pending
    info = os.fstat(fd)
    tail = previous[start:]
    # A file editor may have atomically replaced the log. Only replay a
    # verified partial prefix on the original file. Preserve all other bytes.
    if inode == info.st_ino and tail and entry.startswith(tail):
        if info.st_size != len(previous) or start + len(entry) > _MAX_LOG_BYTES:
            raise ValueError("Daily log changed during recovery")
        _write_all(fd, entry[len(tail) :])
        previous += entry[len(tail) :]
    os.fsync(fd)
    os.unlink(name, dir_fd=directory)
    return previous


def _append(directory: int, name: str, marker: bytes, entry: bytes) -> bool:
    flags = os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(name, flags, 0o600, dir_fd=directory)
    with os.fdopen(fd, "rb") as log:
        info = _check_file(fd)
        previous = log.read(_MAX_LOG_BYTES + 1)
        if len(previous) > _MAX_LOG_BYTES:
            return False
        pending = f".{name}.pending"
        previous = _recover(directory, pending, fd, previous)
        if not (previous.startswith(entry) or b"\n" + entry in previous):
            if previous.startswith(marker) or b"\n" + marker in previous:
                raise ValueError("Conflicting daily entry")
            if previous and not previous.endswith(b"\n"):
                entry = b"\n" + entry
            if len(previous) + len(entry) > _MAX_LOG_BYTES:
                return False
            before = _check_file(fd)
            if before.st_size != len(previous):
                raise ValueError("Daily log changed before append")
            # Publish the recovery entry atomically. Append to the log in
            # place so replacing a stale snapshot cannot erase external edits.
            atomic_write_text(
                Path(pending),
                f"{before.st_ino} {before.st_size}\n" + entry.decode("utf-8"),
                dir_fd=directory,
            )
            try:
                _write_all(fd, entry)
            except BaseException:
                if os.fstat(fd).st_size == len(previous):
                    os.unlink(pending, dir_fd=directory)
                raise
            os.fsync(fd)
            os.unlink(pending, dir_fd=directory)
        else:
            os.fsync(fd)
        os.fsync(directory)
        if not os.path.samestat(
            info, os.stat(name, dir_fd=directory, follow_symlinks=False)
        ):
            raise OSError("Daily log replaced")
        return True


def _memory_directory(root: Path, stack: ExitStack) -> int:
    import fcntl  # POSIX only; importing this tool must work on other hosts.

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    fd = os.open(root, flags)
    stack.callback(os.close, fd)
    for component in (".openhands", "memory"):
        try:
            os.mkdir(component, 0o700, dir_fd=fd)
        except FileExistsError:
            pass
        os.fsync(fd)
        fd = os.open(component, flags, dir_fd=fd)
        stack.callback(os.close, fd)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd
