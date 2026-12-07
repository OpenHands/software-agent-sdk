import hashlib
import json
import os
import sqlite3
from collections.abc import Callable, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict


SCHEMA_VERSION = 1
Origin = Literal["interactive", "automation", "evaluation", "unknown"]


def encode(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode()


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: int
    sequence: int
    conversation_id: str
    run_id: str | None
    kind: str
    recorded_at: str
    data: dict[str, Any]


@dataclass(frozen=True)
class JournalEntry:
    record_id: str
    run_id: str | None
    kind: str
    recorded_at: str
    data: bytes
    blobs: tuple[tuple[str, bytes], ...]

    @classmethod
    def prepare(
        cls,
        kind: str,
        data: dict[str, Any],
        *,
        run_id: str | None = None,
        record_id: str | None = None,
        payloads: tuple[Any, ...] = (),
    ) -> "JournalEntry":
        blobs = tuple((digest(body), body) for body in map(encode, payloads))
        if blobs:
            data = {**data, "payload_refs": [key for key, _ in blobs]}
        return cls(
            record_id if record_id is not None else uuid4().hex,
            run_id,
            kind,
            datetime.now(UTC).isoformat(),
            encode(data),
            blobs,
        )

    @property
    def size(self) -> int:
        return len(self.data) + sum(len(body) for _, body in self.blobs)


class Journal:
    def __init__(self, root: Path, conversation_id: str) -> None:
        self.conversation_id = conversation_id
        if not conversation_id or Path(conversation_id).name != conversation_id:
            raise ValueError("Invalid journal conversation ID")
        if conversation_id == "..":
            raise ValueError("Invalid journal conversation ID")
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path = root / f"{conversation_id}.sqlite3"
        self._pid = os.getpid()
        os.close(os.open(self.path, os.O_CREAT | os.O_RDWR, 0o600))
        self._identity = self._file_identity()
        self._uri = f"{self.path.absolute().as_uri()}?mode=rw"
        with self._connect() as db:
            db.execute("PRAGMA journal_mode = WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS records (
                    sequence INTEGER PRIMARY KEY,
                    record_id TEXT UNIQUE NOT NULL,
                    body BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS payloads (
                    hash TEXT PRIMARY KEY,
                    body BLOB NOT NULL,
                    first_sequence INTEGER NOT NULL
                );
            """)

    @contextmanager
    def _connect(self, *, timeout: float = 1.0) -> Iterator[sqlite3.Connection]:
        self._check_file()
        with closing(sqlite3.connect(self._uri, uri=True, timeout=timeout)) as db, db:
            db.execute("PRAGMA synchronous = FULL")
            yield db

    def _file_identity(self) -> tuple[int, int]:
        stat = self.path.stat()
        return stat.st_dev, stat.st_ino

    def _check_file(self) -> None:
        if self._file_identity() != self._identity:
            raise ValueError("Trajectory journal file was replaced")

    def _check_process(self) -> None:
        if self._pid != os.getpid():
            raise RuntimeError("Trajectory journal writer belongs to another process")

    def append(
        self,
        kind: str,
        data: dict[str, Any],
        *,
        run_id: str | None = None,
        record_id: str | None = None,
        payloads: tuple[Any, ...] = (),
    ) -> int:
        entry = JournalEntry.prepare(
            kind, data, run_id=run_id, record_id=record_id, payloads=payloads
        )
        with self.batch_writer() as write:
            return write((entry,))[0]

    @contextmanager
    def batch_writer(
        self, *, timeout: float = 1.0
    ) -> Iterator[Callable[[Sequence[JournalEntry]], list[int]]]:
        self._check_process()
        with self._connect(timeout=timeout) as db:
            yield lambda entries: self._write_batch(db, entries)

    def _write_batch(
        self, db: sqlite3.Connection, entries: Sequence[JournalEntry]
    ) -> list[int]:
        self._check_process()
        self._check_file()
        with db:
            sequences = self._insert_batch(db, entries)
        self._check_file()
        return sequences

    def _insert_batch(
        self, db: sqlite3.Connection, entries: Sequence[JournalEntry]
    ) -> list[int]:
        db.execute("BEGIN IMMEDIATE")
        sequence = db.execute(
            "SELECT COALESCE(MAX(sequence), 0) FROM records"
        ).fetchone()[0]
        sequences = []
        for entry in entries:
            existing = self._existing_sequence(db, entry)
            if existing is not None:
                sequences.append(existing)
                continue
            sequence += 1
            self._insert_record(db, sequence, entry)
            sequences.append(sequence)
        return sequences

    @staticmethod
    def _existing_sequence(db: sqlite3.Connection, entry: JournalEntry) -> int | None:
        existing = db.execute(
            "SELECT body FROM records WHERE record_id = ?", (entry.record_id,)
        ).fetchone()
        if existing:
            record = Record.model_validate_json(existing[0])
            if (record.kind, record.data) != (entry.kind, json.loads(entry.data)):
                raise ValueError("Conflicting journal record")
            return record.sequence
        return None

    def _insert_record(
        self, db: sqlite3.Connection, sequence: int, entry: JournalEntry
    ) -> None:
        record = Record(
            schema_version=SCHEMA_VERSION,
            sequence=sequence,
            conversation_id=self.conversation_id,
            run_id=entry.run_id,
            kind=entry.kind,
            recorded_at=entry.recorded_at,
            data=json.loads(entry.data),
        )
        db.execute(
            "INSERT INTO records VALUES (?, ?, ?)",
            (sequence, entry.record_id, encode(record.model_dump())),
        )
        db.executemany(
            "INSERT OR IGNORE INTO payloads VALUES (?, ?, ?)",
            ((key, blob, sequence) for key, blob in entry.blobs),
        )

    @contextmanager
    def read(self) -> Iterator[tuple[int, Iterator[tuple[Record, dict[str, Any]]]]]:
        with self._connect() as db:
            db.execute("BEGIN")
            head = db.execute(
                "SELECT COALESCE(MAX(sequence), 0) FROM records"
            ).fetchone()[0]
            rows = db.execute("SELECT body FROM records ORDER BY sequence")
            blobs = iter(
                db.execute(
                    "SELECT hash, body, first_sequence FROM payloads"
                    " ORDER BY first_sequence, hash"
                )
            )

            def items() -> Iterator[tuple[Record, dict[str, Any]]]:
                blob = next(blobs, None)
                for (body,) in rows:
                    record = Record.model_validate_json(body)
                    payloads = {}
                    while blob and blob[2] == record.sequence:
                        key, raw, _ = blob
                        if digest(raw) != key:
                            raise ValueError("Corrupt journal payload")
                        payloads[key] = json.loads(raw)
                        blob = next(blobs, None)
                    yield record, payloads

            yield head, items()


def model_input(data: dict[str, Any], payloads: tuple[Any, ...]) -> dict[str, Any]:
    if data["adapter"] == "critic":
        (input_value,) = payloads
        return {**data["parameters"], "input": input_value}
    tools, *inputs = payloads
    count = data["input_count"]
    if count is not None and len(inputs) != count:
        raise ValueError("Missing ordered model input")
    return {
        **data["parameters"],
        "tools": tools,
        data["input_key"]: data["input_value"] if count is None else inputs,
    }


def boundary_evidence(
    kind: str, run_id: str | None, data: dict[str, Any], payloads: tuple[Any, ...]
) -> tuple[str, str] | None:
    values = {key: value for key, value in data.items() if key != "payload_refs"}
    match kind:
        case "run_start" | "run_end":
            key = run_id
        case "input_dispatch":
            key = f"{run_id}:{data['event_id']}"
        case "operation_start" | "operation_end":
            key = data["operation_id"]
            values = {**values, "run_id": run_id}
        case "attempt_start":
            key = data["attempt_id"]
            values = {
                "run_id": run_id,
                "request_id": data["request_id"],
                "attempt": data.get("attempt", 1),
                "adapter": data["adapter"],
                "input": model_input(data, payloads),
                "unsupported_options": data.get("unsupported_options", []),
            }
            values.update(
                (name, data[name])
                for name in ("operation_id", "operation", "purpose")
                if name in data
            )
        case "attempt_response":
            key = data["attempt_id"]
            values = (
                {
                    "response": payloads[0],
                    "raw_terminal_cost": data["raw_terminal_cost"],
                }
                if "raw_terminal_cost" in data
                else payloads[0]
            )
        case "attempt_end" | "attempt_transport" | "stream_limit":
            key = data["attempt_id"]
        case "attempt_usage":
            key = f"{data['attempt_id']}:{data['scope']}"
        case "stream_fragment":
            key = f"{data['attempt_id']}:{data['index']}"
            values = payloads[0]
        case "request_end":
            key = data["request_id"]
        case (
            "event"
            | "model_event"
            | "tool_result"
            | "tool_late_result"
            | "tool_outcome"
        ):
            key = data["event_id"]
            if kind == "event":
                values = (
                    {
                        "event": payloads[0],
                        "action_id": data.get("action_id"),
                        "run_id": run_id,
                        "tool_outcome": data["tool_outcome"],
                    }
                    if "tool_outcome" in data
                    else payloads[0]
                )
            elif kind in {"tool_result", "tool_late_result"}:
                values = {**values, "value": payloads[0]}
        case "tool_start":
            key = data["execution_id"]
        case "tool_batch_interrupted":
            key = data["interrupt_id"]
        case "child_operation":
            key = data["operation_id"]
        case "child_operation_end":
            key = data["child_operation_id"]
        case "capture_gap":
            key = data["gap_id"]
        case _:
            return None
    if "child_operation_id" in data:
        values = {
            "child_conversation_id": data["child_conversation_id"],
            "child_operation_id": data["child_operation_id"],
            "value": values,
        }
    return f"{kind}:{key}", digest(encode(values))
