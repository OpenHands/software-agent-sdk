import gzip
import hashlib
import json
import os
import zlib
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Annotated, Any, Literal, Protocol

from filelock import FileLock
from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt

from openhands.sdk.observability.trajectory_journal import (
    SCHEMA_VERSION,
    Journal,
    Record,
    boundary_evidence,
    digest,
    encode,
    model_input,
)
from openhands.sdk.utils.files import atomic_write_text


Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class ObjectRef(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    key: str
    generation: str | None = None
    sha256: Hash
    size: NonNegativeInt


class Segment(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    first: PositiveInt
    last: PositiveInt
    object: ObjectRef
    content_sha256: Hash | None = None


class Seal(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[1] = SCHEMA_VERSION
    capture: Literal["shadow"] = "shadow"
    conversation_id: str
    through: NonNegativeInt
    segments: list[Segment]
    runs: dict[str, str]
    prefix_sha256: Hash | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


@dataclass(frozen=True)
class Head:
    revision: str
    data: bytes


class ObjectStore(Protocol):
    def put(self, key: str, data: bytes) -> ObjectRef: ...
    def get(self, ref: ObjectRef) -> bytes: ...
    def head(self, key: str) -> Head | None: ...
    def advance(self, key: str, previous: Head | None, data: bytes) -> None: ...


class ArchiveGap(ValueError):
    pass


class ObjectUnavailable(ArchiveGap):
    pass


def verified_bytes(store: ObjectStore, ref: ObjectRef) -> bytes:
    try:
        data = store.get(ref)
    except (OSError, ValueError) as exc:
        error = ObjectUnavailable if isinstance(exc, OSError) else ArchiveGap
        raise error(
            f"Unavailable object {ref.key} generation {ref.generation}"
        ) from exc
    if len(data) != ref.size or digest(data) != ref.sha256:
        raise ArchiveGap(f"Checksum mismatch for {ref.key} generation {ref.generation}")
    return data


def _persist(store: ObjectStore, key: str, data: bytes) -> ObjectRef:
    ref = store.put(key, data)
    if (
        ref.key != key
        or digest(data) != ref.sha256
        or verified_bytes(store, ref) != data
    ):
        raise ArchiveGap(f"Conflicting object {key}")
    return ref


def seal_journal(
    journal: Journal, store: ObjectStore, *, records_per_segment: int = 128
) -> ObjectRef:
    prefix = f"shadow/v{SCHEMA_VERSION}/{journal.conversation_id}"
    head_key = f"{prefix}/head.json"
    marker_key = f"{prefix}/published.json"
    current = store.head(head_key)
    marker = store.head(marker_key)
    if current is None and marker is not None:
        raise ArchiveGap("Previously acknowledged archive head is missing")
    previous = (
        read_seal(store, ObjectRef.model_validate_json(current.data))
        if current
        else None
    )
    if previous is not None and previous.conversation_id != journal.conversation_id:
        raise ArchiveGap("Archive head belongs to another conversation")
    segments = []
    with TemporaryDirectory() as directory:
        seal, staged = _stage_segments(
            journal, Path(directory), records_per_segment, previous
        )
        for first, last, path, content_sha256 in staged:
            data = path.read_bytes()
            name = f"{first:012d}-{last:012d}-{digest(data)}.jsonl.gz"
            key = f"{prefix}/segments/{name}"
            if previous is not None and first <= previous.through:
                old = previous.segments[len(segments)]
                ref = _recover_segment(store, old, key, data, content_sha256)
            else:
                ref = _persist(store, key, data)
            segments.append(
                Segment(
                    first=first, last=last, object=ref, content_sha256=content_sha256
                )
            )
    seal = seal.model_copy(update={"segments": segments})
    for _ in read_segments(store, seal):
        pass
    data = encode(seal.model_dump())
    key = f"{prefix}/seals/{seal.through:012d}-{digest(data)}.json"
    ref = _persist(store, key, data)
    pointer = encode(ref.model_dump())
    if current is None and store.head(marker_key) is not None:
        raise ArchiveGap("Archive initialization raced with an acknowledged publish")
    if current is None or current.data != pointer:
        store.advance(head_key, current, pointer)
    if marker is None:
        _persist(
            store, marker_key, encode({"conversation_id": journal.conversation_id})
        )
    return ref


def _recover_segment(
    store: ObjectStore, old: Segment, key: str, data: bytes, content_sha256: str
) -> ObjectRef:
    if old.content_sha256 is not None and old.content_sha256 != content_sha256:
        raise ArchiveGap(f"Spool disagrees with acknowledged segment {old.object.key}")
    try:
        archived = verified_bytes(store, old.object)
    except ArchiveGap:
        identical = len(data) == old.object.size and digest(data) == old.object.sha256
        if old.content_sha256 is None and not identical:
            raise ArchiveGap(
                f"Cannot verify unavailable segment {old.object.key}"
            ) from None
        return _persist(store, old.object.key if identical else key, data)
    if digest(_decompress(archived, old)) != content_sha256:
        raise ArchiveGap(f"Spool disagrees with acknowledged segment {old.object.key}")
    return old.object


def _decompress(data: bytes, segment: Segment) -> bytes:
    try:
        contents = gzip.decompress(data)
    except (OSError, EOFError, zlib.error) as exc:
        raise ArchiveGap(f"Unreadable segment {segment.object.key}") from exc
    if (
        segment.content_sha256 is not None
        and digest(contents) != segment.content_sha256
    ):
        raise ArchiveGap(f"Uncompressed checksum differs for {segment.object.key}")
    return contents


def _stage_segments(
    journal: Journal, directory: Path, records_per_segment: int, previous: Seal | None
) -> tuple[Seal, list[tuple[int, int, Path, str]]]:
    staged = []
    runs: dict[str, str] = {}
    lines: list[bytes] = []
    size = 0
    first = sequence = 1
    prior_ranges = iter(previous.segments if previous else ())
    prior = next(prior_ranges, None)

    def stage() -> None:
        path = directory / str(first)
        with (
            path.open("wb") as file,
            gzip.GzipFile(filename="", fileobj=file, mode="wb", mtime=0) as compressed,
        ):
            checksum = hashlib.sha256()
            for line in lines:
                checksum.update(line)
                compressed.write(line)
        staged.append((first, sequence - 1, path, checksum.hexdigest()))
        lines.clear()

    with journal.read() as (head, records):
        if previous is not None and head < previous.through:
            raise ArchiveGap("Spool ends before the acknowledged watermark")
        seal = Seal(
            conversation_id=journal.conversation_id, through=head, segments=[], runs={}
        )
        for record, payloads in records:
            _check_record(record, seal, sequence)
            if record.run_id is not None and record.kind in {"run_start", "run_end"}:
                runs[record.run_id] = record.data.get("status", "unfinished")
            line = encode({"record": record.model_dump(), "payloads": payloads}) + b"\n"
            if (
                prior is None
                and lines
                and (
                    len(lines) >= records_per_segment or size + len(line) > 8 * 1024**2
                )
            ):
                stage()
                first, size = sequence, 0
            lines.append(line)
            size += len(line)
            sequence += 1
            if prior is not None and sequence == prior.last + 1:
                if prior.first != first or prior.last < first:
                    raise ArchiveGap("Invalid prior seal range")
                stage()
                prior = next(prior_ranges, None)
                first, size = sequence, 0
        if lines:
            stage()
    if sequence != seal.through + 1 or prior is not None:
        raise ArchiveGap(f"Missing journal sequence {sequence}")
    return seal.model_copy(update={"runs": runs}), staged


def _check_record(record: Record, seal: Seal, sequence: int) -> None:
    if (
        record.conversation_id != seal.conversation_id
        or record.schema_version != SCHEMA_VERSION
    ):
        raise ArchiveGap(f"Unexpected journal identity at sequence {sequence}")
    if record.sequence != sequence:
        raise ArchiveGap(f"Expected sequence {sequence}, found {record.sequence}")


def _check_ranges(seal: Seal) -> None:
    sequence = 1
    for segment in seal.segments:
        if (
            segment.first != sequence
            or not segment.first <= segment.last <= seal.through
        ):
            raise ArchiveGap(f"Invalid segment coverage at sequence {sequence}")
        sequence = segment.last + 1
    if sequence != seal.through + 1:
        raise ArchiveGap(f"Missing segment at sequence {sequence}")


def read_seal(store: ObjectStore, ref: ObjectRef) -> Seal:
    seal = Seal.model_validate_json(verified_bytes(store, ref))
    _check_ranges(seal)
    return seal


@dataclass(frozen=True)
class DecodedRecord:
    record: Record
    payloads: tuple[Any, ...]

    def model_input(self) -> dict[str, Any]:
        if self.record.kind != "attempt_start":
            raise ValueError("Expected a model attempt start")
        return model_input(self.record.data, self.payloads)


def read_segments(store: ObjectStore, seal: Seal) -> Iterator[DecodedRecord]:
    _check_ranges(seal)
    known_payloads: dict[str, Any] = {}
    runs: dict[str, str] = {}
    sequence = 1
    for segment in seal.segments:
        data = verified_bytes(store, segment.object)
        try:
            for line in _decompress(data, segment).splitlines():
                if sequence > segment.last:
                    raise ArchiveGap(f"Unexpected record past sequence {segment.last}")
                row = json.loads(line)
                record = Record.model_validate(row["record"])
                _check_record(record, seal, sequence)
                if record.run_id is not None and record.kind in {
                    "run_start",
                    "run_end",
                }:
                    runs[record.run_id] = record.data.get("status", "unfinished")
                for key, payload in row["payloads"].items():
                    if digest(encode(payload)) != key:
                        raise ArchiveGap(
                            f"Invalid payload digest at sequence {sequence}"
                        )
                    known_payloads[key] = payload
                payloads = tuple(
                    known_payloads[ref] for ref in record.data.get("payload_refs", [])
                )
                yield DecodedRecord(record, payloads)
                sequence += 1
        except (OSError, KeyError, TypeError, ValueError) as exc:
            raise ArchiveGap(
                f"Unreadable segment {segment.object.key} at sequence {sequence}"
            ) from exc
        if sequence != segment.last + 1:
            raise ArchiveGap(f"Missing records at sequence {sequence}")
    if runs != seal.runs:
        raise ArchiveGap("Seal run outcomes differ from archived records")


@dataclass
class Coverage:
    through: int = 0
    runs: dict[str, str] = field(default_factory=dict)
    attempts: dict[str, str] = field(default_factory=dict)
    requests: dict[str, str] = field(default_factory=dict)
    actions: dict[str, list[str]] = field(default_factory=dict)
    model_responses: dict[str, str] = field(default_factory=dict)
    missing_links: set[str] = field(default_factory=set)
    events: dict[str, str] = field(default_factory=dict)
    inputs: dict[str, str] = field(default_factory=dict)
    input_events: dict[str, str] = field(default_factory=dict)
    evidence: dict[str, str] = field(default_factory=dict)
    utility_actions: set[str] = field(default_factory=set)
    executions: dict[str, str] = field(default_factory=dict)
    observed_gaps: list[str] = field(default_factory=list)
    provider_requests: list[str] | None = None


_NATIVE_OUTCOMES = {"AgentErrorEvent", "ObservationEvent", "UserRejectObservation"}
_TOOL_STATUSES = {"success", "error", "cancelled", "rejected"}


def _outcome_status(event: dict[str, Any]) -> str:
    if event["kind"] == "UserRejectObservation":
        return "rejected"
    if event["kind"] == "AgentErrorEvent" or event["observation"]["is_error"]:
        return "error"
    return "success"


def _matches_status(status: str, native_status: str) -> bool:
    return status == native_status or (status, native_status) == ("cancelled", "error")


@dataclass
class _ToolCoverage:
    report: Coverage
    owners: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    native: dict[str, tuple[str | None, str, str | None]] = field(default_factory=dict)
    outcomes: dict[str, tuple[str, str, str | None]] = field(default_factory=dict)
    results: dict[str, tuple[str, str, str | None]] = field(default_factory=dict)
    interrupted: set[tuple[str | None, str]] = field(default_factory=set)

    def event(
        self,
        event_id: str,
        event: dict[str, Any],
        action_id: str | None,
        run_id: str | None,
    ) -> None:
        if event["kind"] not in _NATIVE_OUTCOMES:
            return
        if event.get("action_id", action_id) != action_id:
            self.report.observed_gaps.append(f"native_outcome_action:{event_id}")
        self.native[event_id] = (action_id, _outcome_status(event), run_id)

    def start(self, action_id: str, execution_id: str, run_id: str | None) -> None:
        if execution_id in self.owners:
            self.report.observed_gaps.append(f"duplicate_execution:{execution_id}")
            return
        self.owners[execution_id] = (action_id, run_id)
        self.report.executions[execution_id] = "unfinished"

    def result(
        self, data: dict[str, Any], run_id: str | None, payload: dict[str, Any]
    ) -> None:
        action_id, event_id, status = (
            data["action_id"],
            data["event_id"],
            data["status"],
        )
        execution_id = data["execution_id"]
        if (
            payload.get("id") != event_id
            or payload.get("action_id", action_id) != action_id
            or payload.get("kind") not in _NATIVE_OUTCOMES
            or not _matches_status(status, _outcome_status(payload))
            or (execution_id is None and status == "success")
        ):
            self.report.observed_gaps.append(f"worker_outcome:{event_id}")
            return
        if execution_id is not None:
            if execution_id not in self.owners:
                self.report.missing_links.add(f"execution:{execution_id}")
                return
            if self.owners[execution_id] != (action_id, run_id):
                self.report.observed_gaps.append(f"execution_owner:{execution_id}")
                return
            self.report.executions[execution_id] = status
        if event_id in self.results:
            self.report.observed_gaps.append(f"duplicate_worker_outcome:{event_id}")
        self.results[event_id] = (action_id, status, run_id)

    def outcome(
        self, action_id: str, event_id: str, status: str, run_id: str | None
    ) -> None:
        native = self.native.get(event_id)
        if (
            event_id in self.outcomes
            or native is None
            or native[0] != action_id
            or native[2] != run_id
            or status not in _TOOL_STATUSES
            or not _matches_status(status, native[1])
        ):
            self.report.observed_gaps.append(f"canonical_outcome:{event_id}")
            return
        self.outcomes[event_id] = (action_id, status, run_id)

    def finish(self) -> None:
        for event_id, (action_id, status, run_id) in self.results.items():
            native = self.native.get(event_id)
            canonical = self.outcomes.get(event_id)
            if (
                native is not None
                and (
                    (native[0] is not None and native[0] != action_id)
                    or not _matches_status(status, native[1])
                )
            ) or (canonical is not None and canonical[:2] != (action_id, status)):
                self.report.observed_gaps.append(f"crossed_outcome:{event_id}")
                continue
            if canonical is None and (
                status == "cancelled" or (run_id, action_id) not in self.interrupted
            ):
                self.report.actions.setdefault(action_id, []).append(status)
        for event_id, (action_id, status, run_id) in self.outcomes.items():
            if status != "cancelled" and (run_id, action_id) in self.interrupted:
                self.report.observed_gaps.append(f"interrupted_outcome:{event_id}")
                continue
            self.report.actions.setdefault(action_id, []).append(status)
        for event_id, (action_id, status, _) in self.native.items():
            if status == "rejected" and event_id not in self.outcomes:
                if action_id is None:
                    self.report.missing_links.add(f"rejected_action:{event_id}")
                else:
                    self.report.actions.setdefault(action_id, []).append(status)


def coverage(
    records: Iterator[DecodedRecord], *, collect_provider_requests: bool = False
) -> Coverage:
    result = Coverage(provider_requests=[] if collect_provider_requests else None)
    tools = _ToolCoverage(result)
    for item in records:
        record, data = item.record, item.record.data
        result.through = record.sequence
        evidence = boundary_evidence(record.kind, record.run_id, data, item.payloads)
        if evidence is not None:
            key, checksum = evidence
            if key in result.evidence and result.evidence[key] != checksum:
                raise ArchiveGap(f"Conflicting evidence for {key}")
            result.evidence[key] = checksum
        match record.kind:
            case "capture_gap":
                result.observed_gaps.append(f"{data['kind']}:{data['error_type']}")
            case "run_start" | "run_end":
                if record.run_id is None:
                    raise ArchiveGap("Run record is missing a run ID")
                if record.kind == "run_end" and record.run_id not in result.runs:
                    result.missing_links.add(f"run_start:{record.run_id}")
                result.runs[record.run_id] = data.get("status", "unfinished")
            case "attempt_start":
                if result.provider_requests is not None:
                    request = model_input(data, item.payloads)
                    key = data["input_key"]
                    result.provider_requests.append(
                        digest(
                            encode(
                                [
                                    request.get("model"),
                                    key,
                                    request[key],
                                    request["tools"],
                                ]
                            )
                        )
                    )
                if data.get("unsupported_options"):
                    result.observed_gaps.append(
                        f"unsupported_options:{data['attempt_id']}"
                    )
                result.requests.setdefault(data["request_id"], "unfinished")
                result.attempts[data["attempt_id"]] = "unfinished"
            case "attempt_end":
                if data["attempt_id"] not in result.attempts:
                    result.missing_links.add(f"attempt:{data['attempt_id']}")
                if (
                    data["status"] == "completed"
                    and data["attempt_id"] not in result.model_responses
                ):
                    result.missing_links.add(f"response:{data['attempt_id']}")
                result.attempts[data["attempt_id"]] = data["status"]
            case "attempt_response":
                if data["attempt_id"] not in result.attempts:
                    result.missing_links.add(f"attempt:{data['attempt_id']}")
                result.model_responses[data["attempt_id"]] = data["readable_reasoning"]
            case "request_end":
                result.requests[data["request_id"]] = data["status"]
            case "event":
                event_id, kind = data["event_id"], data["event_kind"]
                (event,) = item.payloads
                if event["id"] != event_id or event["kind"] != kind:
                    raise ArchiveGap(f"Event envelope differs for {event_id}")
                if event_id in result.events:
                    result.observed_gaps.append(f"duplicate_event:{event_id}")
                parent = data["parent_id"]
                if parent and parent != "__root__" and parent not in result.events:
                    result.missing_links.add(f"parent:{parent}")
                result.events[event_id] = kind
                if kind == "MessageEvent" and (ref := data.get("ingress_ref")):
                    message = event["llm_message"]
                    if event["source"] != "user" or message["role"] != "user":
                        result.observed_gaps.append(f"ingress_not_user:{ref}")
                    checksum = digest(
                        encode({"role": message["role"], "content": message["content"]})
                    )
                    if ref in result.inputs:
                        result.observed_gaps.append(
                            f"duplicate_ingress_reference:{ref}"
                        )
                    else:
                        result.inputs[ref] = checksum
                        result.input_events[ref] = event_id
                action_id = data["action_id"]
                if action_id is not None and action_id not in result.actions:
                    result.missing_links.add(f"action:{action_id}")
                if kind == "ActionEvent":
                    result.actions.setdefault(event_id, [])
                    if event.get("tool_name") in {"think", "finish"}:
                        result.utility_actions.add(event_id)
                tools.event(event_id, event, action_id, record.run_id)
            case "tool_start" | "tool_result" | "tool_outcome":
                action_id = data["action_id"]
                if action_id not in result.actions:
                    result.missing_links.add(f"action:{action_id}")
                if record.kind == "tool_start":
                    tools.start(action_id, data["execution_id"], record.run_id)
                elif record.kind == "tool_outcome":
                    tools.outcome(
                        action_id, data["event_id"], data["status"], record.run_id
                    )
                else:
                    tools.result(data, record.run_id, item.payloads[0])
            case "tool_batch_interrupted":
                for action_id in data["pending_action_ids"]:
                    if action_id not in result.actions:
                        result.missing_links.add(f"action:{action_id}")
                    tools.interrupted.add((record.run_id, action_id))
            case "model_event":
                if data["attempt_id"] not in result.model_responses:
                    result.missing_links.add(f"response:{data['attempt_id']}")
    tools.finish()
    return result


def _check_key(key: str) -> None:
    path = PurePosixPath(key)
    if (
        not path.parts
        or path.is_absolute()
        or ".." in path.parts
        or any(char in key for char in "#*?[]\\")
    ):
        raise ValueError("Invalid archive object key")


def _sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class DirectoryStore:
    def __init__(self, root: Path) -> None:
        self.root = root

    def child_prefixes(self) -> Iterator[str]:
        if self.root.is_dir():
            yield from (path.name for path in self.root.iterdir() if path.is_dir())

    def put(self, key: str, data: bytes) -> ObjectRef:
        _check_key(key)
        dest = self.root / key
        dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=dest.parent) as file:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            try:
                os.link(file.name, dest)
            except FileExistsError:
                pass
        _sync_directory(dest.parent)
        return ObjectRef(key=key, sha256=digest(data), size=len(data))

    def get(self, ref: ObjectRef) -> bytes:
        _check_key(ref.key)
        if ref.generation is not None:
            raise ValueError("A directory archive has no object generations")
        return (self.root / ref.key).read_bytes()

    def head(self, key: str) -> Head | None:
        _check_key(key)
        try:
            data = (self.root / key).read_bytes()
        except FileNotFoundError:
            return None
        return Head(digest(data), data)

    def advance(self, key: str, previous: Head | None, data: bytes) -> None:
        _check_key(key)
        dest = self.root / key
        with FileLock(dest.with_suffix(".lock")):
            current = self.head(key)
            if current is not None and current.data == data:
                return
            if current != previous:
                raise OSError("Trajectory head changed during publish")
            atomic_write_text(dest, data.decode())
            _sync_directory(dest.parent)
