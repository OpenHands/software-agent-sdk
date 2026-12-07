import gzip
import hashlib
import json
import os
import zlib
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Annotated, Any, Literal, Protocol

from filelock import FileLock
from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt

from openhands.agent_server.persistence.trajectory_provider_census import (
    ProviderFingerprintVersion,
    provider_request_fingerprint,
)
from openhands.sdk.conversation.state import ConversationExecutionStatus
from openhands.sdk.llm.utils.provider_usage import (
    matches_responses_wire_id,
    observe_responses_usage,
)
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
class ProviderInterval:
    digest: Hash
    start: PositiveInt
    end: PositiveInt | None = None


@dataclass
class Coverage:
    through: int = 0
    runs: dict[str, str] = field(default_factory=dict)
    attempts: dict[str, str] = field(default_factory=dict)
    requests: dict[str, str] = field(default_factory=dict)
    actions: dict[str, list[str]] = field(default_factory=dict)
    model_responses: dict[str, str] = field(default_factory=dict)
    responses_stream_tokens_unavailable: list[str] = field(default_factory=list)
    missing_links: set[str] = field(default_factory=set)
    events: dict[str, str] = field(default_factory=dict)
    inputs: dict[str, str] = field(default_factory=dict)
    input_events: dict[str, str] = field(default_factory=dict)
    input_dispatches: dict[str, list[str]] = field(default_factory=dict)
    evidence: dict[str, str] = field(default_factory=dict)
    utility_actions: set[str] = field(default_factory=set)
    executions: dict[str, str] = field(default_factory=dict)
    operations: dict[str, str] = field(default_factory=dict)
    native_events: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    provider_attempts: dict[str, list[tuple[str, str, str | None]]] = field(
        default_factory=dict
    )
    operation_order: dict[str, list[str]] = field(default_factory=dict)
    child_runs: set[str] = field(default_factory=set)
    observed_gaps: list[str] = field(default_factory=list)
    provider_intervals: list[ProviderInterval] | None = None
    proof_gaps: list[str] = field(default_factory=list)
    has_committed_tool_outcomes: bool = False
    reconciled_legacy_tool_outcome_ids: list[str] = field(default_factory=list)
    _corroborated_body_cost_sequences: set[int] = field(default_factory=set)

    @property
    def provider_requests(self) -> list[str] | None:
        if self.provider_intervals is None:
            return None
        return [interval.digest for interval in self.provider_intervals]


_NATIVE_OUTCOMES = {"AgentErrorEvent", "ObservationEvent", "UserRejectObservation"}
_TOOL_STATUSES = {"success", "error", "cancelled", "rejected"}
_LEGACY_TOOL_OUTCOME_GAP = "native_tool_outcome:LegacyEventFormat"
_LEGACY_TOOL_OUTCOME_FIELDS = {"action_id", "cancelled"}


def _outcome_status(event: dict[str, Any]) -> str:
    if event["kind"] == "UserRejectObservation":
        return "rejected"
    if event["kind"] == "AgentErrorEvent" or event["observation"]["is_error"]:
        return "error"
    return "success"


def _matches_status(status: str, native_status: str) -> bool:
    return status == native_status or (status, native_status) == ("cancelled", "error")


type _ChildScope = tuple[str | None, str | None]


def _child_scope(record: Record) -> _ChildScope:
    return (
        record.data.get("child_operation_id"),
        record.data.get("child_conversation_id"),
    )


@dataclass(frozen=True, slots=True)
class _ToolPayload:
    parent_id: str | None
    body: str
    observation: str | None
    extended_content: tuple[str, ...] | None

    @classmethod
    def from_event(cls, record: Record, event: dict[str, Any]) -> "_ToolPayload":
        body = event.copy()
        parent_id = body.pop("parent_id", None)
        observation = None
        extended_content = None
        if body["kind"] == "ObservationEvent":
            observation = digest(encode(body.pop("observation")))
            if isinstance(body.get("extended_content"), list):
                extended_content = tuple(
                    digest(encode(item)) for item in body.pop("extended_content")
                )
        return cls(
            parent_id,
            digest(encode([_child_scope(record), body])),
            observation,
            extended_content,
        )

    def matches(self, committed: "_ToolPayload", *, rewritten_as_error: bool) -> bool:
        initial = self.extended_content or ()
        final = committed.extended_content
        return (
            self.body == committed.body
            and self.parent_id in (None, committed.parent_id)
            and (self.observation == committed.observation or rewritten_as_error)
            and (
                self.extended_content == final
                or (final is not None and final[: len(initial)] == initial)
            )
        )


@dataclass(frozen=True, slots=True)
class _ToolAction:
    sequence: int
    scope: _ChildScope
    name: str | None
    call_id: str | None


@dataclass(frozen=True, slots=True)
class _ToolStart:
    action_id: str
    run_id: str | None
    sequence: int
    scope: _ChildScope


@dataclass(frozen=True, slots=True)
class _CommittedToolOutcome:
    execution_id: str | None
    payload: _ToolPayload
    sequence: int
    scope: _ChildScope


