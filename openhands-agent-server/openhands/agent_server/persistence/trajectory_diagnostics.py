from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from typing import Any, Literal, TypedDict

from openhands.agent_server.persistence.trajectory_archive import Coverage
from openhands.sdk.observability.trajectory_journal import Record


type DiagnosticScope = Literal["conversation", "run", "event", "attempt"]


class Diagnostic(TypedDict):
    code: str
    scope: DiagnosticScope
    ids: dict[str, str]
    detail: str


_GAPS = {
    ("incomplete", "run_id"): "unfinished_run run_start missing_runs",
    ("incomplete", "event_id"): (
        "pending_action action parent rejected_action condensation_event "
        "condensation_operation interrupted_tool_execution"
    ),
    (
        "incomplete",
        "attempt_id",
    ): "unfinished_attempt attempt response truncated_stream",
    ("incomplete", "execution_id"): "unfinished_execution execution",
    ("incomplete", "operation_id"): (
        "unfinished_operation operation operation_provider_attempt child_run "
        "child_operation_end operation_closed_with_pending_work "
        "hook_closed_with_pending_child child_closed_with_pending_runs"
    ),
    ("incomplete", "request_id"): "unfinished_request",
    ("incomplete", "ingress_ref"): "missing_inputs",
    ("incomplete", ""): "unreplayed_prefix",
    ("integrity", "run_id"): (
        "invalid_run_start invalid_run_end unregistered_runs child_run_owner "
        "unscoped_child_run"
    ),
    ("integrity", "event_id"): (
        "invalid_native_cancellation native_outcome_action invalid_committed_outcome "
        "committed_execution_owner late_worker_outcome worker_outcome "
        "duplicate_worker_outcome canonical_outcome committed_worker_result "
        "crossed_outcome committed_worker_payload unbound_worker_outcome "
        "interrupted_outcome duplicate_event invalid_tool_interruption "
        "model_event_inventory"
    ),
    ("integrity", "attempt_id"): (
        "invalid_attempt_start attempt_record_order attempt_operation_owner "
        "attempt_outside_operation invalid_delivery_mode stream_fragment_order "
        "invalid_attempt_status echo_reference"
    ),
    ("integrity", "execution_id"): (
        "duplicate_execution execution_owner duplicate_execution_result"
    ),
    ("integrity", "operation_id"): (
        "operation_run invalid_operation_start invalid_operation_end "
        "operation_outside_parent invalid_condensation_result invalid_child_operation"
    ),
    ("integrity", "request_id"): "invalid_request_end request_outside_operation",
    ("integrity", "ingress_ref"): (
        "conflicting_ingress ingress_not_user duplicate_ingress_reference "
        "unregistered_inputs conflicting_inputs conflicting_input_events"
    ),
    ("integrity", "sequence"): (
        "record_outside_run invalid_child_scope invalid_child_end "
        "unbound_input_dispatch"
    ),
    ("integrity", ""): (
        "provider_request_observation_conversation_mismatch provider_request_count "
        "provider_request_mismatch duplicate_run_identity "
        "native_event_inventory_mismatch provider_attempt_inventory_mismatch "
        "operation_inventory_mismatch "
        "child_run_inventory_mismatch ingress_input_inventory_mismatch unexpected_tail "
        "unknown_record"
    ),
    ("unverified", "run_id"): "unenumerated_runs unwitnessed_runs",
    ("unverified", "event_id"): (
        "unbound_agent_error missing_committed_cancellation missing_child_identity"
    ),
    ("unverified", "attempt_id"): "unverified_delivery_mode unsupported_options",
    ("unverified", "ingress_ref"): (
        "unresolved_cancellation unresolved_ingress untyped_ingress "
        "unresolved_ingress_run unbound_ingress_run unbound_ingress_input "
        "unproven_ingress_dispatch"
    ),
    ("unverified", ""): (
        "missing_provider_request_observation missing_provider_request_inventory "
        "unverified_provider_requests invalid_provider_census "
        "missing_capture_witness_v2 missing_external_run_inventory "
        "empty_admission_inventory missing_ingress_inventory missing_expected_through"
    ),
}
_GAP_TYPES = {
    name: (category, id_field)
    for (category, id_field), names in _GAPS.items()
    for name in names.split()
}

