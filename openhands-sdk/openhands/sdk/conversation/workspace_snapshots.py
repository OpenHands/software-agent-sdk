"""Per-turn snapshots of a conversation's workspace, kept next to its events.

A user turn starts with the user's message and ends with the next one. Its
first checkpoint (``start``) is taken before the agent's first step of the
turn, so before any tool (file editor, shell, ACP harness) can change the
workspace; the turn is sealed (``end``) when the run that worked on it ends,
or before the step that answers the next message. A later run of the same
turn (resume, confirmation) seals it again; the last ``end`` is the turn's.

Storage lives in ``<persistence_dir>/workspace_snapshots/``:

- ``objects/<aa>/<sha256>``: file contents and directory trees, by the sha256
  of their bytes. A tree is canonical JSON listing ``[name, "f", sha256, size,
  mode]`` and ``[name, "d", tree_sha256]`` entries sorted by name.
- ``manifests/<aa>/<sha256>.json``: one per checkpoint (turn, boundary, the
  root tree of each snapshot root, the repositories found, what was left out
  and whether the capture is complete), named by the sha256 of its bytes.
- ``journal.jsonl``: append-only records of turns, checkpoints, reopened and
  interrupted turns, in order (``seq``). ``read_turns`` folds it per turn.

The scope and exclusions follow the workspace archive: symlinks and
non-regular files are skipped, ``.git`` is never copied (its ``HEAD`` is
recorded instead), and the archive's default heavy directories are left out.
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
import time
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from openhands.sdk.logger import get_logger


logger = get_logger(__name__)

ENABLE_ENV = "OPENHANDS_WORKSPACE_SNAPSHOTS"
ROOTS_ENV = "OPENHANDS_WORKSPACE_SNAPSHOT_ROOTS"
MAX_BYTES_ENV = "OPENHANDS_WORKSPACE_SNAPSHOTS_MAX_BYTES"
STORE_DIR = "workspace_snapshots"
SCHEMA_VERSION = 1

EXCLUDED_DIR_NAMES = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "venv",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        "dist",
        "build",
        ".next",
        "target",
        "lost+found",
    }
)
EXCLUDED_FILE_SUFFIXES = (".pyc",)
MAX_FILE_BYTES = 100 << 20
DEFAULT_MAX_STORE_BYTES = 1 << 30
_MAX_LISTED = 200
# A cached digest is trusted only for files last modified well before the
# capture that hashed them: a write in the same timestamp tick as the hash
# would otherwise leave size and mtime unchanged.
_RACY_NS = 2_000_000_000
_READ_CHUNK = 1 << 20
_NOFOLLOW = os.O_NOFOLLOW if os.name == "posix" else 0
# Identifies this process in activity windows, so a reader can tell a live
# window of a neighbour from one a dead process left open.
_BOOT_ID = uuid.uuid4().hex


class _BudgetExceeded(Exception):
    pass


class _ChangedWhileReading(Exception):
    pass


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _sharded(base: Path, digest: str, suffix: str = "") -> Path:
    return base / digest[:2] / f"{digest}{suffix}"


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


class _Store:
    def __init__(self, path: Path, max_bytes: int) -> None:
        self.path = path
        self.objects = path / "objects"
        self.manifests = path / "manifests"
        self.journal = path / "journal.jsonl"
        self._tmp = path / "tmp"
        for directory in (self.objects, self.manifests, self._tmp):
            directory.mkdir(parents=True, exist_ok=True)
        for leftover in self._tmp.iterdir():
            leftover.unlink(missing_ok=True)
        self._end_torn_line()
        self.max_bytes = max_bytes
        self.object_bytes = sum(
            entry.stat().st_size for entry in self.objects.rglob("*") if entry.is_file()
        )

    def _end_torn_line(self) -> None:
        """Close a line a crash left unfinished, so the next record is whole."""
        try:
            with self.journal.open("rb") as journal:
                journal.seek(-1, os.SEEK_END)
                torn = journal.read(1) != b"\n"
        except (FileNotFoundError, OSError):
            return
        if torn:
            with self.journal.open("ab") as journal:
                journal.write(b"\n")

    def _commit(self, tmp: Path, target: Path) -> None:
        target.parent.mkdir(exist_ok=True)
        os.replace(tmp, target)

    def _write(self, target: Path, data: bytes) -> None:
        tmp = self._tmp / uuid.uuid4().hex
        tmp.write_bytes(data)
        self._commit(tmp, target)

    def put_tree(self, data: bytes) -> str:
        digest = hashlib.sha256(data).hexdigest()
        target = _sharded(self.objects, digest)
        if not target.exists():
            self._write(target, data)
            self.object_bytes += len(data)
        return digest

    def put_manifest(self, manifest: dict[str, Any]) -> str:
        data = _canonical(manifest)
        digest = hashlib.sha256(data).hexdigest()
        self._write(_sharded(self.manifests, digest, ".json"), data)
        return digest

    def _reserve(self, size: int) -> None:
        """Count a new file's bytes; trees are always written, files stop at
        the budget so a capture can never fill the workspace volume."""
        if self.object_bytes + size > self.max_bytes:
            raise _BudgetExceeded
        self.object_bytes += size

    def put_file(self, path: str, before: os.stat_result) -> str:
        """Copy a regular file in; its sha256. Raises if it changes meanwhile."""
        fd = os.open(path, os.O_RDONLY | _NOFOLLOW)
        with os.fdopen(fd, "rb") as source:
            if os.fstat(source.fileno()).st_ino != before.st_ino:
                raise _ChangedWhileReading
            digest = hashlib.sha256()
            tmp = self._tmp / uuid.uuid4().hex
            size = 0
            try:
                with tmp.open("wb") as out:
                    while chunk := source.read(_READ_CHUNK):
                        digest.update(chunk)
                        out.write(chunk)
                        size += len(chunk)
                after = os.fstat(source.fileno())
                if size != before.st_size or (after.st_size, after.st_mtime_ns) != (
                    before.st_size,
                    before.st_mtime_ns,
                ):
                    raise _ChangedWhileReading
                target = _sharded(self.objects, digest.hexdigest())
                if not target.exists():
                    self._reserve(size)
                    self._commit(tmp, target)
            finally:
                tmp.unlink(missing_ok=True)
        return digest.hexdigest()

    def append(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n"
        fd = os.open(self.journal, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)


def _read_journal(path: Path) -> list[dict[str, Any]]:
    """Records in order; a torn last line (a crash mid-append) is dropped."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return []
    records = []
    for line in text.splitlines():
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