@dataclass
class _ToolCoverage:
    report: Coverage
    owners: dict[str, _ToolStart] = field(default_factory=dict)
    actions: dict[str, _ToolAction] = field(default_factory=dict)
    native: dict[str, tuple[str | None, str, str | None]] = field(default_factory=dict)
    native_values: dict[str, str] = field(default_factory=dict)
    outcomes: dict[str, tuple[str, str, str | None]] = field(default_factory=dict)
    results: dict[str, tuple[str, str, str | None, str | None, _ToolPayload]] = field(
        default_factory=dict
    )
    committed: dict[str, _CommittedToolOutcome] = field(default_factory=dict)
    outcome_actions: set[tuple[str, str | None]] = field(default_factory=set)
    result_actions: set[tuple[str, str | None]] = field(default_factory=set)
    post_run_results: dict[str, str] = field(default_factory=dict)
    interrupted: set[tuple[str | None, str]] = field(default_factory=set)
    uncertain: dict[tuple[str | None, str], tuple[int, _ChildScope]] = field(
        default_factory=dict
    )
    late_results: dict[str, _ToolStart] = field(default_factory=dict)

    def action(self, record: Record, event: dict[str, Any]) -> None:
        self.actions[event["id"]] = _ToolAction(
            record.sequence,
            _child_scope(record),
            event.get("tool_name"),
            event.get("tool_call_id"),
        )

    def event(self, record: Record, event: dict[str, Any]) -> None:
        event_id, action_id = record.data["event_id"], record.data["action_id"]
        run_id = record.run_id
        explicit = "tool_outcome" in record.data
        if explicit:
            self.report.has_committed_tool_outcomes = True
        if event["kind"] not in _NATIVE_OUTCOMES:
            if explicit:
                self.report.observed_gaps.append(
                    f"invalid_committed_outcome:{event_id}"
                )
            return
        cancelled = event.get("cancelled", False)
        if event["kind"] == "AgentErrorEvent" and type(cancelled) is not bool:
            self.report.observed_gaps.append(f"invalid_native_cancellation:{event_id}")
            return
        if event["kind"] == "AgentErrorEvent" and action_id is None:
            self.report.proof_gaps.append(f"unbound_agent_error:{event_id}")
        if event.get("action_id", action_id) != action_id:
            self.report.observed_gaps.append(f"native_outcome_action:{event_id}")
        native_status = _outcome_status(event)
        self.native[event_id] = (action_id, native_status, run_id)
        self.native_values[event_id] = _worker_digest(event)
        if not explicit:
            if event["kind"] == "AgentErrorEvent" and cancelled:
                self.report.proof_gaps.append(
                    f"missing_committed_cancellation:{event_id}"
                )
            return
        status = (
            "cancelled"
            if event["kind"] == "AgentErrorEvent" and cancelled
            else native_status
        )
        outcome = record.data["tool_outcome"]
        if (
            not isinstance(outcome, dict)
            or outcome.keys() != {"status", "execution_id"}
            or outcome["status"] != status
            or not isinstance(action_id, str)
            or not action_id
            or event.get("action_id") != action_id
            or event.get("parent_id") != record.data["parent_id"]
        ):
            self.report.observed_gaps.append(f"invalid_committed_outcome:{event_id}")
            return
        execution_id = outcome["execution_id"]
        if execution_id is not None and (
            not isinstance(execution_id, str)
            or not self.owns(execution_id, action_id, run_id)
        ):
            self.report.observed_gaps.append(f"committed_execution_owner:{event_id}")
            return
        self.committed[event_id] = _CommittedToolOutcome(
            execution_id,
            _ToolPayload.from_event(record, event),
            record.sequence,
            _child_scope(record),
        )
        self.outcome(action_id, event_id, status, run_id)

    def start(self, record: Record) -> None:
        action_id, execution_id = record.data["action_id"], record.data["execution_id"]
        if execution_id in self.owners:
            self.report.observed_gaps.append(f"duplicate_execution:{execution_id}")
            return
        self.owners[execution_id] = _ToolStart(
            action_id, record.run_id, record.sequence, _child_scope(record)
        )
        self.report.executions[execution_id] = "unfinished"

    def owns(
        self, execution_id: str, action_id: str | None, run_id: str | None
    ) -> bool:
        owner = self.owners.get(execution_id)
        return owner is not None and (owner.action_id, owner.run_id) == (
            action_id,
            run_id,
        )

    def interrupt(self, record: Record) -> None:
        pending = set(record.data["pending_action_ids"])
        for action_id in pending:
            if action_id not in self.report.actions:
                self.report.missing_links.add(f"action:{action_id}")
            self.interrupted.add((record.run_id, action_id))
        for action_id in record.data.get("uncertain_action_ids", []):
            key = (record.run_id, action_id)
            if action_id not in pending or key in self.uncertain:
                self.report.observed_gaps.append(
                    f"invalid_tool_interruption:{action_id}"
                )
            self.uncertain[key] = (record.sequence, _child_scope(record))

    def result(
        self,
        record: Record,
        payload: dict[str, Any],
    ) -> None:
        data, run_id = record.data, record.run_id
        action_id, event_id, status = (
            data["action_id"],
            data["event_id"],
            data["status"],
        )
        execution_id = data["execution_id"]
        late = record.kind == "tool_late_result"
        finish = self.report.runs.get(run_id) if run_id is not None else None
        if late and (not isinstance(execution_id, str) or not execution_id):
            self.report.observed_gaps.append(f"late_worker_outcome:{event_id}")
            return
        if (
            payload.get("id") != event_id
            or payload.get("action_id", action_id) != action_id
            or payload.get("kind") not in _NATIVE_OUTCOMES
            or not _matches_status(status, _outcome_status(payload))
            or (
                payload["kind"] == "AgentErrorEvent"
                and "cancelled" in payload
                and (
                    type(payload["cancelled"]) is not bool
                    or payload["cancelled"] != (status == "cancelled")
                )
            )
            or (execution_id is None and status == "success")
        ):
            self.report.observed_gaps.append(f"worker_outcome:{event_id}")
            return
        if execution_id is not None:
            owner = self.owners.get(execution_id)
            if owner is None:
                self.report.missing_links.add(f"execution:{execution_id}")
                return
            if (owner.action_id, owner.run_id) != (action_id, run_id):
                self.report.observed_gaps.append(f"execution_owner:{execution_id}")
                return
            if self.report.executions[execution_id] != "unfinished":
                self.report.observed_gaps.append(
                    f"duplicate_execution_result:{execution_id}"
                )
                return
            self.report.executions[execution_id] = status
            if late:
                self.late_result(record, payload, owner)
                return
        if event_id in self.results or (action_id, run_id) in self.result_actions:
            self.report.observed_gaps.append(f"duplicate_worker_outcome:{event_id}")
            return
        self.result_actions.add((action_id, run_id))
        self.results[event_id] = (
            action_id,
            status,
            run_id,
            execution_id,
            _ToolPayload.from_event(record, payload),
        )
        if finish is not None and finish != "unfinished":
            self.post_run_results[event_id] = _worker_digest(payload)

    def late_result(
        self, record: Record, payload: dict[str, Any], owner: _ToolStart
    ) -> None:
        event_id = record.data["event_id"]
        action = self.actions.get(owner.action_id)
        if (
            action is None
            or action.sequence >= owner.sequence
            or action.scope != owner.scope
            or owner.scope != _child_scope(record)
            or payload.get("action_id") != owner.action_id
            or not action.name
            or not action.call_id
            or payload.get("tool_name") != action.name
            or payload.get("tool_call_id") != action.call_id
            or record.data["status"] not in {"success", "error"}
            or (
                payload["kind"] == "ObservationEvent"
                and type(payload["observation"]["is_error"]) is not bool
            )
            or event_id in self.late_results
        ):
            self.report.observed_gaps.append(f"late_worker_outcome:{event_id}")
            return
        self.late_results[event_id] = owner

    def outcome(
        self, action_id: str, event_id: str, status: str, run_id: str | None
    ) -> None:
        native = self.native.get(event_id)
        if (
            event_id in self.outcomes
            or (action_id, run_id) in self.outcome_actions
            or native is None
            or native[0] != action_id
            or native[2] != run_id
            or status not in _TOOL_STATUSES
            or not _matches_status(status, native[1])
        ):
            self.report.observed_gaps.append(f"canonical_outcome:{event_id}")
            return
        self.outcomes[event_id] = (action_id, status, run_id)
        self.outcome_actions.add((action_id, run_id))

    def finish(self) -> None:
        self.verify_interruptions()
        for event_id, committed in self.committed.items():
            execution_id = committed.execution_id
            result = self.results.get(event_id)
            if (result is None and execution_id is not None) or (
                result is not None and result[3] != execution_id
            ):
                self.report.observed_gaps.append(f"committed_worker_result:{event_id}")
        for event_id, (action_id, status, run_id, _, worker) in self.results.items():
            native = self.native.get(event_id)
            canonical = self.outcomes.get(event_id)
            committed = self.committed.get(event_id)
            rewritten_as_error = (
                committed is not None
                and canonical == (action_id, "error", run_id)
                and status == "success"
                and self.report.events[event_id] == "ObservationEvent"
            )
            crossed = (
                native is not None
                and (
                    (native[0] is not None and native[0] != action_id)
                    or not _matches_status(status, native[1])
                )
            ) or (canonical is not None and canonical != (action_id, status, run_id))
            if crossed and not rewritten_as_error:
                self.report.observed_gaps.append(f"crossed_outcome:{event_id}")
                continue
            if committed is not None and not worker.matches(
                committed.payload, rewritten_as_error=rewritten_as_error
            ):
                self.report.observed_gaps.append(f"committed_worker_payload:{event_id}")
                continue
            if canonical is None:
                self.report.observed_gaps.append(f"unbound_worker_outcome:{event_id}")
            elif event_id in self.post_run_results and (
                status == "cancelled"
                or (run_id, action_id) in self.interrupted
                or (
                    committed is None
                    and self.post_run_results[event_id] != self.native_values[event_id]
                )
            ):
                self.report.observed_gaps.append(f"late_worker_outcome:{event_id}")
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

    def verify_interruptions(self) -> None:
        if not (self.uncertain or self.late_results):
            return
        cancellations = {
            (run_id, action_id): committed
            for event_id, (action_id, status, run_id) in self.outcomes.items()
            if status == "cancelled"
            and (committed := self.committed.get(event_id)) is not None
            and committed.execution_id is None
        }
        settled: set[tuple[str | None, str]] = set()
        for event_id, owner in self.late_results.items():
            key = (owner.run_id, owner.action_id)
            cancellation = cancellations.get(key)
            interruption = self.uncertain.get(key)
            if (
                cancellation is None
                or interruption is None
                or key not in self.interrupted
                or key in settled
                or event_id in self.report.events
                or event_id in self.results
                or owner.run_id is None
                or self.report.runs.get(owner.run_id) not in {"paused", "cancelled"}
                or not owner.sequence < interruption[0] < cancellation.sequence
                or owner.scope != interruption[1]
                or owner.scope != cancellation.scope
            ):
                self.report.observed_gaps.append(f"late_worker_outcome:{event_id}")
            else:
                settled.add(key)
        self.report.observed_gaps.extend(
            f"interrupted_tool_execution:{action_id}"
            for run_id, action_id in self.uncertain
            if (run_id, action_id) not in settled
        )


