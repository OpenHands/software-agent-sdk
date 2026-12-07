import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import asdict, dataclass, field
from heapq import heapify, heappop, heappush, nsmallest
from itertools import islice
from pathlib import PurePosixPath
from typing import Any, Literal, Self
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeInt,
    TypeAdapter,
    field_validator,
    model_validator,
)

from openhands.agent_server.persistence.trajectory_archive import (
    _OPERATION_KINDS,
    ArchiveGap,
    Coverage,
    DecodedRecord,
    Hash,
    ObjectRef,
    ObjectStore,
    ProviderInterval,
    coverage,
    read_seal,
    read_segments,
    verified_bytes,
)
from openhands.agent_server.persistence.trajectory_diagnostics import (
    Diagnostic,
    Diagnostics,
)
from openhands.agent_server.persistence.trajectory_lifecycle import (
    LifecycleSource,
    LifecycleStatus,
    read_lifecycle,
)
from openhands.agent_server.persistence.trajectory_provider_census import (
    ProviderFingerprintVersion,
    ProviderRequestObservation,
)
from openhands.sdk.observability.trajectory_journal import (
    SCHEMA_VERSION,
    Journal,
    Origin,
    Record,
    digest,
    encode,
)


class WitnessFacts(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    version: Literal[2]
    native_events: dict[str, list[tuple[str, Hash]]]
    provider_attempts: dict[str, list[tuple[str, str, str | None]]]
    operation_order: dict[str, list[str]] = Field(default_factory=dict)
    child_runs: list[str] = Field(default_factory=list)


class CandidateSource(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    source: Literal["legacy", "shadow"]
    store: str
    archive: ObjectRef


class Candidate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    conversation_id: str
    source: Literal["legacy", "shadow"]
    archive: ObjectRef
    provider_requests: list[Hash] | None = None
    provider_intervals: list[ProviderInterval] | None = None
    evidence: dict[str, Hash] = Field(default_factory=dict)
    runs: dict[str, str] = Field(default_factory=dict)
    inputs: dict[str, Hash] = Field(default_factory=dict)
    input_events: dict[str, str] = Field(default_factory=dict)
    input_dispatches: dict[str, list[str]] = Field(default_factory=dict)
    through: NonNegativeInt | None = None
    gaps: list[str] = Field(default_factory=list)
    proof_gaps: list[str] = Field(default_factory=list)
    facts: WitnessFacts | None = None


class LegacyInventory(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    conversation_id: str
    events: list[ObjectRef]
    gaps: list[str] = Field(default_factory=list)


class Admission(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    conversation_id: str
    origin: Origin
    run_ids: set[str]
    evidence: dict[str, Hash]
    externally_enumerated: bool = False
    external_run_ids: set[str] | None = None
    expected_inputs: dict[str, Hash] = Field(default_factory=dict)
    expected_through: NonNegativeInt | None = None
    expected_provider_requests: list[Hash] | None = None
    provider_request_observation: ProviderRequestObservation | None = None
    provider_census_status: Literal["invalid"] | None = Field(
        default=None, exclude_if=lambda value: value is None
    )
    witness: WitnessFacts | None = None

    @model_validator(mode="after")
    def _check_census_status(self) -> Self:
        if self.provider_census_status is not None and (
            self.expected_provider_requests is not None
            or self.provider_request_observation is not None
        ):
            raise ValueError("An invalid census cannot supply provider requests")
        return self

    @property
    def provider_fingerprint_version(self) -> ProviderFingerprintVersion:
        observation = self.provider_request_observation
        return observation.fingerprint_version if observation is not None else 1


class IngressReceipt(BaseModel):
    model_config = ConfigDict(extra="allow", frozen=True)

    conversation_id: str
    ingress_ref: str
    kind: Literal["input", "run", "launch"] | None = None
    phase: Literal[
        "requested", "dispatched", "ambiguous", "accepted", "completed", "cancelled"
    ]
    input_sha256: Hash | None = None
    run_requested: bool | None = None
    event_id: str | None = None
    run_id: str | None = None
    launch_ref: str | None = None
    capture_id: str | None = None
    author: str | None = None
    channel: str | None = None

    @field_validator(
        "conversation_id",
        "ingress_ref",
        "event_id",
        "run_id",
        "launch_ref",
        "capture_id",
    )
    @classmethod
    def _normalize_uuid(cls, value: str | None) -> str | None:
        return _identity(value) if value is not None else None


INGRESS_RECEIPTS = TypeAdapter(list[IngressReceipt])


class _ArchiveBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    conversation_id: str
    seal_ref: ObjectRef
    through: NonNegativeInt
    shadow_eligible: bool
    admission_sha256: Hash
    ingress_receipts_sha256: Hash
    decoded_sha256: Hash
    diagnostics_sha256: Hash


class ShadowInspection(_ArchiveBinding):
    schema_version: Literal[1] = 1


class DeliveryAuthorization(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    schema_version: Literal[4, 5, 6]
    conversation_id: str
    seal_ref: ObjectRef
    through: NonNegativeInt
    admission_sha256: Hash
    ingress_receipts_sha256: Hash
    decoded_sha256: Hash
    provider_requests_verified: bool
    provider_final_hop_source_sha256: Hash | None
    delivery_limitations: list[Literal["provider_request_boundary_unverified"]]
    ingress_input_dispatches_sha256: Hash
    reconciled_legacy_tool_outcomes_sha256: Hash | None = Field(
        default=None, exclude_if=lambda value: value is None
    )


class ReadableDeliveryAuthorization(_ArchiveBinding):
    schema_version: Literal[7] = 7
    verification: Literal["verified", "limited"]
    provider_requests_verified: bool
    provider_final_hop_source_sha256: Hash | None
    delivery_limitations: list[Diagnostic]
    lifecycle_status: LifecycleStatus
    lifecycle_sha256: Hash | None
    lifecycle_revision: str | None


def _identity(value: str) -> str:
    try:
        return UUID(value).hex
    except ValueError:
        return value


def _identities(values: Iterable[str]) -> set[str]:
    return {_identity(value) for value in values}


def _input_index(values: dict[str, str]) -> dict[str, str]:
    result = {_identity(key): value for key, value in values.items()}
    if len(result) != len(values):
        raise ArchiveGap("Duplicate input reference")
    return result


def read_witness(
    journal: Journal,
    origin: Origin,
    admitted_runs: set[str] | None,
) -> Admission:
    with journal.read() as (_, records):
        return read_witness_records(
            journal.conversation_id,
            (record for record, _ in records),
            origin,
            admitted_runs,
        )


def read_witness_records(
    conversation_id: str,
    records: Iterable[Record],
    origin: Origin,
    admitted_runs: set[str] | None,
) -> Admission:
    evidence = {}
    run_ids = set(admitted_runs or ())
    child_runs = set()
    native_events: dict[str, list[tuple[str, str]]] = {}
    provider_attempts: dict[str, list[tuple[str, str, str | None]]] = {}
    operations: dict[str, list[str]] = {}
    marker = None
    for sequence, record in enumerate(records, 1):
        if (
            record.conversation_id != conversation_id
            or record.schema_version != SCHEMA_VERSION
            or record.sequence != sequence
        ):
            raise ArchiveGap(f"Invalid witness record at sequence {sequence}")
        data = record.data
        if record.kind == "capture_contract":
            if data != {"version": 2} or marker is not None or record.run_id:
                raise ArchiveGap("Invalid witness capture contract")
            marker = sequence
            continue
        if record.kind == "admitted" and record.run_id is not None:
            run_ids.add(record.run_id)
            continue
        child = data.get("child_conversation_id", "")
        if record.kind == "native_event":
            native_events.setdefault(child, []).append(
                (data["event_id"], data["sha256"])
            )
            continue
        if record.kind == "provider_attempt":
            provider_attempts.setdefault(child, []).append(
                (data["attempt_id"], data["request_id"], record.run_id)
            )
            continue
        if record.kind != "receipt":
            raise ArchiveGap(f"Unexpected witness record at sequence {sequence}")
        key, checksum = data["key"], data["sha256"]
        if key in evidence:
            raise ArchiveGap(f"Duplicate witness receipt for {key}")
        evidence[key] = checksum
        if key.partition(":")[0] in _OPERATION_KINDS:
            operations.setdefault(child, []).append(key)
        if key.startswith(("run_start:", "run_end:")):
            if record.run_id is None or key.split(":", 1)[1] != record.run_id:
                raise ValueError(f"Witness receipt does not bind run {key}")
            if child:
                child_runs.add(record.run_id)
            else:
                run_ids.add(record.run_id)
    return Admission(
        conversation_id=conversation_id,
        origin=origin,
        run_ids=run_ids,
        evidence=evidence,
        externally_enumerated=admitted_runs is not None,
        external_run_ids=admitted_runs,
        witness=WitnessFacts(
            version=2,
            native_events=native_events,
            provider_attempts=provider_attempts,
            operation_order=operations,
            child_runs=sorted(child_runs),
        )
        if marker == 1
        else None,
    )


def _partial_state(report: Coverage) -> list[str]:
    gaps = [*report.observed_gaps, *report.missing_links]
    for name, statuses in (
        ("run", report.runs),
        ("request", report.requests),
        ("attempt", report.attempts),
        ("execution", report.executions),
        ("operation", report.operations),
    ):
        gaps.extend(
            f"unfinished_{name}:{key}"
            for key, status in statuses.items()
            if status == "unfinished"
        )
    gaps.extend(
        f"pending_action:{key}"
        for key, outcomes in report.actions.items()
        if not outcomes
    )
    return sorted(gaps)


def _legacy_evidence(
    store: ObjectStore,
    inventory: LegacyInventory,
) -> tuple[dict[str, str], list[str]]:
    evidence = {}
    events = {}
    gaps = list(inventory.gaps)
    directories = {PurePosixPath(ref.key).parent for ref in inventory.events}
    if len(directories) != 1 or next(iter(directories)).name.replace(
        "-", ""
    ) != inventory.conversation_id.replace("-", ""):
        raise ArchiveGap("Legacy inventory is outside the conversation directory")
    for ref in inventory.events:
        try:
            event = json.loads(verified_bytes(store, ref))
            if event["kind"] == "UnparsedEvent":
                original = event["raw_payload"]
                if (
                    original["id"] != event["id"]
                    or original["kind"] != event["original_kind"]
                ):
                    raise ValueError("Legacy wrapper identity differs")
                event = original
            event_id = event["id"]
            if PurePosixPath(ref.key).stem != event_id.replace("-", ""):
                raise ValueError("Legacy filename differs from native event identity")
            key = f"event:{event_id}"
            checksum = digest(encode(event))
            if key in evidence and evidence[key] != checksum:
                gaps.append(f"conflicting_event:{event_id}")
                continue
            events[event_id] = event
            evidence[key] = checksum
        except (ValueError, KeyError, AttributeError, TypeError) as exc:
            gaps.append(f"unverified_event:{ref.key}:{type(exc).__name__}")
    for event_id, event in events.items():
        for link in ("parent_id", "action_id"):
            parent = event.get(link)
            if (
                isinstance(parent, str)
                and parent != "__root__"
                and parent not in events
            ):
                gaps.append(f"unbound_{link}:{event_id}")
    return evidence, gaps


def verify_candidate(
    store: ObjectStore,
    source: CandidateSource,
    conversation_id: str,
    *,
    collect_provider_requests: bool = False,
    provider_fingerprint_version: ProviderFingerprintVersion = 1,
    witness_evidence: Mapping[str, str] | None = None,
) -> Candidate:
    candidate = Candidate(
        conversation_id=conversation_id,
        source=source.source,
        archive=source.archive,
    )
    try:
        if source.source == "shadow":
            seal = read_seal(store, source.archive)
            if seal.conversation_id != conversation_id:
                raise ArchiveGap("Shadow archive belongs to another conversation")
            report = coverage(
                read_segments(store, seal),
                collect_provider_requests=collect_provider_requests,
                provider_fingerprint_version=provider_fingerprint_version,
                witness_evidence=witness_evidence,
            )
            return candidate.model_copy(
                update={
                    "evidence": report.evidence,
                    "provider_requests": report.provider_requests,
                    "provider_intervals": report.provider_intervals,
                    "runs": report.runs,
                    "inputs": report.inputs,
                    "input_events": report.input_events,
                    "input_dispatches": report.input_dispatches,
                    "through": report.through,
                    "gaps": _partial_state(report),
                    "proof_gaps": sorted(set(report.proof_gaps)),
                    "facts": WitnessFacts(
                        version=2,
                        native_events=report.native_events,
                        provider_attempts=report.provider_attempts,
                        operation_order=report.operation_order,
                        child_runs=sorted(report.child_runs),
                    ),
                }
            )
        inventory = LegacyInventory.model_validate_json(
            verified_bytes(store, source.archive)
        )
        if inventory.conversation_id != conversation_id:
            raise ArchiveGap("Legacy archive belongs to another conversation")
        evidence, gaps = _legacy_evidence(store, inventory)
        return candidate.model_copy(update={"evidence": evidence, "gaps": gaps})
    except (
        ValueError,
        OSError,
        KeyError,
        TypeError,
        IndexError,
        AttributeError,
    ) as exc:
        return candidate.model_copy(
            update={"gaps": [f"unverified_archive:{type(exc).__name__}"]}
        )


@dataclass
class _AdmissionScope:
    runs: set[str]
    independent_runs: set[str]
    cancelled_runs: set[str] = field(default_factory=set)
    input_events: dict[str, str] = field(default_factory=dict)
    requested_input_dispatches: dict[str, tuple[str, str | None]] = field(
        default_factory=dict
    )
    gaps: list[str] = field(default_factory=list)


def _admission_scope(
    admission: Admission, ingress_receipts: Iterable[IngressReceipt] | None
) -> _AdmissionScope:
    witnessed = _identities(
        key.split(":", 1)[1]
        for key in admission.evidence
        if key.startswith(("run_start:", "run_end:"))
    )
    if admission.witness is not None:
        witnessed.difference_update(_identities(admission.witness.child_runs))
    external = admission.external_run_ids
    scope = _AdmissionScope(
        runs=_identities(admission.run_ids | (external or set())) | witnessed,
        independent_runs=_identities(
            admission.run_ids if external is None else external
        ),
    )
    if ingress_receipts is None:
        return scope
    conversation_id = _identity(admission.conversation_id)
    groups: dict[str, dict[str, IngressReceipt]] = {}
    conflicting_refs = set()
    for receipt in ingress_receipts:
        if receipt.conversation_id != conversation_id:
            continue
        ref = receipt.ingress_ref
        phases = groups.setdefault(ref, {})
        if receipt.phase in phases and phases[receipt.phase] != receipt:
            conflicting_refs.add(ref)
        phases[receipt.phase] = receipt

    inputs = {}
    for ref, phases in groups.items():
        if ref in conflicting_refs:
            scope.gaps.append(f"conflicting_ingress:{ref}")
            continue
        receipts = phases.values()
        run_intents = {receipt.run_requested for receipt in receipts}
        identities = (
            {receipt.kind for receipt in receipts},
            {receipt.input_sha256 for receipt in receipts},
            {receipt.event_id for receipt in receipts},
            {receipt.run_id for receipt in receipts},
            run_intents,
            {receipt.author for receipt in receipts},
            {receipt.channel for receipt in receipts},
            {receipt.launch_ref for receipt in receipts},
            {receipt.capture_id for receipt in receipts},
        )
        if any(len(values - {None}) > 1 for values in identities):
            scope.gaps.append(f"conflicting_ingress:{ref}")
            continue
        accepted, cancelled = phases.get("accepted"), phases.get("cancelled")
        ingress_kind = next(
            (receipt.kind for receipt in receipts if receipt.kind), None
        )
        if ingress_kind is None and accepted is not None:
            if accepted.launch_ref is not None:
                ingress_kind = "launch"
            elif accepted.input_sha256 is not None:
                ingress_kind = "input"
        if cancelled is not None:
            previous = accepted or phases.get("requested")
            run_id = cancelled.run_id
            if (
                previous is None
                or "completed" in phases
                or "dispatched" in phases
                or "ambiguous" in phases
                or (accepted is not None and ingress_kind != "run")
                or (
                    ingress_kind == "run"
                    and (
                        run_id is None
                        or run_id != ref
                        or previous.run_id != run_id
                        or run_id in witnessed
                    )
                )
            ):
                scope.gaps.append(f"unresolved_cancellation:{ref}")
            elif ingress_kind == "run" and run_id is not None:
                scope.cancelled_runs.add(run_id)
            continue
        if accepted is None:
            scope.gaps.append(f"unresolved_ingress:{ref}")
            continue
        if ingress_kind is None:
            scope.gaps.append(f"untyped_ingress:{ref}")
            continue
        if (
            ingress_kind in {"input", "launch"}
            and True in run_intents
            and "completed" not in phases
        ):
            scope.gaps.append(f"unresolved_ingress_run:{ref}")
        if ingress_kind == "run" and accepted.run_id != ref:
            scope.gaps.append(f"unbound_ingress_run:{ref}")
        if accepted.run_id is not None:
            scope.runs.add(accepted.run_id)
            scope.independent_runs.add(accepted.run_id)
        if ingress_kind == "input" or accepted.input_sha256 is not None:
            if accepted.input_sha256 is None or accepted.event_id is None:
                scope.gaps.append(f"unbound_ingress_input:{ref}")
                continue
            inputs[ref] = accepted.input_sha256
            scope.input_events[ref] = accepted.event_id
            if True in run_intents and ingress_kind in {"input", "launch"}:
                claimed_run = next(
                    (receipt.run_id for receipt in receipts if receipt.run_id), None
                )
                scope.requested_input_dispatches[ref] = (
                    accepted.event_id,
                    claimed_run,
                )
    if inputs != _input_index(admission.expected_inputs):
        scope.gaps.append("ingress_input_inventory_mismatch")
    scope.runs.difference_update(scope.cancelled_runs)
    return scope


def _verified_ingress_dispatches(
    scope: _AdmissionScope, input_dispatches: dict[str, list[str]]
) -> dict[str, str]:
    observed = {
        _identity(event_id): (_identities(run_ids) & scope.runs)
        for event_id, run_ids in input_dispatches.items()
    }
    verified = {}
    for ref, (event_id, run_id) in scope.requested_input_dispatches.items():
        runs = observed.get(event_id, set())
        if run_id is not None:
            runs = runs & {run_id}
        if runs:
            verified[ref] = min(runs)
    return verified


def _unwitnessed_runs(admission: Admission, run_ids: set[str]) -> list[str]:
    starts = _identities(
        key.split(":", 1)[1]
        for key in admission.evidence
        if key.startswith("run_start:")
    )
    ends = _identities(
        key.split(":", 1)[1] for key in admission.evidence if key.startswith("run_end:")
    )
    return sorted(run_ids - (starts & ends))


_PROVIDER_BOUNDARY_UNVERIFIED = "provider_request_boundary_unverified"


def _provider_observation_gap(admission: Admission) -> str | None:
    if admission.provider_census_status == "invalid":
        return "invalid_provider_census"
    observation = admission.provider_request_observation
    if observation is None:
        if admission.expected_provider_requests is not None:
            return "missing_provider_request_observation"
        return None
    if _identity(observation.conversation_id) != _identity(admission.conversation_id):
        return "provider_request_observation_conversation_mismatch"
    if admission.expected_provider_requests is None:
        return "missing_provider_request_inventory"
    return None


def _has_provider_final_hop(admission: Admission) -> bool:
    observation = admission.provider_request_observation
    return observation is not None and observation.boundary == "provider_final_hop"


def _provider_census_gap(
    expected: list[str],
    observed: list[ProviderInterval] | None,
    *,
    allow_tail: bool = False,
) -> str | None:
    if observed is None:
        return "unverified_provider_requests"
    if len(observed) < len(expected) or (
        not allow_tail and len(observed) != len(expected)
    ):
        return f"provider_request_count:{len(observed)}/{len(expected)}"
    by_start: list[tuple[int, int, str]] = []
    for interval in observed:
        if interval.end is None or interval.start >= interval.end:
            return "unverified_provider_requests"
        by_start.append((interval.start, interval.end, interval.digest))
    by_start.sort()
    pending = [(end, i) for i, (_, end, _) in enumerate(by_start)]
    heapify(pending)
    available: dict[str, list[tuple[int, int]]] = defaultdict(list)
    consumed: set[int] = set()
    next_start = 0
    for position, signature in enumerate(expected, 1):
        while pending[0][1] in consumed:
            heappop(pending)
        earliest_end = pending[0][0]
        while next_start < len(by_start) and by_start[next_start][0] <= earliest_end:
            _, end, digest_ = by_start[next_start]
            heappush(available[digest_], (end, next_start))
            next_start += 1
        choices = available[signature]
        if not choices:
            return f"provider_request_mismatch:{position}"
        # Matching the earliest end leaves the fewest constraints on later requests.
        _, index = heappop(choices)
        consumed.add(index)
    return None


_MAX_PROVIDER_LOCATORS = 16


def _provider_count_locators(
    expected: list[str], observed: list[ProviderInterval]
) -> dict[str, str]:
    balance = Counter(expected)
    balance.subtract(interval.digest for interval in observed)
    expected_positions = islice(
        (i for i, request in enumerate(expected, 1) if balance[request] > 0),
        _MAX_PROVIDER_LOCATORS,
    )
    observed_sequences = nsmallest(
        _MAX_PROVIDER_LOCATORS,
        {interval.start for interval in observed if balance[interval.digest] < 0},
    )
    locators = {
        "expected_positions": ",".join(map(str, expected_positions)),
        "observed_sequences": ",".join(map(str, observed_sequences)),
    }
    return {key: value for key, value in locators.items() if value}


def compare(
    admission: Admission,
    shadow: Coverage,
    legacy: Candidate | None,
    *,
    ingress_receipts: Iterable[IngressReceipt] | None = None,
    _diagnostics: Diagnostics | None = None,
) -> dict[str, Any]:
    diagnostics = _diagnostics or Diagnostics(admission.conversation_id)
    scope = _admission_scope(admission, ingress_receipts)
    verified = {"shadow": shadow.evidence, "legacy": legacy.evidence if legacy else {}}
    stores = {
        name: {
            "missing": sorted(admission.evidence.keys() - evidence.keys()),
            "conflicting": sorted(
                key
                for key in admission.evidence.keys() & evidence.keys()
                if admission.evidence[key] != evidence[key]
            ),
            "unwitnessed": sorted(evidence.keys() - admission.evidence.keys()),
        }
        for name, evidence in verified.items()
    }
    shadow_runs = _identities(shadow.runs.keys() - shadow.child_runs)
    missing = sorted(scope.runs - shadow_runs)
    unregistered = sorted(shadow_runs - scope.runs)
    unenumerated = sorted(scope.runs - scope.independent_runs)
    gaps = _partial_state(shadow) + shadow.proof_gaps
    expected_requests = admission.expected_provider_requests
    request_gap = (
        _provider_census_gap(expected_requests, shadow.provider_intervals)
        if expected_requests is not None
        else None
    )
    if (
        request_gap is not None
        and request_gap.startswith("provider_request_count:")
        and expected_requests is not None
        and shadow.provider_intervals is not None
    ):
        diagnostics.scoped_gap(
            "integrity:provider_request_count",
            request_gap,
            **_provider_count_locators(expected_requests, shadow.provider_intervals),
        )
    provider_gaps = (_provider_observation_gap(admission), request_gap)
    gaps.extend(gap for gap in provider_gaps if gap is not None)
    has_final_hop = _has_provider_final_hop(admission)
    provider_requests_verified = has_final_hop and not any(provider_gaps)
    limitations = (
        [_PROVIDER_BOUNDARY_UNVERIFIED]
        if not has_final_hop and not any(provider_gaps)
        else []
    )
    if not has_final_hop:
        diagnostics.add(
            "unverified:provider_request_boundary_unverified",
            _PROVIDER_BOUNDARY_UNVERIFIED,
        )
    if len(_identities(shadow.runs)) != len(shadow.runs):
        gaps.append("duplicate_run_identity")
    if admission.witness is None:
        gaps.append("missing_capture_witness_v2")
    else:
        if admission.witness.native_events != shadow.native_events:
            gaps.append("native_event_inventory_mismatch")
            diagnostics.inventory_mismatch(
                "native_event_inventory_mismatch",
                "event_id",
                admission.witness.native_events,
                shadow.native_events,
            )
        if admission.witness.provider_attempts != shadow.provider_attempts:
            gaps.append("provider_attempt_inventory_mismatch")
            diagnostics.inventory_mismatch(
                "provider_attempt_inventory_mismatch",
                "attempt_id",
                admission.witness.provider_attempts,
                shadow.provider_attempts,
            )
        if admission.witness.operation_order != shadow.operation_order:
            gaps.append("operation_inventory_mismatch")
        if set(admission.witness.child_runs) != shadow.child_runs:
            gaps.append("child_run_inventory_mismatch")
    if not admission.externally_enumerated or admission.external_run_ids is None:
        gaps.append("missing_external_run_inventory")
    if not (scope.runs or admission.expected_inputs):
        gaps.append("empty_admission_inventory")
    if admission.expected_inputs and ingress_receipts is None:
        gaps.append("missing_ingress_inventory")
    expected_inputs = _input_index(admission.expected_inputs)
    inputs = _input_index(shadow.inputs)
    missing_inputs = sorted(expected_inputs.keys() - inputs.keys())
    unregistered_inputs = (
        sorted(inputs.keys() - expected_inputs.keys())
        if ingress_receipts is not None
        else []
    )
    conflicting_inputs = sorted(
        key
        for key in expected_inputs.keys() & inputs.keys()
        if expected_inputs[key] != inputs[key]
    )
    if admission.expected_through is None:
        gaps.append("missing_expected_through")
    elif shadow.through < admission.expected_through:
        gaps.append(f"unreplayed_prefix:{shadow.through}/{admission.expected_through}")
    elif shadow.through > admission.expected_through:
        gaps.append(f"unexpected_tail:{shadow.through}/{admission.expected_through}")
    unwitnessed_runs = _unwitnessed_runs(admission, scope.runs)
    input_events = _input_index(
        {ref: _identity(id_) for ref, id_ in shadow.input_events.items()}
    )
    conflicting_input_events = sorted(
        ref
        for ref, event_id in scope.input_events.items()
        if input_events.get(ref) != event_id
    )
    ingress_dispatches = _verified_ingress_dispatches(scope, shadow.input_dispatches)
    ingress_gaps = set(scope.gaps) | {
        f"unproven_ingress_dispatch:{ref}"
        for ref in scope.requested_input_dispatches.keys() - ingress_dispatches.keys()
    }
    report = {
        "conversation_id": admission.conversation_id,
        "origin": admission.origin,
        "externally_enumerated": admission.externally_enumerated,
        "provider_request_observation": (
            admission.provider_request_observation.model_dump(exclude_unset=True)
            if admission.provider_request_observation
            else None
        ),
        "provider_requests_verified": provider_requests_verified,
        "delivery_limitations": limitations,
        "provider_request_fingerprint_base_fields": [
            "model",
            "input_key",
            "input",
            "tools",
        ],
        "missing_runs": missing,
        "unregistered_runs": unregistered,
        "unenumerated_runs": unenumerated,
        "unwitnessed_runs": unwitnessed_runs,
        "cancelled_runs": sorted(scope.cancelled_runs),
        "missing_inputs": missing_inputs,
        "unregistered_inputs": unregistered_inputs,
        "conflicting_inputs": conflicting_inputs,
        "conflicting_input_events": conflicting_input_events,
        "ingress_gaps": sorted(ingress_gaps),
        "ingress_input_dispatches": ingress_dispatches,
        "stores": stores,
        "legacy_gaps": legacy.gaps if legacy else ["archive missing"],
        "shadow_gaps": sorted(set(gaps)),
        "shadow_eligible": (
            not (
                missing
                or unregistered
                or unenumerated
                or unwitnessed_runs
                or missing_inputs
                or unregistered_inputs
                or conflicting_inputs
                or conflicting_input_events
                or ingress_gaps
                or gaps
                or any(stores["shadow"].values())
            )
        ),
        "shadow": {
            **asdict(shadow),
            "provider_requests": shadow.provider_requests,
            "child_runs": sorted(shadow.child_runs),
            "missing_links": sorted(shadow.missing_links),
            "utility_actions": sorted(shadow.utility_actions),
        },
    }
    tags = diagnostics.report(report, {**scope.input_events, **input_events}, shadow)
    report["shadow"].pop("_corroborated_body_cost_sequences")
    report["shadow_diagnostics"] = tags
    report["shadow_diagnostic_counts"] = dict(
        sorted(Counter(tag["code"] for tag in tags).items())
    )
    return report


def compare_verified_archive(
    store: ObjectStore,
    seal_ref: ObjectRef,
    admission_bytes: bytes | None = None,
    legacy: Candidate | None = None,
    *,
    ingress_receipt_bytes: bytes | None = None,
    lifecycle_source: LifecycleSource | None = None,
    lifecycle_bytes: bytes | None = None,
    save_lifecycle: Callable[[bytes | None], None] | None = None,
    expect_deleted: bool = False,
    strict: bool = False,
) -> dict[str, Any]:
    seal = read_seal(store, seal_ref)
    admission = (
        Admission.model_validate_json(admission_bytes)
        if admission_bytes is not None
        else Admission(
            conversation_id=seal.conversation_id,
            origin="unknown",
            run_ids=set(),
            evidence={},
        )
    )
    ingress = (
        INGRESS_RECEIPTS.validate_json(ingress_receipt_bytes)
        if ingress_receipt_bytes is not None
        else None
    )
    if seal.conversation_id != admission.conversation_id:
        raise ArchiveGap("Admission and archive conversation IDs differ")
    if (observed := admission.provider_request_observation) is not None and _identity(
        observed.conversation_id
    ) != _identity(seal.conversation_id):
        raise ArchiveGap("Provider observation and archive conversation IDs differ")
    if ingress and not any(
        receipt.conversation_id == _identity(seal.conversation_id)
        for receipt in ingress
    ):
        raise ArchiveGap("Ingress receipts and archive conversation IDs differ")
    checksum = hashlib.sha256(
        encode({"seal": seal.model_dump(), "seal_ref": seal_ref.model_dump()}) + b"\n"
    )
    diagnostics = Diagnostics(admission.conversation_id)

    def decoded_records() -> Iterator[DecodedRecord]:
        for item in read_segments(store, seal):
            checksum.update(
                encode({"record": item.record.model_dump(), "payloads": item.payloads})
                + b"\n"
            )
            diagnostics.observe(item.record)
            yield item

    shadow = coverage(
        decoded_records(),
        collect_provider_requests=admission.expected_provider_requests is not None,
        provider_fingerprint_version=admission.provider_fingerprint_version,
        witness_evidence=admission.evidence if admission.witness is not None else None,
        allow_conflicting_evidence=True,
    )
    lifecycle = read_lifecycle(seal.conversation_id, lifecycle_source, lifecycle_bytes)
    if expect_deleted and lifecycle.status != "present":
        raise ArchiveGap("Expected a published conversation deletion marker")
    if admission_bytes is None:
        diagnostics.add("unverified:missing_admission", "missing_admission")
    if ingress_receipt_bytes is None:
        diagnostics.add(
            "unverified:missing_ingress_receipts", "missing_ingress_receipts"
        )
    if lifecycle.status == "unchecked":
        diagnostics.add(
            "unverified:conversation_lifecycle_unchecked",
            "conversation_lifecycle_unchecked",
        )
    elif lifecycle.status == "present":
        diagnostics.add("lifecycle:conversation_deleted", "conversation_deleted")
    report = compare(
        admission, shadow, legacy, ingress_receipts=ingress, _diagnostics=diagnostics
    )
    report["shadow_archive"] = {
        "watermark": seal.through,
        "segments": len(seal.segments),
        "bytes": seal_ref.size + sum(segment.object.size for segment in seal.segments),
    }
    inspection = ShadowInspection(
        conversation_id=seal.conversation_id,
        seal_ref=seal_ref,
        through=seal.through,
        shadow_eligible=report["shadow_eligible"],
        admission_sha256=digest(admission_bytes or b""),
        ingress_receipts_sha256=digest(ingress_receipt_bytes or b"[]"),
        decoded_sha256=checksum.hexdigest(),
        diagnostics_sha256=digest(encode(report["shadow_diagnostics"])),
    )
    report["shadow_inspection"] = inspection.model_dump()
    observation = admission.provider_request_observation
    legacy_outcomes = shadow.reconciled_legacy_tool_outcome_ids
    authorization_version: Literal[4, 5, 6] = 4
    if legacy_outcomes:
        authorization_version = 6
    elif shadow.has_committed_tool_outcomes:
        authorization_version = 5
    provider_digest = (
        observation.source_sha256
        if observation is not None and report["provider_requests_verified"]
        else None
    )
    strict_authorization = (
        DeliveryAuthorization(
            schema_version=authorization_version,
            conversation_id=seal.conversation_id,
            seal_ref=seal_ref,
            through=seal.through,
            admission_sha256=inspection.admission_sha256,
            ingress_receipts_sha256=inspection.ingress_receipts_sha256,
            decoded_sha256=inspection.decoded_sha256,
            provider_requests_verified=report["provider_requests_verified"],
            provider_final_hop_source_sha256=provider_digest,
            delivery_limitations=report["delivery_limitations"],
            ingress_input_dispatches_sha256=digest(
                encode(report["ingress_input_dispatches"])
            ),
            reconciled_legacy_tool_outcomes_sha256=(
                digest(encode(sorted(legacy_outcomes))) if legacy_outcomes else None
            ),
        ).model_dump()
        if report["shadow_eligible"] and lifecycle.status != "present"
        else None
    )
    report["strict_delivery_authorization"] = strict_authorization
    if strict:
        report["delivery_authorization"] = strict_authorization
    else:
        report["delivery_limitations"] = report["shadow_diagnostics"]
        verified = (
            report["shadow_eligible"]
            and report["provider_requests_verified"]
            and ingress is not None
            and lifecycle.status == "absent"
        )
        report["delivery_authorization"] = ReadableDeliveryAuthorization(
            **inspection.model_dump(exclude={"schema_version"}),
            verification="verified" if verified else "limited",
            provider_requests_verified=report["provider_requests_verified"],
            provider_final_hop_source_sha256=provider_digest,
            delivery_limitations=report["delivery_limitations"],
            lifecycle_status=lifecycle.status,
            lifecycle_sha256=digest(lifecycle.marker)
            if lifecycle.marker is not None
            else None,
            lifecycle_revision=lifecycle.revision,
        ).model_dump()
    if save_lifecycle is not None:
        save_lifecycle(lifecycle.marker)
    return report


def select(
    admission: Admission,
    candidates: list[Candidate],
    *,
    ingress_receipts: Iterable[IngressReceipt] | None = None,
) -> tuple[Candidate | None, str]:
    if any(item.conversation_id != admission.conversation_id for item in candidates):
        raise ValueError("Candidate belongs to another conversation")
    scope = _admission_scope(admission, ingress_receipts)
    if scope.gaps:
        return None, "unresolved_ingress"
    if _unwitnessed_runs(admission, scope.runs) or (
        admission.externally_enumerated and scope.runs - scope.independent_runs
    ):
        return None, "missing_admitted_runs"
    if not admission.evidence:
        return None, "missing_verified_evidence"
    expected_inputs = _input_index(admission.expected_inputs)

    def covers_scope(item: Candidate) -> bool:
        finished = _identities(
            run_id for run_id, status in item.runs.items() if status != "unfinished"
        )
        input_events = _input_index(
            {ref: _identity(event_id) for ref, event_id in item.input_events.items()}
        )
        return (
            admission.evidence.items() <= item.evidence.items()
            and expected_inputs.items() <= _input_index(item.inputs).items()
            and scope.input_events.items() <= input_events.items()
            and (
                admission.expected_through is None
                or (
                    item.through is not None
                    and item.through >= admission.expected_through
                )
            )
            and not scope.cancelled_runs.intersection(_identities(item.runs))
            and scope.runs <= finished
            and _covers_provider_census(item, admission)
            and _covers_witness_prefix(item, admission.witness)
        )

    compatible = [
        item
        for item in candidates
        if all(
            item.evidence[key] == admission.evidence[key]
            for key in item.evidence.keys() & admission.evidence.keys()
        )
    ]
    verified = sorted(
        (item for item in compatible if not item.gaps and covers_scope(item)),
        key=lambda item: (
            item.source != "legacy",
            item.archive.key,
            item.archive.sha256,
        ),
    )
    if not verified:
        return None, "missing_verified_evidence"
    for item in verified:
        if all(other.evidence.items() <= item.evidence.items() for other in compatible):
            exact = (
                admission.expected_through is not None
                and item.through == admission.expected_through
                and _identities(
                    item.runs.keys() - set(item.facts.child_runs if item.facts else ())
                )
                == scope.runs
                and _input_index(item.inputs) == expected_inputs
                and admission.externally_enumerated
                and admission.external_run_ids is not None
                and (not admission.expected_inputs or ingress_receipts is not None)
                and admission.witness is not None
                and item.facts == admission.witness
                and not item.proof_gaps
                and _verified_ingress_dispatches(scope, item.input_dispatches).keys()
                == scope.requested_input_dispatches.keys()
            )
            if not exact:
                return item, "recoverable_prefix"
            if _has_provider_final_hop(admission):
                return item, "verified"
            return item, "verified_with_limitations"
    return None, "conflicting_or_incomparable_evidence"


def _covers_provider_census(candidate: Candidate, admission: Admission) -> bool:
    if _provider_observation_gap(admission) is not None:
        return False
    expected = admission.expected_provider_requests
    if expected is None:
        return True
    intervals, through = candidate.provider_intervals, admission.expected_through
    if intervals is not None and through is not None:
        intervals = [interval for interval in intervals if interval.start <= through]
    return _provider_census_gap(expected, intervals, allow_tail=through is None) is None


def _covers_witness_prefix(candidate: Candidate, witness: WitnessFacts | None) -> bool:
    if witness is None or candidate.source == "legacy":
        return True
    facts = candidate.facts
    if facts is None or candidate.proof_gaps:
        return False
    return (
        all(
            list_ == facts.native_events.get(scope, [])[: len(list_)]
            for scope, list_ in witness.native_events.items()
        )
        and all(
            list_ == facts.provider_attempts.get(scope, [])[: len(list_)]
            for scope, list_ in witness.provider_attempts.items()
        )
        and all(
            list_ == facts.operation_order.get(scope, [])[: len(list_)]
            for scope, list_ in witness.operation_order.items()
        )
        and set(witness.child_runs) <= set(facts.child_runs)
    )