@dataclass
class _Cached:
    key: tuple[int, int, int, int]
    digest: str
    hashed_at_ns: int


def _stat_key(st: os.stat_result) -> tuple[int, int, int, int]:
    return (st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_ino)


def _git_head(repo: Path) -> dict[str, str | None]:
    """HEAD of a repository without reading its config (it can hold tokens)."""
    git_dir = repo / ".git"
    if not git_dir.is_dir():
        return {"head": None, "ref": None}
    try:
        head = (git_dir / "HEAD").read_text().strip()
    except OSError:
        return {"head": None, "ref": None}
    if not head.startswith("ref:"):
        return {"head": head or None, "ref": None}
    ref = head.split(":", 1)[1].strip()
    try:
        return {"head": (git_dir / ref).read_text().strip(), "ref": ref}
    except OSError:
        pass
    try:
        for line in (git_dir / "packed-refs").read_text().splitlines():
            sha, _, name = line.partition(" ")
            if name == ref:
                return {"head": sha, "ref": ref}
    except OSError:
        pass
    return {"head": None, "ref": ref}


@dataclass
class _RootCapture:
    root: Path
    skip: frozenset[Path]
    store: _Store
    cache: dict[str, _Cached]
    started_ns: int
    file_count: int = 0
    total_bytes: int = 0
    skipped_symlinks: int = 0
    excluded_dirs: list[str] = field(default_factory=list)
    omitted: list[str] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)
    repositories: list[dict[str, str | None]] = field(default_factory=list)

    def _file(self, path: str, rel: str, st: os.stat_result) -> str | None:
        cached = self.cache.get(path)
        if (
            cached is not None
            and cached.key == _stat_key(st)
            and st.st_mtime_ns < cached.hashed_at_ns - _RACY_NS
        ):
            return cached.digest
        if st.st_size > MAX_FILE_BYTES:
            self.omitted.append(rel)
            return None
        for attempt in range(2):
            try:
                digest = self.store.put_file(path, st)
            except _ChangedWhileReading:
                if attempt == 0:
                    try:
                        st = os.stat(path, follow_symlinks=False)
                    except OSError as error:
                        self.errors.append({"path": rel, "error": type(error).__name__})
                        return None
                    continue
                self.errors.append({"path": rel, "error": "changed_while_reading"})
                return None
            except _BudgetExceeded:
                self.errors.append({"path": rel, "error": "store_budget_exceeded"})
                return None
            except OSError as error:
                self.errors.append({"path": rel, "error": type(error).__name__})
                return None
            self.cache[path] = _Cached(_stat_key(st), digest, self.started_ns)
            return digest
        return None

    def tree(self, directory: Path, rel: str) -> str:
        try:
            with os.scandir(directory) as listing:
                entries = sorted(listing, key=lambda entry: entry.name)
        except OSError as error:
            self.errors.append({"path": rel or ".", "error": type(error).__name__})
            entries = []
        if any(entry.name == ".git" for entry in entries):
            self.repositories.append({"path": rel or ".", **_git_head(directory)})
        items: list[list[Any]] = []
        for entry in entries:
            child = f"{rel}/{entry.name}" if rel else entry.name
            try:
                if entry.is_symlink():
                    self.skipped_symlinks += 1
                elif entry.is_dir(follow_symlinks=False):
                    if (
                        entry.name in EXCLUDED_DIR_NAMES
                        or Path(entry.path) in self.skip
                    ):
                        self.excluded_dirs.append(child)
                    else:
                        items.append(
                            [entry.name, "d", self.tree(Path(entry.path), child)]
                        )
                elif entry.is_file(follow_symlinks=False):
                    if entry.name == ".git" or entry.name.endswith(
                        EXCLUDED_FILE_SUFFIXES
                    ):
                        continue
                    st = entry.stat(follow_symlinks=False)
                    digest = self._file(entry.path, child, st)
                    if digest is not None:
                        items.append(
                            [
                                entry.name,
                                "f",
                                digest,
                                st.st_size,
                                stat.S_IMODE(st.st_mode),
                            ]
                        )
                        self.file_count += 1
                        self.total_bytes += st.st_size
            except OSError as error:
                self.errors.append({"path": child, "error": type(error).__name__})
        return self.store.put_tree(_canonical({"entries": items}))

    def run(self) -> dict[str, Any]:
        if not self.root.is_dir():
            return {"path": str(self.root), "tree": None, "complete": True}
        tree = self.tree(self.root, "")
        return {
            "path": str(self.root),
            "tree": tree,
            "file_count": self.file_count,
            "bytes": self.total_bytes,
            "repositories": self.repositories,
            "excluded_dir_count": len(self.excluded_dirs),
            "excluded_dirs": self.excluded_dirs[:_MAX_LISTED],
            "skipped_symlinks": self.skipped_symlinks,
            "omitted_large_files": self.omitted[:_MAX_LISTED],
            "errors": self.errors[:_MAX_LISTED],
            "complete": not self.omitted and not self.errors,
        }