def _worker_digest(event: dict[str, Any]) -> str:
    return digest(
        encode({key: value for key, value in event.items() if key != "parent_id"})
    )


_MODEL_STATUSES = {"completed", "failed", "aborted"}
_RUN_OUTCOMES = {status.value for status in ConversationExecutionStatus} | {"cancelled"}
_INPUT_DISPATCH_OUTCOMES = {"finished", "stuck", "waiting_for_confirmation"}
_OPERATION_KINDS = {
    "operation_start",
    "operation_end",
    "child_operation",
    "child_operation_end",
}


def _raw_response_cost_one(evidence: object, response_id: object) -> bool:
    if (
        not isinstance(evidence, dict)
        or evidence.keys() != {"response_id", "value"}
        or not isinstance(wire_id := evidence["response_id"], str)
        or not wire_id
        or not isinstance(response_id, str)
        or not matches_responses_wire_id(wire_id, response_id)
    ):
        return False
    observed = observe_responses_usage(
        None,
        {"cost": evidence["value"]},
        wire_response_id=wire_id,
        collect_tokens=False,
    )
    return observed.cost == 1 and not observed.ambiguous


@dataclass
class _ModelCoverage:
    report: Coverage
    provider_fingerprint_version: ProviderFingerprintVersion
    requests: dict[str, tuple[str | None, str | None]] = field(default_factory=dict)
    attempts: dict[str, tuple[str, str]] = field(default_factory=dict)
    last_attempt: dict[str, str] = field(default_factory=dict)
    attempt_counts: dict[str, int] = field(default_factory=dict)
    deliveries: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    attempts_with_token_counts: set[str] = field(default_factory=set)
    fragments: dict[str, int] = field(default_factory=dict)
    echoes: dict[str, dict[tuple[str, str], str]] = field(default_factory=dict)
    response_ids: dict[str, str] = field(default_factory=dict)
    raw_body_cost_ones: dict[str, _ChildScope] = field(default_factory=dict)
    body_cost_one_claims: dict[str, tuple[int, str, _ChildScope] | None] = field(
        default_factory=dict
    )
    truncated_streams: set[str] = field(default_factory=set)
    model_events: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    native_model_events: dict[str, tuple[str, str | None]] = field(default_factory=dict)
    operation_starts: dict[str, tuple[str | None, dict[str, Any]]] = field(
        default_factory=dict
    )
    operation_requests: set[str] = field(default_factory=set)
    open_requests: dict[str, set[str]] = field(default_factory=dict)
    open_operations: dict[str, set[str]] = field(default_factory=dict)
    condensation_events: set[str] = field(default_factory=set)
    condensation_results: set[str] = field(default_factory=set)
    provider_intervals: dict[str, ProviderInterval] = field(default_factory=dict)

    def provider_start(self, item: DecodedRecord) -> None:
        intervals = self.report.provider_intervals
        if intervals is None:
            return
        record, request = item.record, item.model_input()
        signature = provider_request_fingerprint(
            request,
            record.data["input_key"],
            adapter=record.data["adapter"],
            version=self.provider_fingerprint_version,
            sdk_request=True,
        )
        interval = ProviderInterval(signature, record.sequence)
        intervals.append(interval)
        self.provider_intervals.setdefault(record.data["attempt_id"], interval)

    def attempt_start(self, record: Record) -> None:
        data, run_id = record.data, record.run_id
        attempt_id, request_id = data["attempt_id"], data["request_id"]
        child = data.get("child_conversation_id", "")
        self.report.provider_attempts.setdefault(child, []).append(
            (attempt_id, request_id, run_id)
        )
        operation_id = data.get("operation_id")
        owner = run_id, operation_id
        previous = self.last_attempt.get(request_id)
        number = self.attempt_counts.get(request_id, 0) + 1
        if (
            attempt_id in self.attempts
            or self.requests.get(request_id, owner) != owner
            or self.report.requests.get(request_id, "unfinished") != "unfinished"
            or data.get("attempt", 1) != number
            or (previous and self.report.attempts[previous] != "failed")
        ):
            self.report.observed_gaps.append(f"invalid_attempt_start:{attempt_id}")
            return
        if operation_id is not None:
            if self.report.operations.get(operation_id) != "unfinished":
                self.report.missing_links.add(f"operation:{operation_id}")
            elif self.operation_starts[operation_id][0] != run_id:
                self.report.observed_gaps.append(f"operation_run:{operation_id}")
            self.operation_requests.add(operation_id)
            self.open_requests.setdefault(operation_id, set()).add(request_id)
        if data.get("unsupported_options"):
            self.report.observed_gaps.append(f"unsupported_options:{attempt_id}")
        self.attempts[attempt_id] = (request_id, data["adapter"])
        self.last_attempt[request_id] = attempt_id
        self.attempt_counts[request_id] = number
        self.requests[request_id] = owner
        self.report.requests[request_id] = "unfinished"
        self.report.attempts[attempt_id] = "unfinished"

    def attempt_record(self, record: Record, payloads: tuple[Any, ...]) -> None:
        data, run_id = record.data, record.run_id
        attempt_id = data["attempt_id"]
        if attempt_id not in self.attempts:
            self.report.missing_links.add(f"attempt:{attempt_id}")
            return
        request_id, adapter = self.attempts[attempt_id]
        request_run, operation_id = self.requests[request_id]
        if request_run != run_id or self.report.attempts[attempt_id] != "unfinished":
            self.report.observed_gaps.append(f"attempt_record_order:{attempt_id}")
            return
        if "operation_id" in data and data["operation_id"] != operation_id:
            self.report.observed_gaps.append(f"attempt_operation_owner:{attempt_id}")
        if (
            operation_id is not None
            and self.report.operations.get(operation_id) != "unfinished"
        ):
            self.report.observed_gaps.append(f"attempt_outside_operation:{attempt_id}")
        match record.kind:
            case "attempt_response":
                (response,) = payloads
                if not isinstance(response, dict):
                    raise ArchiveGap(f"Invalid provider response for {attempt_id}")
                if attempt_id in self.report.model_responses:
                    self.raw_body_cost_ones.pop(attempt_id, None)
                elif adapter == "responses" and _raw_response_cost_one(
                    data.get("raw_terminal_cost"), response.get("id")
                ):
                    self.raw_body_cost_ones[attempt_id] = _child_scope(record)
                self.report.model_responses[attempt_id] = data["readable_reasoning"]
                if isinstance(response_id := response.get("id"), str):
                    self.response_ids[attempt_id] = response_id
                self._echoes(attempt_id, data, response, "attempt_response")
            case "attempt_transport":
                mode, boundary = data["delivery_mode"], data["boundary"]
                if (
                    adapter == "responses"
                    and (
                        boundary != "litellm_return"
                        or mode not in {"streaming", "non_streaming"}
                    )
                ) or (
                    adapter == "critic"
                    and (boundary != "http_response" or mode != "non_streaming")
                ):
                    self.report.observed_gaps.append(
                        f"invalid_delivery_mode:{attempt_id}"
                    )
                self.deliveries[attempt_id] = (mode, data.get("wire_mode"))
            case "attempt_usage":
                if (
                    adapter == "responses"
                    and type(data.get("evidence_version")) is int
                    and data["evidence_version"] == 1
                    and data.get("cost_source") == "provider_usage"
                    and data.get("body_cost_source") == "raw_responses_usage"
                    and data.get("cost_status") is None
                    and data.get("malformed_body_cost") is None
                    and type(amount := data.get("cost_usd")) in (int, float)
                    and amount == 1
                    and type(observed := data.get("observed_body_cost_usd"))
                    in (int, float)
                    and observed == 1
                    and (origin := data.get("cost_origin"))
                    in ("raw_responses_stream_usage", "raw_responses_buffered_usage")
                ):
                    self.body_cost_one_claims[attempt_id] = (
                        None
                        if attempt_id in self.body_cost_one_claims
                        else (record.sequence, origin, _child_scope(record))
                    )
                if (
                    adapter == "responses"
                    and self.deliveries.get(attempt_id, (None, None))[0] == "streaming"
                    and type(version := data.get("evidence_version")) is int
                    and version == 1
                    and isinstance(tokens := data.get("tokens"), dict)
                    and all(
                        type(count := tokens.get(key)) is int and count >= 0
                        for key in ("prompt_tokens", "completion_tokens")
                    )
                ):
                    self.attempts_with_token_counts.add(attempt_id)
            case "stream_fragment":
                index = self.fragments.get(attempt_id, 0)
                if data["index"] != index:
                    self.report.observed_gaps.append(
                        f"stream_fragment_order:{attempt_id}"
                    )
                self.fragments[attempt_id] = index + 1
                if isinstance(fragment := payloads[0], dict):
                    self._echoes(
                        attempt_id, data, fragment, f"stream_fragment:{data['index']}"
                    )
            case "stream_limit":
                self.truncated_streams.add(attempt_id)
                self.report.observed_gaps.append(f"truncated_stream:{attempt_id}")
            case "attempt_end":
                self.finish_attempt(record, attempt_id, adapter)
                if (interval := self.provider_intervals.get(attempt_id)) is not None:
                    interval.end = record.sequence

    def _echoes(
        self, attempt_id: str, data: dict[str, Any], body: dict[str, Any], at: str
    ) -> None:
        nested = body.get("response")
        response = nested if isinstance(nested, dict) else body
        stored = self.echoes.setdefault(attempt_id, {})
        omitted = data.get("echo_omitted", {})
        if not isinstance(omitted, dict):
            omitted = {None: None}
        for name, ref in omitted.items():
            if (
                not isinstance(ref, dict)
                or name in response
                or stored.get((str(name), str(ref.get("stored_in"))))
                != ref.get("sha256")
            ):
                self.report.observed_gaps.append(f"echo_reference:{attempt_id}")
                return
        for name in ("instructions", "tools"):
            if value := response.get(name):
                stored[(name, at)] = hashlib.sha256(encode(value)).hexdigest()

    def finish_attempt(self, record: Record, attempt_id: str, adapter: str) -> None:
        status = record.data["status"]
        received = attempt_id in self.report.model_responses
        if status not in _MODEL_STATUSES:
            self.report.observed_gaps.append(f"invalid_attempt_status:{attempt_id}")
        if status == "completed" and not received:
            self.report.missing_links.add(f"response:{attempt_id}")
        mode, wire_mode = self.deliveries.get(attempt_id, (None, None))
        fragments = self.fragments.get(attempt_id, 0)
        if adapter == "responses" and (
            (mode is None and (status == "completed" or received or fragments))
            or (mode is not None and wire_mode not in {"streaming", "non_streaming"})
            or (mode == "non_streaming" and fragments)
            or (mode == "streaming" and status == "completed" and not fragments)
        ):
            self.report.proof_gaps.append(f"unverified_delivery_mode:{attempt_id}")
        if adapter == "critic" and status == "completed" and mode != "non_streaming":
            self.report.proof_gaps.append(f"unverified_delivery_mode:{attempt_id}")
        if (
            adapter == "responses"
            and mode == "streaming"
            and status == "completed"
            and attempt_id not in self.attempts_with_token_counts
        ):
            self.report.responses_stream_tokens_unavailable.append(attempt_id)
        self.report.attempts[attempt_id] = status
        claim = self.body_cost_one_claims.get(attempt_id)
        if status == "completed" and claim is not None:
            sequence, origin, scope = claim
            expected_transport = (
                mode == wire_mode == "streaming"
                if origin == "raw_responses_stream_usage"
                else wire_mode == "non_streaming"
                and mode in ("streaming", "non_streaming")
                and attempt_id not in self.truncated_streams
            )
            if expected_transport and scope == _child_scope(
                record
            ) == self.raw_body_cost_ones.get(attempt_id):
                self.report._corroborated_body_cost_sequences.add(sequence)

    def request_end(self, record: Record) -> None:
        data = record.data
        request_id, status = data["request_id"], data["status"]
        operation_id = data.get("operation_id")
        last_attempt = self.last_attempt.get(request_id)
        last_status = (
            self.report.attempts[last_attempt] if last_attempt else "unfinished"
        )
        if (
            self.requests.get(request_id) != (record.run_id, operation_id)
            or self.report.requests.get(request_id) != "unfinished"
            or status not in _MODEL_STATUSES
            or last_status == "unfinished"
            or (
                status == "completed"
                and (
                    data.get("selected_attempt") != last_attempt
                    or last_status != status
                )
            )
            or (status != "completed" and data.get("selected_attempt") is not None)
        ):
            self.report.observed_gaps.append(f"invalid_request_end:{request_id}")
            return
        self.report.requests[request_id] = status
        if operation_id is not None:
            if self.report.operations.get(operation_id) != "unfinished":
                self.report.observed_gaps.append(
                    f"request_outside_operation:{request_id}"
                )
            self.open_requests[operation_id].discard(request_id)

    def operation(self, record: Record) -> None:
        data, run_id = record.data, record.run_id
        operation_id = data["operation_id"]
        if record.kind == "operation_start":
            parent_id = data.get("parent_operation_id")
            if (
                operation_id in self.operation_starts
                or type(data["expected_provider"]) is not bool
                or (
                    parent_id is not None
                    and self.report.operations.get(parent_id) != "unfinished"
                )
            ):
                self.report.observed_gaps.append(
                    f"invalid_operation_start:{operation_id}"
                )
            self.operation_starts[operation_id] = (run_id, data)
            self.report.operations[operation_id] = "unfinished"
            if parent_id is not None:
                self.open_operations.setdefault(parent_id, set()).add(operation_id)
            return
        start = self.operation_starts.get(operation_id)
        status = data["status"]
        if (
            start is None
            or start[0] != run_id
            or self.report.operations[operation_id] != "unfinished"
            or status not in _MODEL_STATUSES
        ):
            self.report.observed_gaps.append(f"invalid_operation_end:{operation_id}")
            return
        if (
            start[1]["expected_provider"]
            and operation_id not in self.operation_requests
        ):
            self.report.missing_links.add(f"operation_provider_attempt:{operation_id}")
        if self.open_requests.get(operation_id) or self.open_operations.get(
            operation_id
        ):
            self.report.observed_gaps.append(
                f"operation_closed_with_pending_work:{operation_id}"
            )
        parent_id = start[1].get("parent_operation_id")
        if parent_id is not None:
            if self.report.operations.get(parent_id) != "unfinished":
                self.report.observed_gaps.append(
                    f"operation_outside_parent:{operation_id}"
                )
            self.open_operations[parent_id].discard(operation_id)
        if start[1]["operation"] == "condensation_summary" and status == "completed":
            result_event = data.get("result_event_id")
            if (
                not isinstance(result_event, str)
                or result_event in self.condensation_results
            ):
                self.report.observed_gaps.append(
                    f"invalid_condensation_result:{operation_id}"
                )
            else:
                self.condensation_results.add(result_event)
        self.report.operations[operation_id] = status

    def finish(self) -> None:
        self.report.proof_gaps.extend(
            f"condensation_operation:{event_id}"
            for event_id in self.condensation_events - self.condensation_results
        )
        self.report.missing_links.update(
            f"condensation_event:{event_id}"
            for event_id in self.condensation_results - self.condensation_events
        )
        for event_id in self.native_model_events.keys() | self.model_events.keys():
            if self.native_model_events.get(event_id) != self.model_events.get(
                event_id
            ):
                self.report.proof_gaps.append(f"model_event_inventory:{event_id}")


