import gzip
import json
from collections.abc import Iterable, Iterator
from typing import Annotated, Any, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from openhands.agent_server.persistence.trajectory_archive import (
    ArchiveGap,
    Hash,
    Head,
    ObjectRef,
    ObjectStore,
    ObjectUnavailable,
    Seal,
    Segment,
    _check_record,
    _decompress,
    _persist,
    read_seal,
    verified_bytes,
)
from openhands.sdk.observability.trajectory_journal import (
    Journal,
    Record,
    digest,
    encode,
)


MAX_BATCH_BYTES = 4 * 1024 * 1024
MAX_BATCH_RECORDS = 128
_payload_refs = TypeAdapter(list[Hash])


@runtime_checkable
class _PinnedStore(Protocol):
    def check_pins(self, refs: Iterable[ObjectRef]) -> None: ...


class FragmentManifest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sha256: Hash
    fragments: Annotated[list[ObjectRef], Field(min_length=2, max_length=256)]


def batch_after(journal: Journal, after: int) -> tuple[bytes, int]:
    data = bytearray()
    through = after
    with journal.read(after=after) as (head, records):
        if after > head:
            raise ArchiveGap("Cloud acknowledged records missing from the spool")
        for record, payloads in records:
            row = encode({"record": record.model_dump(), "payloads": payloads}) + b"\n"
            if not data and len(row) > MAX_BATCH_BYTES:
                return row, record.sequence
            if len(data) + len(row) > MAX_BATCH_BYTES:
                break
            data.extend(row)
            through = record.sequence
            if through - after >= MAX_BATCH_RECORDS:
                break
    return bytes(data), through


def archive_prefix(conversation_id: str) -> str:
    return f"shadow/v1/{conversation_id}"


def fragment_key(conversation_id: str, checksum: str) -> str:
    return f"{archive_prefix(conversation_id)}/fragments/{checksum}"


def store_fragment(
    store: ObjectStore, conversation_id: str, checksum: str, data: bytes
) -> ObjectRef:
    if not 0 < len(data) <= MAX_BATCH_BYTES or digest(data) != checksum:
        raise ValueError("Invalid trajectory fragment")
    try:
        return _persist(store, fragment_key(conversation_id, checksum), data)
    except ObjectUnavailable as exc:
        raise OSError("Staged trajectory fragment is unavailable") from exc


def commit_fragmented(
    store: ObjectStore, conversation_id: str, first: int, manifest: bytes
) -> int:
    parsed = FragmentManifest.model_validate_json(manifest)
    fragments = parsed.fragments
    if any(
        ref.key != fragment_key(conversation_id, ref.sha256)
        or not 0 < ref.size <= MAX_BATCH_BYTES
        or (index < len(fragments) - 1 and ref.size != MAX_BATCH_BYTES)
        for index, ref in enumerate(fragments)
    ):
        raise ValueError("Invalid trajectory fragment manifest")
    try:
        data = b"".join(verified_bytes(store, ref) for ref in fragments)
    except ObjectUnavailable as exc:
        raise OSError("Staged trajectory fragment is unavailable") from exc
    if digest(data) != parsed.sha256 or data.count(b"\n") != 1:
        raise ValueError("Invalid fragmented trajectory record")
    return _commit(store, conversation_id, first, data)


def archive_through(store: ObjectStore, conversation_id: str) -> int:
    prefix = archive_prefix(conversation_id)
    head_key, marker_key = f"{prefix}/head.json", f"{prefix}/published.json"
    head, marker = _head_and_marker(store, head_key, marker_key)
    if head is None:
        return 0
    seal = read_seal(store, ObjectRef.model_validate_json(head.data))
    if seal.conversation_id != conversation_id:
        raise ArchiveGap("Archive head belongs to another conversation")
    _verify_pins(store, (segment.object for segment in seal.segments))
    if marker is None:
        _persist(store, marker_key, encode({"conversation_id": conversation_id}))
    return seal.through


def _published_head(store: ObjectStore, head_key: str) -> Head:
    head = store.head(head_key)
    if head is None:
        raise ArchiveGap("Previously acknowledged archive head is missing")
    return head


def _head_and_marker(
    store: ObjectStore, head_key: str, marker_key: str
) -> tuple[Head | None, Head | None]:
    head = store.head(head_key)
    marker = store.head(marker_key)
    if head is None and marker is not None:
        head = _published_head(store, head_key)
    return head, marker


def commit_batch(
    store: ObjectStore,
    conversation_id: str,
    first: int,
    data: bytes,
) -> int:
    if len(data) > MAX_BATCH_BYTES:
        raise ValueError("Invalid trajectory batch size")
    return _commit(store, conversation_id, first, data)


def _read_row(line: bytes, seal: Seal, sequence: int) -> tuple[Record, dict[str, Any]]:
    row = json.loads(line)
    record = Record.model_validate(row["record"])
    _check_record(record, seal, sequence)
    payloads = row["payloads"]
    if not isinstance(payloads, dict) or any(
        digest(encode(payload)) != key for key, payload in payloads.items()
    ):
        raise ValueError("Invalid trajectory payload digest")
    return record, payloads