def _contains(a: str, b: str) -> bool:
    return a == b or b.startswith(a.rstrip("/") + "/")


def _roots_overlap(mine: Iterable[str], theirs: Iterable[str]) -> bool:
    theirs = list(theirs)
    return any(_contains(a, b) or _contains(b, a) for a in mine for b in theirs)


def _windows(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Activity windows of one journal: when a turn could change the workspace."""
    windows: list[dict[str, Any]] = []
    open_window: dict[str, Any] | None = None
    for record in records:
        kind = record.get("kind")
        opens = kind == "reopen" or (
            kind == "checkpoint" and record.get("boundary") == "start"
        )
        closes = kind == "interrupted" or (
            kind == "checkpoint" and record.get("boundary") == "end"
        )
        if opens and open_window is None:
            open_window = {
                "turn_id": record.get("turn_id"),
                "roots": record.get("roots", []),
                "opened_ns": record.get("t", 0),
                "closed_ns": None,
                "boot_id": record.get("boot_id"),
            }
            windows.append(open_window)
        elif closes and open_window is not None:
            open_window["closed_ns"] = record.get("t", 0)
            open_window = None
    return windows


def read_turns(store_dir: Path) -> list[dict[str, Any]]:
    """The turns of a store, in order, with their boundary manifests and flags.

    ``complete`` holds when the turn has a start and an end checkpoint, every
    checkpoint captured its whole scope, and no process ended while the turn
    could still change the workspace.
    """
    turns: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for record in _read_journal(Path(store_dir) / "journal.jsonl"):
        turn_id = record.get("turn_id") or ""
        if turn_id not in turns:
            turns[turn_id] = {
                "turn_id": turn_id,
                "turn_index": record.get("turn_index", 0),
                "start": None,
                "end": None,
                "checkpoints": [],
                "interrupted": False,
                "open": False,
                "concurrent": [],
            }
            order.append(turn_id)
        turn = turns[turn_id]
        kind = record.get("kind")
        if kind == "checkpoint":
            turn["checkpoints"].append(
                {
                    key: record.get(key)
                    for key in ("seq", "boundary", "manifest", "complete", "sealed_by")
                }
            )
            boundary = record.get("boundary")
            if boundary == "start":
                turn["start"] = record["manifest"]
                turn["open"] = True
            else:
                turn["end"] = record["manifest"]
                turn["open"] = False
            for peer in record.get("concurrent", []):
                if peer not in turn["concurrent"]:
                    turn["concurrent"].append(peer)
        elif kind == "reopen":
            turn["open"] = True
        elif kind == "interrupted":
            turn["interrupted"] = True
            turn["open"] = False
    result = []
    for turn_id in order:
        turn = turns[turn_id]
        turn["complete"] = (
            turn["start"] is not None
            and turn["end"] is not None
            and not turn["open"]
            and not turn["interrupted"]
            and all(checkpoint["complete"] for checkpoint in turn["checkpoints"])
        )
        result.append(turn)
    return result


def load_manifest(store_dir: Path, manifest: str) -> dict[str, Any]:
    data = _sharded(Path(store_dir) / "manifests", manifest, ".json").read_bytes()
    if hashlib.sha256(data).hexdigest() != manifest:
        raise ValueError(f"manifest {manifest} does not match its content")
    return json.loads(data)


def _object(store_dir: Path, digest: str) -> bytes:
    data = _sharded(Path(store_dir) / "objects", digest).read_bytes()
    if hashlib.sha256(data).hexdigest() != digest:
        raise ValueError(f"object {digest} does not match its content")
    return data


def restore_tree(store_dir: Path, manifest: str, dest: Path, root: int = 0) -> None:
    """Write the tree of snapshot root ``root`` of ``manifest`` into ``dest``."""
    tree = load_manifest(store_dir, manifest)["roots"][root]["tree"]
    dest.mkdir(parents=True, exist_ok=True)
    if tree is not None:
        _restore(Path(store_dir), tree, dest)


def _restore(store_dir: Path, tree: str, dest: Path) -> None:
    for entry in json.loads(_object(store_dir, tree))["entries"]:
        name = entry[0]
        if name in ("", ".", "..") or "/" in name:
            raise ValueError(f"unsafe name {name!r} in tree {tree}")
        target = dest / name
        if entry[1] == "d":
            target.mkdir()
            _restore(store_dir, entry[2], target)
        else:
            target.write_bytes(_object(store_dir, entry[2]))
            target.chmod(entry[4])


@dataclass
class _Turn:
    turn_id: str
    index: int
    has_start: bool = False


class WorkspaceSnapshots:
    """Checkpoints the workspace at user-turn boundaries for one conversation.

    The conversation calls ``note_user_message`` for each user message,
    ``before_step`` before every agent step (and direct tool execution) and
    ``after_run`` when a run ends. None of them raises: a failed capture is
    logged and recorded as an incomplete turn, never surfaced to the agent.
    """

    def __init__(
        self,
        store_dir: Path,
        roots: Sequence[Path],
        conversation_id: str,
        *,
        skip: Iterable[Path] = (),
        max_bytes: int = DEFAULT_MAX_STORE_BYTES,
    ) -> None:
        self._store = _Store(Path(store_dir), max_bytes)
        self._roots = [Path(root).resolve() for root in roots]
        self._root_names = [str(root) for root in self._roots]
        self._skip = frozenset(Path(path).resolve() for path in skip) | {
            self._store.path.resolve()
        }
        self._conversation_id = conversation_id
        self._lock = threading.Lock()
        self._cache: dict[str, _Cached] = {}
        self._failed = False
        records = _read_journal(self._store.journal)
        self._seq = max((record.get("seq", 0) for record in records), default=0)
        self._turn = _Turn("", 0)
        self._open: _Turn | None = None
        self._opened_ns = 0
        # A turn a previous process left open: it may have changed the
        # workspace after its last checkpoint, so it can no longer be complete.
        self._interrupted: _Turn | None = None
        self._interrupted_since_ns = 0
        opened = {
            window["turn_id"]: window["opened_ns"] for window in _windows(records)
        }
        for turn in read_turns(self._store.path):
            self._turn = _Turn(
                turn["turn_id"], turn["turn_index"], turn["start"] is not None
            )
            if turn["open"]:
                self._interrupted = self._turn
                self._interrupted_since_ns = opened.get(turn["turn_id"], 0)
                self._record("interrupted", self._turn)

    @classmethod
    def from_env(
        cls,
        persistence_dir: str | Path | None,
        working_dir: str | Path,
        conversation_id: str,
    ) -> WorkspaceSnapshots | None:
        """The snapshots of a conversation when ``OPENHANDS_WORKSPACE_SNAPSHOTS``
        is on and its state is persisted on local disk; otherwise None."""
        enabled = os.environ.get(ENABLE_ENV, "").lower() in ("1", "true")
        if not enabled or persistence_dir is None:
            return None
        roots = [Path(working_dir)] + [
            Path(path)
            for path in os.environ.get(ROOTS_ENV, "").split(os.pathsep)
            if path
        ]
        persistence = Path(persistence_dir)
        try:
            return cls(
                persistence / STORE_DIR,
                roots,
                conversation_id,
                skip=[persistence.parent],
                max_bytes=int(os.environ.get(MAX_BYTES_ENV) or DEFAULT_MAX_STORE_BYTES),
            )
        except (OSError, ValueError) as error:
            logger.warning(
                "Workspace snapshots are off for %s: %s", conversation_id, error
            )
            return None

    @property
    def store_dir(self) -> Path:
        return self._store.path

    def _record(self, kind: str, turn: _Turn, **fields: Any) -> None:
        self._seq += 1
        self._store.append(
            {
                "v": SCHEMA_VERSION,
                "seq": self._seq,
                "kind": kind,
                "time": _now_iso(),
                "t": time.time_ns(),
                "turn_id": turn.turn_id,
                "turn_index": turn.index,
                "roots": self._root_names,
                "boot_id": _BOOT_ID,
                **fields,
            }
        )

    def _guard(self, action: str, work: Any) -> None:
        if self._failed:
            return
        try:
            with self._lock:
                work()
        except Exception as error:
            self._failed = True
            logger.error(
                "Workspace snapshot %s failed for %s; snapshots stop here (%s)",
                action,
                self._conversation_id,
                error,
                exc_info=True,
            )

    def note_user_message(self, turn_id: str) -> None:
        def work() -> None:
            self._turn = _Turn(turn_id, self._turn.index + 1)
            self._record("turn", self._turn)

        self._guard("note_user_message", work)

    def needs_capture(self) -> bool:
        """Whether ``before_step`` has work to do (cheap; no I/O)."""
        return not self._failed and self._open is not self._turn

    def before_step(self) -> None:
        def work() -> None:
            current = self._turn
            if self._open is current:
                return
            stale: _Turn | None = None
            sealed_by, since_ns = "", 0
            if self._open is not None:
                stale, sealed_by, since_ns = self._open, "next_message", self._opened_ns
            elif self._interrupted is not None and self._interrupted is not current:
                stale, sealed_by = self._interrupted, "after_interruption"
                since_ns = self._interrupted_since_ns
            self._interrupted = None
            roots: list[dict[str, Any]] = []
            if stale is not None or not current.has_start:
                roots = self._capture()
            if stale is not None:
                self._checkpoint(stale, "end", roots, since_ns, sealed_by)
            if current.has_start:
                self._record("reopen", current)
                self._open, self._opened_ns = current, time.time_ns()
            else:
                self._checkpoint(current, "start", roots, time.time_ns())

        self._guard("before_step", work)

    def after_run(self) -> None:
        def work() -> None:
            if self._open is not None:
                roots = self._capture()
                self._checkpoint(self._open, "end", roots, self._opened_ns, "run_end")

        self._guard("after_run", work)

    def _capture(self) -> list[dict[str, Any]]:
        started_ns = time.time_ns()
        return [
            _RootCapture(root, self._skip, self._store, self._cache, started_ns).run()
            for root in self._roots
        ]

    def _checkpoint(
        self,
        turn: _Turn,
        boundary: str,
        roots: list[dict[str, Any]],
        opened_ns: int,
        sealed_by: str | None = None,
    ) -> None:
        now_ns = time.time_ns()
        concurrent = self._concurrent(opened_ns, now_ns)
        complete = all(root["complete"] for root in roots)
        manifest = self._store.put_manifest(
            {
                "schema_version": SCHEMA_VERSION,
                "conversation_id": self._conversation_id,
                "turn_id": turn.turn_id,
                "turn_index": turn.index,
                "boundary": boundary,
                "captured_at": _now_iso(),
                "roots": roots,
                "complete": complete,
                "concurrent": concurrent,
                "excludes": {
                    "dir_names": sorted(EXCLUDED_DIR_NAMES),
                    "file_suffixes": list(EXCLUDED_FILE_SUFFIXES),
                    "max_file_bytes": MAX_FILE_BYTES,
                },
            }
        )
        fields: dict[str, Any] = {
            "boundary": boundary,
            "manifest": manifest,
            "complete": complete,
            "concurrent": concurrent,
        }
        if sealed_by is not None:
            fields["sealed_by"] = sealed_by
        self._record("checkpoint", turn, **fields)
        if boundary == "start":
            turn.has_start = True
            self._open, self._opened_ns = turn, now_ns
        else:
            self._open = None

    def _concurrent(self, since_ns: int, until_ns: int) -> list[dict[str, Any]]:
        """Other conversations that could change these roots in the window."""
        conversations = self._store.path.parent.parent
        found = []
        for journal in sorted(conversations.glob(f"*/{STORE_DIR}/journal.jsonl")):
            peer = journal.parent.parent.name
            if peer == self._store.path.parent.name:
                continue
            for window in _windows(_read_journal(journal)):
                closed = window["closed_ns"]
                if window["opened_ns"] >= until_ns or (
                    closed is not None and closed <= since_ns
                ):
                    continue
                if not _roots_overlap(self._root_names, window["roots"]):
                    continue
                found.append(
                    {
                        "conversation": peer,
                        "turn_id": window["turn_id"],
                        "still_open": closed is None,
                        "same_process": window["boot_id"] == _BOOT_ID,
                    }
                )
        return found