@dataclass
class _ChildCoverage:
    report: Coverage
    tools: _ToolCoverage
    models: _ModelCoverage
    operations: dict[str, tuple[str, str | None, str | None, str | None]] = field(
        default_factory=dict
    )
    closed: set[str] = field(default_factory=set)
    run_owners: dict[str, str] = field(default_factory=dict)
    active_runs: dict[str, set[str]] = field(default_factory=dict)
    ran: set[str] = field(default_factory=set)
    task_results: set[tuple[str, str, str, str | None]] = field(default_factory=set)

    def observe(self, record: Record) -> None:
        data, run_id = record.data, record.run_id
        child, scope = data.get("child_conversation_id"), data.get("child_operation_id")
        if child is not None or scope is not None:
            if not isinstance(child, str) or not isinstance(scope, str):
                self.report.observed_gaps.append(
                    f"invalid_child_scope:{record.sequence}"
                )
                return
            owner = self.operations.get(scope)
            if owner is None or child != owner[0] or scope in self.closed:
                self.report.observed_gaps.append(
                    f"invalid_child_scope:{record.sequence}"
                )
                return
            if run_id is not None:
                if record.kind == "run_start":
                    self.run_owners[run_id] = scope
                    self.active_runs.setdefault(scope, set()).add(run_id)
                if self.run_owners.get(run_id) != scope:
                    self.report.observed_gaps.append(f"child_run_owner:{run_id}")
                if record.kind == "run_end":
                    self.ran.add(scope)
                    self.active_runs.get(scope, set()).discard(run_id)
        elif run_id is not None and run_id in self.run_owners:
            self.report.observed_gaps.append(f"unscoped_child_run:{run_id}")

        if record.kind == "child_operation":
            self.start(data, run_id)
        elif record.kind == "operation_end":
            operation = data["operation_id"]
            if operation in self.operations and operation not in self.closed:
                self.report.observed_gaps.append(
                    f"hook_closed_with_pending_child:{operation}"
                )
        elif record.kind == "child_operation_end":
            if not isinstance(scope, str) or data["status"] not in {
                "completed",
                "cancelled",
                "error",
            }:
                self.report.observed_gaps.append(f"invalid_child_end:{record.sequence}")
                return
            self.closed.add(scope)
            if scope not in self.ran:
                self.report.missing_links.add(f"child_run:{scope}")
            if self.active_runs.get(scope):
                self.report.observed_gaps.append(
                    f"child_closed_with_pending_runs:{scope}"
                )

    def start(self, data: dict[str, Any], run_id: str | None) -> None:
        operation = data["operation_id"]
        action, execution, task = (
            data.get(key) for key in ("action_id", "execution_id", "task_id")
        )
        if action is None and execution is None and task is None:
            parent = self.models.operation_starts.get(operation)
            owned = (
                parent is not None
                and parent[0] == run_id
                and parent[1]["operation"] == "agent_hook"
                and self.report.operations[operation] == "unfinished"
            )
        else:
            owned = (
                bool(task and action)
                and isinstance(execution, str)
                and self.tools.owns(execution, action, run_id)
            )
        if operation in self.operations or not owned:
            self.report.observed_gaps.append(f"invalid_child_operation:{operation}")
        self.operations[operation] = data["child_id"], task, action, run_id

    def event(self, record: Record, event: dict[str, Any]) -> None:
        if event["kind"] != "ObservationEvent":
            return
        observation = event["observation"]
        if observation.get("kind") != "TaskObservation":
            return
        task = observation["task_id"]
        if task == "unknown":
            return
        child, action = (
            observation.get("child_conversation_id"),
            record.data["action_id"],
        )
        if not child or action is None:
            self.report.proof_gaps.append(f"missing_child_identity:{event['id']}")
            return
        self.task_results.add((child, task, action, record.run_id))

    def finish(self) -> None:
        expected = set(self.operations.values())
        self.report.missing_links.update(
            f"child_operation:{action}:{child}"
            for child, _, action, _ in self.task_results - expected
        )
        self.report.missing_links.update(
            f"child_operation_end:{operation}"
            for operation in self.operations.keys() - self.closed
        )


