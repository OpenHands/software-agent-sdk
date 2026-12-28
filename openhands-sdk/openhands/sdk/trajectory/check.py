"""Check one trajectory capture journal for missing rows or payloads."""

import json
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

from openhands.sdk.trajectory.journal import iter_rows


class MalformedRowError(ValueError):
    """Raised when a journal row cannot be parsed or lacks required fields."""


def _parse_row(raw: bytes, pos: int) -> dict[str, Any]:
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError, RecursionError) as error:
        raise MalformedRowError(f"Malformed row at position {pos}") from error
    if not isinstance(parsed, dict):
        raise MalformedRowError(f"Malformed row at position {pos}")
    seq = parsed.get("seq")
    kind = parsed.get("kind")
    data = parsed.get("data")
    payloads = parsed.get("payloads")
    if (
        isinstance(seq, bool)
        or not isinstance(seq, int)
        or not isinstance(kind, str)
        or not isinstance(data, dict)
        or not isinstance(payloads, dict)
        or not all(isinstance(k, str) for k in payloads)
    ):
        raise MalformedRowError(f"Malformed row at position {pos}")
    return parsed


def _payload_refs(value: Any) -> Iterator[str]:
    stack: list[Any] = [value]
    while stack:
        current = stack.pop()
        if isinstance(current, dict):
            if set(current) == {"$payload"} and isinstance(current["$payload"], str):
                yield current["$payload"]
            else:
                stack.extend(reversed(current.values()))
        elif isinstance(current, list):
            stack.extend(reversed(current))


def _format_gap(seq: int, data: dict[str, Any]) -> str:
    gap_kind = data.get("kind") or "unknown"
    parts = [f"seq {seq}: capture_gap {gap_kind}"]
    if data.get("row_kind") is not None:
        parts.append(f"row_kind={data['row_kind']}")
    if data.get("error_type") is not None:
        parts.append(f"error_type={data['error_type']}")
    return " ".join(parts)


def check_rows(rows: Iterable[bytes]) -> list[str]:
    """Return one finding string per problem found in a capture's rows."""
    findings: list[str] = []
    expected_seq = 1
    seen_seqs: set[int] = set()
    known_payloads: set[str] = set()
    open_runs: dict[str, int] = {}
    open_attempts: dict[str, int] = {}
    open_tools: dict[str, int] = {}
    interrupted_tools: set[str] = set()
    saw_end = False
    last_kind: str | None = None

    for pos, raw in enumerate(rows, start=1):
        row = _parse_row(raw, pos)
        seq: int = row["seq"]
        kind: str = row["kind"]
        data: dict[str, Any] = row["data"]
        payloads: dict[str, Any] = row["payloads"]

        if seq in seen_seqs:
            findings.append(f"row {pos}: duplicate seq {seq}")
        elif seq != expected_seq:
            findings.append(f"row {pos}: seq {seq} expected {expected_seq}")
        seen_seqs.add(seq)
        expected_seq = max(expected_seq, seq + 1)

        if pos == 1 and kind != "capture_start":
            findings.append(f"seq {seq}: first row is {kind}, expected capture_start")
        elif pos > 1 and kind == "capture_start":
            findings.append(f"seq {seq}: extra capture_start")

        if saw_end:
            findings.append(f"seq {seq}: row {kind} after capture_end")
        if kind == "capture_end":
            saw_end = True

        known_payloads.update(payloads.keys())
        for ref in _payload_refs(data):
            if ref not in known_payloads:
                findings.append(f"seq {seq}: payload {ref} not found")

        if kind == "capture_gap":
            findings.append(_format_gap(seq, data))
        elif kind == "run_start":
            run_id = row.get("run_id")
            if not isinstance(run_id, str) or not run_id:
                findings.append(f"seq {seq}: {kind} missing run_id")
            else:
                prev_seq = open_runs.get(run_id)
                if prev_seq is not None:
                    findings.append(
                        f"seq {prev_seq}: run {run_id} has no end in this capture"
                    )
                open_runs[run_id] = seq
        elif kind == "run_end":
            run_id = row.get("run_id")
            if not isinstance(run_id, str) or not run_id:
                findings.append(f"seq {seq}: {kind} missing run_id")
            elif open_runs.pop(run_id, None) is None:
                findings.append(f"seq {seq}: run {run_id} has no start in this capture")
        elif kind == "attempt_start":
            attempt_id = data.get("attempt_id")
            if not isinstance(attempt_id, str) or not attempt_id:
                findings.append(f"seq {seq}: {kind} missing attempt_id")
            else:
                prev_seq = open_attempts.get(attempt_id)
                if prev_seq is not None:
                    findings.append(
                        f"seq {prev_seq}: attempt {attempt_id} "
                        "has no end in this capture"
                    )
                open_attempts[attempt_id] = seq
        elif kind == "attempt_end":
            attempt_id = data.get("attempt_id")
            if not isinstance(attempt_id, str) or not attempt_id:
                findings.append(f"seq {seq}: {kind} missing attempt_id")
            elif open_attempts.pop(attempt_id, None) is None:
                findings.append(
                    f"seq {seq}: attempt {attempt_id} has no start in this capture"
                )
        elif kind == "tool_start":
            action_id = data.get("action_id")
            if not isinstance(action_id, str) or not action_id:
                findings.append(f"seq {seq}: {kind} missing action_id")
            else:
                prev_seq = open_tools.get(action_id)
                if prev_seq is not None and action_id not in interrupted_tools:
                    findings.append(
                        f"seq {prev_seq}: tool {action_id} has no end in this capture"
                    )
                open_tools[action_id] = seq
        elif kind == "tool_result":
            action_id = data.get("action_id")
            if not isinstance(action_id, str) or not action_id:
                findings.append(f"seq {seq}: {kind} missing action_id")
            elif open_tools.pop(action_id, None) is None:
                findings.append(
                    f"seq {seq}: tool {action_id} has no start in this capture"
                )
        elif kind == "tool_batch_interrupted":
            pending = data.get("pending_action_ids")
            if isinstance(pending, list):
                interrupted_tools.update(
                    item for item in pending if isinstance(item, str)
                )

        last_kind = kind

    for run_id, start_seq in open_runs.items():
        findings.append(f"seq {start_seq}: run {run_id} has no end in this capture")
    for attempt_id, start_seq in open_attempts.items():
        findings.append(
            f"seq {start_seq}: attempt {attempt_id} has no end in this capture"
        )
    for action_id, start_seq in open_tools.items():
        if action_id not in interrupted_tools:
            findings.append(
                f"seq {start_seq}: tool {action_id} has no end in this capture"
            )

    if last_kind is None:
        findings.append("empty journal: no capture_start or capture_end")
    elif not saw_end:
        findings.append(f"no capture_end (last row is {last_kind})")

    return findings


def check_journal(path: Path) -> list[str]:
    """Read a SQLite trajectory journal and return its findings."""
    return check_rows(iter_rows(path))