_EVIDENCE_ID_FIELDS = {
    kind: field
    for field, kinds in {
        "run_id": "run_start run_end",
        "event_id": "event model_event tool_result tool_late_result tool_outcome",
        "attempt_id": "attempt_start attempt_end attempt_response attempt_transport "
        "attempt_usage stream_fragment stream_limit",
        "operation_id": "operation_start operation_end child_operation "
        "child_operation_end",
        "request_id": "request_end",
        "execution_id": "tool_start",
        "gap_id": "capture_gap",
    }.items()
    for kind in kinds.split()
}
_COST_SOURCES = {
    "provider_header": "provider_header",
    "provider_usage": "provider_usage",
    "http_error_header": "http_error_header",
    "configured_token_rates": "estimate",
    "litellm_pricing": "estimate",
}


_MAX_DIAGNOSTICS_PER_SCOPE = 16


class Diagnostics:
    def __init__(self, conversation_id: str) -> None:
        self._conversation_id = conversation_id
        self.counts: Counter[str] = Counter()
        self._diagnostics: dict[
            tuple[str, str, tuple[tuple[str, str], ...], str], Diagnostic
        ] = {}
        self._capture_gaps: list[Record] = []
        self._missing_usage: set[str] = set()
        self._scoped_gaps: set[str] = set()
        self._dollar_body_usage: list[Record] = []

    def add(self, code: str, detail: str, **refs: object) -> None:
        ids = {
            key: value
            for key, value in refs.items()
            if isinstance(value, str) and value
        }
        scope: DiagnosticScope = "conversation"
        if "attempt_id" in ids:
            scope = "attempt"
        elif "event_id" in ids:
            scope = "event"
        elif "run_id" in ids:
            scope = "run"
        key = (code, scope, tuple(sorted(ids.items())), detail)
        self._diagnostics[key] = Diagnostic(
            code=code,
            scope=scope,
            ids={"conversation_id": self._conversation_id, **ids},
            detail=detail,
        )

    def scoped_gap(self, code: str, detail: str, **refs: str) -> None:
        self._scoped_gaps.add(detail)
        self.add(code, detail, **refs)

    def observe(self, record: Record) -> None:
        if record.kind == "capture_gap":
            self._capture_gaps.append(record)
        elif (
            record.kind == "attempt_usage"
            and type(version := record.data.get("evidence_version")) is int
            and version == 1
        ):
            if (
                record.data.get("cost_source") == "provider_usage"
                and record.data.get("cost_usd") == 1
            ):
                self._dollar_body_usage.append(record)
            else:
                self._usage(record)

    def _capture_gap(self, record: Record, events: dict[str, str]) -> str:
        data = record.data
        detail = f"{data.get('kind')}:{data.get('error_type')}"
        gap_id = data.get("gap_id")
        event_id = None
        code = "incomplete:capture_gap"
        if data.get("kind") == "witness":
            code = "unverified:witness_capture_gap"
        elif detail == "native_tool_outcome:LegacyEventFormat" and isinstance(
            gap_id, str
        ):
            event_id = gap_id
            category = (
                "format" if events.get(event_id) == "AgentErrorEvent" else "unverified"
            )
            code = f"{category}:legacy_tool_outcome"
        self.add(
            code,
            detail,
            gap_id=gap_id,
            event_id=event_id,
            run_id=record.run_id,
            operation_id=data.get("operation_id"),
            child_conversation_id=data.get("child_conversation_id"),
        )
        return detail

    def _usage(self, record: Record, *, corroborated: bool = False) -> None:
        data = record.data
        attempt_id = data.get("attempt_id")
        if not isinstance(attempt_id, str) or not attempt_id:
            return
        ids = dict(
            attempt_id=attempt_id,
            run_id=record.run_id,
            child_conversation_id=data.get("child_conversation_id"),
        )
        ambiguous = data.get("cost_status") == "ambiguous_responses_usage"
        if ambiguous:
            self.add(
                "cost:ambiguous_responses_usage", "ambiguous_responses_usage", **ids
            )
        malformed = data.get("malformed_body_cost")
        if isinstance(malformed, dict):
            kind, provenance = malformed.get("type"), malformed.get("source")
            if kind in (
                "string",
                "number",
                "boolean",
                "object",
                "array",
            ) and provenance in ("wire", "parsed"):
                self.add(
                    "cost:malformed_body_cost",
                    f"attempt_usage:malformed_body_cost:{provenance}:{kind}",
                    **ids,
                )
        source = data.get("cost_source")
        amount = data.get("cost_usd")
        selected = (
            _COST_SOURCES.get(source)
            if isinstance(source, str) and _is_cost(amount)
            else None
        )
        if selected == "provider_usage" and (
            ambiguous or (amount == 1 and not corroborated)
        ):
            selected = "body_observed"
        if selected:
            self.add(f"cost:{selected}", f"attempt_usage:cost_source:{source}", **ids)
        for field, provenance, code in (
            ("observed_header_cost_usd", "provider_header", "header_observed"),
            ("observed_body_cost_usd", "provider_usage", "body_observed"),
            ("estimated_cost_usd", "estimate", "estimate"),
        ):
            if selected not in (provenance, code) and _is_cost(data.get(field)):
                self.add(f"cost:{code}", f"attempt_usage:{field}", **ids)
        if data.get("usage_status") == "usage_missing":
            self._missing_usage.add(attempt_id)
            self.add("cost:usage_missing", "usage_missing", **ids)
        if data.get("malformed_header_cost") is True:
            self.add("cost:malformed_header", "attempt_usage:malformed_header", **ids)
        if not _is_cost(amount) and data.get("cost_status") is None:
            self.add("cost:unavailable", "attempt_usage:cost_unavailable", **ids)

    def _gap(self, detail: str, input_events: dict[str, str]) -> None:
        name, _, ref = detail.partition(":")
        if name in {"duplicate_evidence", "conflicting_evidence"}:
            self._evidence_gap(f"integrity:{name}", ref, detail)
            return
        if name == "child_operation":
            action, _, child = ref.partition(":")
            self.add(
                "incomplete:child_operation",
                detail,
                event_id=action,
                child_conversation_id=child,
            )
            return
        category, field = _GAP_TYPES.get(name, ("unverified", ""))
        code = f"{category}:{name}" if name in _GAP_TYPES else "unverified:unknown_gap"
        ids = {field: ref} if field and ref else {}
        if field == "ingress_ref" and (event := input_events.get(ref)):
            ids["event_id"] = event
        self.add(code, detail, **ids)

    def _evidence_gap(self, code: str, key: str, detail: str) -> None:
        kind, _, ref = key.partition(":")
        field = _EVIDENCE_ID_FIELDS.get(kind)
        if kind in ("attempt_usage", "stream_fragment"):
            ref, _, _ = ref.rpartition(":")
        self.add(code, detail, **({field: ref} if field and ref else {}))

    def inventory_mismatch(
        self,
        name: str,
        id_field: str,
        expected: Mapping[str, Sequence[tuple[Any, ...]]],
        observed: Mapping[str, Sequence[tuple[Any, ...]]],
    ) -> None:
        self._scoped_gaps.add(name)
        for child in expected.keys() | observed.keys():
            before, after = expected.get(child, ()), observed.get(child, ())
            if before == after:
                continue
            extras = {"child_conversation_id": child} if child else {}
            lhs, rhs = _rows_by_id(before), _rows_by_id(after)
            changed = {
                ref for ref in lhs.keys() | rhs.keys() if lhs.get(ref) != rhs.get(ref)
            }
            for ref in changed:
                self.add(f"integrity:{name}", name, **{id_field: ref}, **extras)
            if not changed:
                self.add(f"integrity:{name}", name, **extras)

    def report(
        self,
        comparison: dict[str, Any],
        input_events: dict[str, str],
        shadow: Coverage,
    ) -> list[Diagnostic]:
        for record in self._dollar_body_usage:
            self._usage(
                record,
                corroborated=record.sequence
                in shadow._corroborated_body_cost_sequences,
            )
        capture_details = {
            self._capture_gap(record, shadow.events) for record in self._capture_gaps
        }
        details = set(comparison["shadow_gaps"]) - capture_details - self._scoped_gaps
        details.update(comparison["ingress_gaps"])
        for field in (
            "missing_runs",
            "unregistered_runs",
            "unenumerated_runs",
            "unwitnessed_runs",
            "missing_inputs",
            "unregistered_inputs",
            "conflicting_inputs",
            "conflicting_input_events",
        ):
            details.update(f"{field}:{ref}" for ref in comparison[field])
        for detail in details:
            self._gap(detail, input_events)
        for status, category in (
            ("missing", "incomplete"),
            ("conflicting", "integrity"),
            ("unwitnessed", "unverified"),
        ):
            for key in comparison["stores"]["shadow"][status]:
                self._evidence_gap(f"{category}:{status}_shadow_evidence", key, key)
        missing = set(shadow.responses_stream_tokens_unavailable) - self._missing_usage
        owners: dict[str, set[tuple[str, str | None]]] = defaultdict(set)
        for child, rows in shadow.provider_attempts.items():
            for attempt_id, _, run in rows:
                if attempt_id in missing:
                    owners[attempt_id].add((child, run))
        for attempt_id in missing:
            scope = owners[attempt_id]
            child, run = next(iter(scope)) if len(scope) == 1 else (None, None)
            self.add(
                "cost:usage_missing",
                "usage_missing",
                attempt_id=attempt_id,
                run_id=run,
                child_conversation_id=child,
            )
        return self._bounded(
            [self._diagnostics[key] for key in sorted(self._diagnostics)]
        )

    def _bounded(self, diagnostics: list[Diagnostic]) -> list[Diagnostic]:
        kept: list[Diagnostic] = []
        seen: Counter[tuple[str, str]] = Counter()
        for diagnostic in diagnostics:
            group = (diagnostic["code"], diagnostic["scope"])
            seen[group] += 1
            if seen[group] <= _MAX_DIAGNOSTICS_PER_SCOPE:
                kept.append(diagnostic)
        for (code, scope), total in sorted(seen.items()):
            if total > _MAX_DIAGNOSTICS_PER_SCOPE:
                category = code.partition(":")[0]
                kept.append(
                    Diagnostic(
                        code=f"{category}:diagnostics_truncated",
                        scope="conversation",
                        ids={"conversation_id": self._conversation_id},
                        detail=f"{code}:{scope}:{total - _MAX_DIAGNOSTICS_PER_SCOPE}",
                    )
                )
        self.counts = Counter(diagnostic["code"] for diagnostic in diagnostics)
        self.counts.update(
            d["code"] for d in kept if d["code"].endswith(":diagnostics_truncated")
        )
        return sorted(
            kept,
            key=lambda d: (
                d["code"],
                d["scope"],
                sorted(d["ids"].items()),
                d["detail"],
            ),
        )


def _rows_by_id(rows: Sequence[tuple[Any, ...]]) -> dict[str, list[tuple[Any, ...]]]:
    index: dict[str, list[tuple[Any, ...]]] = defaultdict(list)
    for row in rows:
        if row and isinstance(row[0], str):
            index[row[0]].append(row)
    return index


def _is_cost(value: object) -> bool:
    if type(value) is int:
        return value >= 0
    return type(value) is float and 0 <= value < float("inf")