@dataclass(frozen=True, slots=True)
class _InputEvent:
    sequence: int
    parent: str | None
    latest_user: str | None
    ingress: bool


@dataclass
class _InputDispatchCoverage:
    report: Coverage
    events: dict[str, _InputEvent] = field(default_factory=dict)
    starts: dict[str, tuple[int, str | None]] = field(default_factory=dict)
    pending: dict[str, set[str]] = field(default_factory=dict)

    def event(self, record: Record, event: dict[str, Any]) -> None:
        event_id = event["id"]
        if event_id in self.events:
            return
        parent = event.get("parent_id")
        previous = (
            self.events.get(parent)
            if isinstance(parent, str) and parent == record.data["parent_id"]
            else None
        )
        user = event["kind"] == "MessageEvent" and event["source"] == "user"
        latest = previous.latest_user if previous is not None else None
        self.events[event_id] = _InputEvent(
            sequence=record.sequence,
            parent=parent if previous is not None else None,
            latest_user=event_id if user else latest,
            ingress=(
                user
                and bool(record.data.get("ingress_ref"))
                and event["llm_message"]["role"] == "user"
            ),
        )

    def start(self, run_id: str, sequence: int, head: Any) -> None:
        event = self.events.get(head) if isinstance(head, str) else None
        if head is not None and event is None:
            return
        self.starts[run_id] = (sequence, event.latest_user if event else None)
        if isinstance(head, str) and event is not None and event.ingress:
            self._dispatch(head, run_id)

    def observe(self, run_id: str, event_id: str) -> None:
        start = self.starts.get(run_id)
        event = self.events.get(event_id)
        if start is None or event is None or not event.ingress:
            return
        sequence, latest_user = start
        if event.sequence > sequence or event_id == latest_user:
            self.pending.setdefault(run_id, set()).add(event_id)

    def end(self, run_id: str, head: Any, status: Any) -> None:
        self.starts.pop(run_id, None)
        pending = self.pending.pop(run_id, None)
        if status not in _INPUT_DISPATCH_OUTCOMES:
            return
        while pending and isinstance(head, str) and (event := self.events.get(head)):
            if head in pending:
                self._dispatch(head, run_id)
                pending.remove(head)
            head = event.parent

    def _dispatch(self, event_id: str, run_id: str) -> None:
        runs = self.report.input_dispatches.setdefault(event_id, [])
        if run_id not in runs:
            runs.append(run_id)