def _verify_pins(store: ObjectStore, refs: Iterable[ObjectRef]) -> None:
    if isinstance(store, _PinnedStore):
        store.check_pins(refs)
        return
    for ref in refs:
        verified_bytes(store, ref)


def _archived_rows(
    store: ObjectStore, segment: Segment, verified: set[ObjectRef]
) -> Iterator[tuple[int, bytes]]:
    plain = _decompress(verified_bytes(store, segment.object), segment)
    lines = plain.splitlines()
    if len(lines) != segment.last - segment.first + 1:
        raise ArchiveGap("Archived trajectory range has missing or extra records")
    verified.add(segment.object)
    return enumerate(lines, segment.first)


def _verify_overlap(
    store: ObjectStore,
    previous: Seal,
    first: int,
    rows: list[bytes],
    verified: set[ObjectRef],
) -> int:
    through = min(previous.through, first + len(rows) - 1)
    for segment in previous.segments:
        if segment.last < first:
            continue
        if segment.first > through:
            break
        for sequence, archived in _archived_rows(store, segment, verified):
            if first <= sequence <= through and archived != rows[sequence - first]:
                raise ArchiveGap(
                    "Trajectory batch conflicts with the acknowledged prefix"
                )
    return max(0, through - first + 1)


def _verify_payload_refs(
    store: ObjectStore,
    previous: Seal,
    first: int,
    missing: set[str],
    verified: set[ObjectRef],
) -> None:
    for segment in reversed(previous.segments):
        if not missing:
            return
        if segment.first >= first:
            continue
        for sequence, line in _archived_rows(store, segment, verified):
            if sequence >= first:
                break
            _, payloads = _read_row(line, previous, sequence)
            missing.difference_update(payloads)
    if missing:
        raise ValueError("Missing referenced trajectory payload")


def _commit(store: ObjectStore, conversation_id: str, first: int, data: bytes) -> int:
    if first < 1 or not data or not data.endswith(b"\n"):
        raise ValueError("Invalid trajectory batch size or start")
    rows = data.splitlines()
    if len(rows) > MAX_BATCH_RECORDS:
        raise ValueError("Too many trajectory records")
    through = first + len(rows) - 1
    prefix = archive_prefix(conversation_id)
    head_key, marker_key = f"{prefix}/head.json", f"{prefix}/published.json"
    head, marker = _head_and_marker(store, head_key, marker_key)
    previous = (
        read_seal(store, ObjectRef.model_validate_json(head.data))
        if head
        else Seal(conversation_id=conversation_id, through=0, segments=[], runs={})
    )
    if previous.conversation_id != conversation_id:
        raise ArchiveGap("Archive head belongs to another conversation")

    if first > previous.through + 1:
        raise ArchiveGap("Trajectory batch leaves a sequence gap")
    verified: set[ObjectRef] = set()
    overlap = _verify_overlap(store, previous, first, rows, verified)

    runs = dict(previous.runs)
    known: set[str] = set()
    missing: set[str] = set()
    for sequence, line in enumerate(rows, first):
        record, payloads = _read_row(line, previous, sequence)
        known.update(payloads)
        missing.update(
            set(_payload_refs.validate_python(record.data.get("payload_refs", [])))
            - known
        )
        if (
            sequence > previous.through
            and record.kind in {"run_start", "run_end"}
            and record.run_id is not None
        ):
            runs[record.run_id] = record.data.get("status", "unfinished")
    _verify_payload_refs(store, previous, first, missing, verified)
    _verify_pins(
        store,
        (
            segment.object
            for segment in previous.segments
            if segment.object not in verified
        ),
    )

    if overlap == len(rows):
        if marker is None:
            _persist(store, marker_key, encode({"conversation_id": conversation_id}))
        return through
    if overlap:
        first += overlap
        data = b"\n".join(rows[overlap:]) + b"\n"
    checksum = digest(data)
    compressed = gzip.compress(data, mtime=0)
    ref = _persist(
        store,
        f"{prefix}/segments/{first:012d}-{through:012d}-{digest(compressed)}.jsonl.gz",
        compressed,
    )
    segment = Segment(first=first, last=through, object=ref, content_sha256=checksum)
    seal = Seal(
        conversation_id=conversation_id,
        through=through,
        segments=[*previous.segments, segment],
        runs=runs,
    )
    sealed = encode(seal.model_dump())
    seal_ref = _persist(
        store, f"{prefix}/seals/{through:012d}-{digest(sealed)}.json", sealed
    )
    if head is None and store.head(marker_key) is not None:
        _published_head(store, head_key)
        raise OSError("Trajectory head changed during publish")
    store.advance(head_key, head, encode(seal_ref.model_dump()))
    if marker is None:
        _persist(store, marker_key, encode({"conversation_id": conversation_id}))
    return through
