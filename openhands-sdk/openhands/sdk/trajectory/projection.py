"""Project a single trajectory v1 capture into offline OpenTelemetry spans."""

import hashlib
import json
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan
from opentelemetry.sdk.util.instrumentation import InstrumentationScope
from opentelemetry.trace import SpanContext, SpanKind, Status, StatusCode, TraceFlags
from opentelemetry.util.types import AttributeValue


_RESOURCE = Resource({"service.name": "openhands-sdk"})
_SCOPE = InstrumentationScope(__name__)
_ATTEMPT_ROWS = {"attempt_start", "attempt_response", "stream_fragment", "attempt_end"}
_TOKEN_KEYS = {
    "prompt_tokens": "input_tokens",
    "completion_tokens": "output_tokens",
    "cache_read_tokens": "cache_read_input_tokens",
    "cache_write_tokens": "cache_creation_input_tokens",
    "reasoning_tokens": "reasoning_output_tokens",
}


def _stable_id(size: int, *parts: str) -> int:
    digest = hashlib.sha256(json.dumps(parts, separators=(",", ":")).encode()).digest()
    return int.from_bytes(digest[:size], "big") or 1


def _otel_text(value: str) -> str:
    # Journal v1 permits escaped lone surrogates. Protobuf requires UTF-8.
    return (
        value if value.isascii() else value.encode("utf-8", "backslashreplace").decode()
    )