def coverage(
    records: Iterator[DecodedRecord],
    *,
    collect_provider_requests: bool = False,
    provider_fingerprint_version: ProviderFingerprintVersion = 1,
    witness_evidence: Mapping[str, str] | None = None,
    allow_conflicting_evidence: bool = False,
) -> Coverage:
    result = Coverage(provider_intervals=[] if collect_provider_requests else None)
    tools = _ToolCoverage(result)
    models = _ModelCoverage(result, provider_fingerprint_version)
    children = _ChildCoverage(result, tools, models)
    inputs = _InputDispatchCoverage(result)
    witnessed = witness_evidence or {}
    legacy_projections: set[tuple[str, str | None, str | None, _ChildScope]] = set()
    for item in records:
        record, data = item.record, item.record.data
        result.through = record.sequence
        children.observe(record)
        if (
            record.run_id is not None
            and record.kind not in {"run_start", "tool_result", "tool_late_result"}
            and result.runs.get(record.run_id) != "unfinished"
        ):
            result.observed_gaps.append(f"record_outside_run:{record.sequence}")
        evidence = boundary_evidence(record.kind, record.run_id, data, item.payloads)
        if evidence is not None:
            key, checksum = evidence
            if key in result.evidence and result.evidence[key] != checksum:
                if not allow_conflicting_evidence:
                    raise ArchiveGap(f"Conflicting evidence for {key}")
                result.observed_gaps.append(f"conflicting_evidence:{key}")
            elif key in result.evidence:
                result.observed_gaps.append(f"duplicate_evidence:{key}")
            result.evidence.setdefault(key, checksum)
            if record.kind in _OPERATION_KINDS:
                child = data.get("child_conversation_id", "")
                result.operation_order.setdefault(child, []).append(key)
        match record.kind:
            case "capture_gap":
                gap = f"{data['kind']}:{data['error_type']}"
                if (
                    gap == _LEGACY_TOOL_OUTCOME_GAP
                    and not item.payloads
                    and evidence is not None
                    and witnessed.get(evidence[0]) == evidence[1]
                ):
                    legacy_projections.add(
                        (
                            data["gap_id"],
                            record.run_id,
                            data.get("operation_id"),
                            _child_scope(record),
                        )
                    )
                else:
                    result.observed_gaps.append(gap)
            case "run_start" | "run_end":
                if record.run_id is None:
                    raise ArchiveGap("Run record is missing a run ID")
                if record.kind == "run_end" and record.run_id not in result.runs:
                    result.missing_links.add(f"run_start:{record.run_id}")
                if record.kind == "run_start" and (
                    record.run_id in result.runs or "status" in data
                ):
                    result.observed_gaps.append(f"invalid_run_start:{record.run_id}")
                if record.kind == "run_end" and data.get("status") not in _RUN_OUTCOMES:
                    result.observed_gaps.append(f"invalid_run_end:{record.run_id}")
                if data.get("child_conversation_id"):
                    result.child_runs.add(record.run_id)
                elif record.kind == "run_start":
                    inputs.start(
                        record.run_id, record.sequence, data.get("branch_head")
                    )
                else:
                    inputs.end(
                        record.run_id, data.get("branch_head"), data.get("status")
                    )
                result.runs[record.run_id] = data.get("status", "unfinished")
            case "input_dispatch":
                event_id = data["event_id"]
                if (
                    record.run_id is None
                    or data.get("child_conversation_id")
                    or item.payloads
                    or result.events.get(event_id) != "MessageEvent"
                ):
                    result.observed_gaps.append(
                        f"unbound_input_dispatch:{record.sequence}"
                    )
                else:
                    inputs.observe(record.run_id, event_id)
            case "attempt_start":
                models.provider_start(item)
                models.attempt_start(record)
            case (
                "attempt_end"
                | "attempt_response"
                | "attempt_transport"
                | "attempt_usage"
                | "stream_fragment"
                | "stream_limit"
            ):
                models.attempt_record(record, item.payloads)
            case "request_end":
                models.request_end(record)
            case "operation_start" | "operation_end":
                models.operation(record)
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
                child = data.get("child_conversation_id", "")
                if not child:
                    inputs.event(record, event)
                inventory_body = event
                if legacy_projections and kind == "AgentErrorEvent":
                    projection = (
                        event_id,
                        record.run_id,
                        data.get("operation_id"),
                        _child_scope(record),
                    )
                    if (
                        projection in legacy_projections
                        and _LEGACY_TOOL_OUTCOME_FIELDS.intersection(event)
                        and "tool_outcome" in data
                        and evidence is not None
                        and witnessed.get(evidence[0]) == evidence[1]
                    ):
                        # The inline receipt binds the full event and its run.
                        legacy_projections.remove(projection)
                        inventory_body = {
                            key: value
                            for key, value in event.items()
                            if key not in _LEGACY_TOOL_OUTCOME_FIELDS
                        }
                        result.reconciled_legacy_tool_outcome_ids.append(event_id)
                result.native_events.setdefault(child, []).append(
                    (event_id, digest(encode(inventory_body)))
                )
                if kind == "Condensation" and event.get("llm_response_id"):
                    models.condensation_events.add(event_id)
                response_id = event.get("llm_response_id")
                if (
                    record.run_id is not None
                    and kind in {"ActionEvent", "MessageEvent"}
                    and response_id
                ):
                    models.native_model_events[event_id] = (response_id, record.run_id)
                children.event(record, event)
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
                    tools.action(record, event)
                    if event.get("tool_name") in {"think", "finish"}:
                        result.utility_actions.add(event_id)
                tools.event(record, event)
            case "tool_start" | "tool_result" | "tool_outcome" | "tool_late_result":
                action_id = data["action_id"]
                if action_id not in result.actions:
                    result.missing_links.add(f"action:{action_id}")
                if record.kind == "tool_start":
                    tools.start(record)
                elif record.kind == "tool_outcome":
                    tools.outcome(
                        action_id, data["event_id"], data["status"], record.run_id
                    )
                else:
                    tools.result(record, item.payloads[0])
            case "tool_batch_interrupted":
                tools.interrupt(record)
            case "model_event":
                attempt_id, event_id = data["attempt_id"], data["event_id"]
                if attempt_id not in models.response_ids:
                    result.missing_links.add(f"response:{attempt_id}")
                else:
                    models.model_events[event_id] = (
                        models.response_ids[attempt_id],
                        record.run_id,
                    )
            case "fork" | "child_operation" | "child_operation_end":
                pass
            case _:
                result.observed_gaps.append(f"unknown_record:{record.kind}")
    if legacy_projections:
        result.observed_gaps.append(_LEGACY_TOOL_OUTCOME_GAP)
    tools.finish()
    models.finish()
    children.finish()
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
