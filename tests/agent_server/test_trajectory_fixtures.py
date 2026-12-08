"""Golden journals other repositories reuse; regenerate with
``OPENHANDS_UPDATE_TRAJECTORY_FIXTURES=1``."""

import hashlib
import json
import os
import re
import shutil
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from openhands.sdk.observability.trajectory_journal import SPOOL_ENV, iter_rows
from tests.sdk.observability.trajectory_support import (
    Provider,
    error_reply,
    opened,
    streamed_reply,
    text_reply,
    tool_reply,
)


FIXTURES = Path(__file__).parent / "fixtures" / "trajectory"
ENVELOPE = ["v", "seq", "id", "kind", "time", "run_id", "data", "payloads"]
TIME = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}Z")


def _references(value: Any) -> list[str]:
    if isinstance(value, dict):
        if set(value) == {"$payload"}:
            return [value["$payload"]]
        return [ref for item in value.values() for ref in _references(item)]
    if isinstance(value, list):
        return [ref for item in value for ref in _references(item)]
    return []


def check_protocol(lines: list[bytes]) -> list[dict[str, Any]]:
    """Check rows against protocol v1 without using the SDK's encoder."""
    rows = []
    stored: set[str] = set()
    for seq, line in enumerate(lines, start=1):
        assert line.endswith(b"\n") and line.count(b"\n") == 1
        row = json.loads(line)
        assert list(row) == ENVELOPE
        assert (row["v"], row["seq"]) == (1, seq)
        assert TIME.fullmatch(row["time"])
        for key, value in row["payloads"].items():
            canonical = json.dumps(
                value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode()
            assert hashlib.sha256(canonical).hexdigest() == key
            assert key not in stored
            stored.add(key)
        assert set(_references(row["data"])) <= stored
        rows.append(row)
    return rows


def _shape(rows: list[dict[str, Any]]) -> list[tuple]:
    return [
        (
            row["kind"],
            sorted(row["data"]),
            row["data"].get("kind") or row["data"].get("event_kind"),
            row["run_id"] is not None,
        )
        for row in rows
    ]


@pytest.fixture(scope="module")
def captured(tmp_path_factory) -> Iterator[dict[str, list[bytes]]]:
    tmp_path = tmp_path_factory.mktemp("trajectory")
    spool = tmp_path / "spool"
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setenv(SPOOL_ENV, str(spool))
    provider = Provider()
    conversation_id = uuid4()
    folder = spool / conversation_id.hex
    try:
        provider.script(tool_reply("hello"), error_reply(), text_reply("done"))
        with opened(provider, tmp_path, conversation_id) as conversation:
            conversation.send_message("Say hello with the echo tool.")
            conversation.run()
            fork = conversation.fork()
            fork.close()
        (first,) = folder.glob("*.sqlite3")
        captures = {"capture": [row + b"\n" for row in iter_rows(first)]}
        (forked,) = (spool / fork.id.hex).glob("*.sqlite3")
        captures["fork"] = [row + b"\n" for row in iter_rows(forked)]

        shutil.rmtree(folder)
        provider.script(streamed_reply("all done"))
        with opened(provider, tmp_path, conversation_id, stream=True) as conversation:
            conversation.send_message("Confirm.")
            conversation.run()
        (second,) = folder.glob("*.sqlite3")
        captures["resumed"] = [row + b"\n" for row in iter_rows(second)]
    finally:
        provider.close()
        monkeypatch.undo()
    yield captures


@pytest.mark.parametrize("name", ["capture", "resumed", "fork"])
def test_golden_journal(captured, name):
    fixture = FIXTURES / f"{name}.ndjson"
    if os.environ.get("OPENHANDS_UPDATE_TRAJECTORY_FIXTURES"):
        fixture.parent.mkdir(parents=True, exist_ok=True)
        fixture.write_bytes(b"".join(captured[name]))

    fresh = check_protocol(captured[name])
    golden = check_protocol(fixture.read_bytes().splitlines(keepends=True))

    assert _shape(fresh) == _shape(golden)


def test_golden_journals_cover_the_protocol():
    rows = [
        row
        for name in ("capture", "resumed", "fork")
        for row in check_protocol(
            (FIXTURES / f"{name}.ndjson").read_bytes().splitlines(keepends=True)
        )
    ]
    kinds = {row["kind"] for row in rows}
    assert {
        "capture_start",
        "capture_end",
        "capture_gap",
        "run_start",
        "run_end",
        "event",
        "attempt_start",
        "attempt_response",
        "attempt_end",
        "stream_fragment",
        "tool_start",
        "tool_result",
        "fork",
    } <= kinds
    statuses = [row["data"]["status"] for row in rows if row["kind"] == "attempt_end"]
    assert "failed" in statuses
    gaps = {row["data"]["kind"] for row in rows if row["kind"] == "capture_gap"}
    assert "spool_lost" in gaps