def _timestamp(value: str) -> int:
    delta = datetime.fromisoformat(value) - datetime(1970, 1, 1, tzinfo=UTC)
    return (delta // timedelta(microseconds=1)) * 1000


@dataclass
class _Operation:
    start: int
    end: int
    started: bool = False
    data: dict[str, Any] = field(default_factory=dict)
    events: list[Event] = field(default_factory=list)

    def record(self, row: dict[str, Any], timestamp: int) -> None:
        kind, data = row["kind"], row["data"]
        # seq orders the records even when the wall clock moves backwards.
        self.end = max(self.end, timestamp)
        if row["run_id"] is not None:
            self.data["run_id"] = row["run_id"]
        if kind == "stream_fragment":
            self.events.append(
                Event(
                    kind,
                    {"count": data["count"], "truncated": data["truncated"]},
                    self.end,
                )
            )
        else:
            if kind in {"attempt_start", "tool_start"}:
                self.started = True
            self.data.update(data)

    def attributes(self, payloads: dict[str, Any]) -> dict[str, AttributeValue]:
        data = self.data
        attrs: dict[str, AttributeValue] = {
            "openhands.status": data.get("status", "incomplete")
        }
        if not self.started:
            attrs["openhands.missing_start"] = True
        for key in (
            "run_id",
            "request_id",
            "attempt",
            "adapter",
            "usage_id",
            "cost_source",
        ):
            if data.get(key) is not None:
                attrs[f"openhands.{key}"] = data[key]
        if data.get("error_type"):
            attrs["error.type"] = data["error_type"]
        if data.get("cost") is not None:
            attrs["gen_ai.usage.cost"] = data["cost"]
        for key, value in (data.get("usage") or {}).items():
            if value is not None:
                attrs[f"gen_ai.usage.{_TOKEN_KEYS.get(key, key)}"] = value

        def resolve(value: Any) -> Any:
            if isinstance(value, list):
                return [resolve(item) for item in value]
            if isinstance(value, dict) and "$payload" in value:
                digest = value["$payload"]
                if digest in payloads:
                    return payloads[digest]
                attrs["openhands.missing_payload"] = True
            return value

        params = resolve(data.get("params"))
        if params and params.get("model"):
            attrs["gen_ai.request.model"] = params["model"]
        for key, attribute in (
            ("input", "lmnr.span.input"),
            ("body", "lmnr.span.output"),
            ("results", "lmnr.span.output"),
            ("instructions", "openhands.instructions"),
            ("tools", "openhands.tools"),
            ("raw_response", "openhands.raw_response"),
        ):
            if data.get(key) is not None:
                attrs[attribute] = json.dumps(resolve(data[key]), separators=(",", ":"))
        return attrs

    def span(
        self,
        identity: tuple[str, str],
        key: tuple[str, str, str],
        trace_id: int,
        payloads: dict[str, Any],
        closed: bool,
        interrupted: bool,
    ) -> ReadableSpan:
        conversation, role, identifier = key
        attrs = self.attributes(payloads)
        id_field = "attempt_id" if role == "LLM" else "action_id"
        attrs[f"openhands.{id_field}"] = identifier
        attrs["lmnr.span.type"] = role
        attrs["openhands.capture_id"] = identity[1]
        attrs["openhands.conversation_id"] = conversation
        if (
            role == "LLM"
            and attrs["openhands.status"] == "completed"
            and "body" not in self.data
        ):
            attrs["openhands.missing_response"] = True
        if interrupted:
            attrs["openhands.interrupted"] = True
        if not closed:
            attrs["openhands.capture_open"] = True
        status = (
            StatusCode.ERROR
            if attrs["openhands.status"] == "failed"
            else StatusCode.UNSET
        )
        return ReadableSpan(
            name=_otel_text(self.data.get("tool_name", role.lower())),
            context=SpanContext(
                trace_id=trace_id,
                span_id=_stable_id(8, "span", *identity, *key),
                is_remote=False,
                trace_flags=TraceFlags(TraceFlags.SAMPLED),
            ),
            resource=_RESOURCE,
            instrumentation_scope=_SCOPE,
            kind=SpanKind.CLIENT if role == "LLM" else SpanKind.INTERNAL,
            start_time=self.start,
            end_time=self.end,
            attributes={
                k: _otel_text(v) if isinstance(v, str) else v for k, v in attrs.items()
            },
            events=self.events,
            status=Status(status),
        )


def project_spans(rows: Iterable[bytes]) -> Iterator[ReadableSpan]:
    """Read one ordered capture from iter_rows or NDJSON, without exporting it.

    Group by first appearance and wait for EOF to distinguish an open capture
    from a closed capture with missing rows. Payloads may precede their uses.
    A nonempty capture must begin with capture_start carrying both IDs.
    Raise ValueError if the capture cannot be identified unambiguously.
    """
    payloads: dict[str, Any] = {}
    operations: dict[tuple[str, str, str], _Operation] = {}
    interrupted: set[tuple[str, str, str]] = set()
    closed = False
    identity: tuple[str, str] | None = None
    for encoded in rows:
        row = json.loads(encoded)
        if row["v"] != 1:
            raise ValueError("Expected trajectory protocol v1")
        kind, data = row["kind"], row["data"]
        payloads.update(row["payloads"])
        if kind == "capture_start":
            if identity is not None:
                raise ValueError("Expected a single capture")
            conversation, capture = data.get("conversation_id"), data.get("capture_id")
            if not isinstance(conversation, str) or not conversation:
                raise ValueError("capture_start requires conversation_id")
            if not isinstance(capture, str) or not capture:
                raise ValueError("capture_start requires capture_id")
            identity = conversation, capture
            continue
        if identity is None:
            raise ValueError("Expected capture_start as the first row")
        if kind == "capture_end":
            closed = True
            continue
        conversation = data.get("conversation_id", identity[0])
        if kind == "tool_batch_interrupted":
            interrupted.update(
                (conversation, "TOOL", action) for action in data["pending_action_ids"]
            )
            continue
        if kind == "tool_late_result":
            interrupted.add((conversation, "TOOL", data["action_id"]))
            continue
        if kind in _ATTEMPT_ROWS:
            role, identifier = "LLM", data["attempt_id"]
        elif kind in {"tool_start", "tool_result"}:
            role, identifier = "TOOL", data["action_id"]
        else:
            continue
        key = (conversation, role, identifier)
        timestamp = _timestamp(row["time"])
        if key not in operations:
            operations[key] = _Operation(timestamp, timestamp)
        operations[key].record(row, timestamp)

    if identity is None:
        return
    trace_id = _stable_id(16, "trace", *identity)
    for key, op in operations.items():
        yield op.span(identity, key, trace_id, payloads, closed, key in interrupted)
