import json
import sqlite3
from pathlib import Path
from uuid import uuid4

import pytest

from openhands.sdk.event import MessageEvent
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.trajectory.__main__ import main
from openhands.sdk.trajectory.capture import TrajectoryCapture
from openhands.sdk.trajectory.check import check_rows
from openhands.sdk.trajectory.journal import SPOOL_ENV


FIXTURES = Path(__file__).parents[2] / "agent_server" / "fixtures" / "trajectory"


def _row(
    seq: int,
    kind: str,
    data: dict | None = None,
    *,
    run_id: str | None = None,
    payloads: dict | None = None,
    row_id: str | None = None,
) -> bytes:
    return json.dumps(
        {
            "v": 1,
            "seq": seq,
            "id": row_id or f"id-{seq}",
            "kind": kind,
            "time": "2026-01-01T00:00:00.000000Z",
            "run_id": run_id,
            "data": data if data is not None else {},
            "payloads": payloads if payloads is not None else {},
        }
    ).encode()


def _write_journal(path: Path, raw_rows: list[tuple[int, str, object]]) -> Path:
    with sqlite3.connect(path) as db:
        db.execute(
            "CREATE TABLE rows ("
            "seq INTEGER PRIMARY KEY, id TEXT NOT NULL UNIQUE, "
            "kind TEXT NOT NULL, body BLOB NOT NULL)"
        )
        db.execute("CREATE TABLE payloads (hash TEXT PRIMARY KEY)")
        for idx, (seq, kind, body) in enumerate(raw_rows, start=1):
            db.execute(
                "INSERT INTO rows (seq, id, kind, body) VALUES (?, ?, ?, ?)",
                (seq, f"row-{idx}", kind, body),
            )
    return path


def test_check_clean_journal_exits_0_and_leaves_file_unchanged(
    tmp_path, monkeypatch, capsys
):
    spool = tmp_path / "spool"
    monkeypatch.setenv(SPOOL_ENV, str(spool))
    conversation_id = uuid4()
    capture = TrajectoryCapture.for_conversation(str(conversation_id), resumed=False)
    assert capture is not None
    capture.event(
        MessageEvent(
            source="user",
            llm_message=Message(role="user", content=[TextContent(text="hello")]),
        )
    )
    capture.close()
    (path,) = (spool / conversation_id.hex).glob("*.sqlite3")
    before = path.read_bytes()

    with pytest.raises(SystemExit) as exit_info:
        main(["check", str(path)])

    assert exit_info.value.code == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""
    assert path.read_bytes() == before


def test_check_matched_operations_and_earlier_payload_resolution():
    rows = [
        _row(1, "capture_start", {"capture_id": "c1"}),
        _row(
            2,
            "run_start",
            run_id="r1",
            payloads={"aaaa1111": {"hello": "world"}},
        ),
        _row(
            3,
            "attempt_start",
            {"attempt_id": "a1", "params": {"$payload": "aaaa1111"}},
            run_id="r1",
        ),
        _row(4, "tool_start", {"action_id": "t1", "tool_name": "echo"}, run_id="r1"),
        _row(5, "tool_result", {"action_id": "t1", "status": "completed"}, run_id="r1"),
        _row(
            6, "attempt_end", {"attempt_id": "a1", "status": "completed"}, run_id="r1"
        ),
        _row(7, "run_end", {"status": "finished"}, run_id="r1"),
        _row(8, "capture_end"),
    ]
    assert check_rows(rows) == []


def test_check_interrupted_tools_are_not_findings():
    rows = [
        _row(1, "capture_start"),
        _row(2, "tool_start", {"action_id": "t_done"}),
        _row(3, "tool_start", {"action_id": "t_pending"}),
        _row(4, "tool_result", {"action_id": "t_done", "status": "completed"}),
        _row(5, "tool_batch_interrupted", {"pending_action_ids": ["t_pending"]}),
        _row(6, "capture_end"),
    ]
    assert check_rows(rows) == []


def test_check_seq_hole_repeat_and_out_of_order():
    hole_findings = check_rows(
        [
            _row(1, "capture_start"),
            _row(3, "capture_end"),
        ]
    )
    assert len(hole_findings) == 1
    assert "3" in hole_findings[0]
    assert "2" in hole_findings[0]

    repeat_findings = check_rows(
        [
            _row(1, "capture_start"),
            _row(2, "event", {"event_id": "e1"}),
            _row(2, "capture_end"),
        ]
    )
    assert any("2" in f and "3" in f for f in repeat_findings)

    ooo_findings = check_rows(
        [
            _row(1, "capture_start"),
            _row(3, "event", {"event_id": "e1"}),
            _row(2, "capture_end"),
        ]
    )
    assert any("2" in f and "3" in f for f in ooo_findings)


def test_check_seq_repeat_and_out_of_order_do_not_flag_next_good_row():
    repeat_then_good = check_rows(
        [
            _row(1, "capture_start"),
            _row(2, "event", {"event_id": "e1"}),
            _row(3, "event", {"event_id": "e2"}),
            _row(2, "event", {"event_id": "e3"}),
            _row(4, "capture_end"),
        ]
    )
    assert repeat_then_good == ["row 4: duplicate seq 2"]

    ooo_then_good = check_rows(
        [
            _row(1, "capture_start"),
            _row(3, "event", {"event_id": "e1"}),
            _row(2, "event", {"event_id": "e2"}),
            _row(4, "capture_end"),
        ]
    )
    assert ooo_then_good == [
        "row 2: seq 3 expected 2",
        "row 3: seq 2 expected 4",
    ]


def test_check_capture_boundaries():
    no_start = check_rows(
        [
            _row(1, "event", {"event_id": "e1"}),
            _row(2, "capture_end"),
        ]
    )
    assert any("capture_start" in f for f in no_start)

    extra_start = check_rows(
        [
            _row(1, "capture_start"),
            _row(2, "capture_start"),
            _row(3, "capture_end"),
        ]
    )
    assert any("extra capture_start" in f for f in extra_start)

    no_end = check_rows(
        [
            _row(1, "capture_start"),
            _row(2, "event", {"event_id": "e1"}),
        ]
    )
    assert any("no capture_end" in f and "event" in f for f in no_end)

    after_end = check_rows(
        [
            _row(1, "capture_start"),
            _row(2, "capture_end"),
            _row(3, "event", {"event_id": "e1"}),
        ]
    )
    assert any("after capture_end" in f for f in after_end)


def test_check_unclean_reopen_reports_gap_without_extra_capture_start():
    findings = check_rows(
        [
            _row(1, "capture_start"),
            _row(2, "capture_gap", {"kind": "unclean_reopen", "error_type": None}),
            _row(3, "capture_end"),
        ]
    )
    assert findings == ["seq 2: capture_gap unclean_reopen"]


def test_check_capture_gaps_include_kind_row_kind_and_error_type():
    findings = check_rows(
        [
            _row(1, "capture_start"),
            _row(2, "capture_gap", {"kind": "spool_lost", "error_type": None}),
            _row(
                3,
                "capture_gap",
                {
                    "kind": "row_too_large",
                    "row_kind": "tool_result",
                    "error_type": None,
                },
            ),
            _row(
                4,
                "capture_gap",
                {"kind": "writer_failed", "error_type": "OSError"},
            ),
            _row(5, "capture_end"),
        ]
    )
    assert findings == [
        "seq 2: capture_gap spool_lost",
        "seq 3: capture_gap row_too_large row_kind=tool_result",
        "seq 4: capture_gap writer_failed error_type=OSError",
    ]


def test_check_missing_payload_reference():
    findings = check_rows(
        [
            _row(1, "capture_start"),
            _row(
                2,
                "event",
                {"body": {"$payload": "3f1a9999deadbeef"}},
            ),
            _row(3, "capture_end"),
        ]
    )
    assert len(findings) == 1
    assert "seq 2:" in findings[0]
    assert "3f1a9999" in findings[0]
    assert "not found" in findings[0]


def test_check_unmatched_runs_attempts_and_tools():
    findings = check_rows(
        [
            _row(1, "capture_start"),
            _row(2, "run_start", run_id="run_open"),
            _row(3, "run_end", {"status": "finished"}, run_id="run_orphan"),
            _row(4, "attempt_start", {"attempt_id": "att_open"}),
            _row(5, "attempt_end", {"attempt_id": "att_orphan", "status": "completed"}),
            _row(6, "tool_start", {"action_id": "call_open"}),
            _row(7, "tool_result", {"action_id": "call_orphan", "status": "completed"}),
            _row(8, "capture_end"),
        ]
    )
    assert any("run_open" in f and "no end" in f for f in findings)
    assert any("run_orphan" in f and "no start" in f for f in findings)
    assert any("att_open" in f and "no end" in f for f in findings)
    assert any("att_orphan" in f and "no start" in f for f in findings)
    assert any("call_open" in f and "no end" in f for f in findings)
    assert any("call_orphan" in f and "no start" in f for f in findings)


def test_check_duplicate_unclosed_starts_report_earlier_start():
    findings = check_rows(
        [
            _row(1, "capture_start"),
            _row(2, "run_start", run_id="run_dup"),
            _row(3, "run_start", run_id="run_dup"),
            _row(4, "run_end", {"status": "finished"}, run_id="run_dup"),
            _row(5, "attempt_start", {"attempt_id": "att_dup"}),
            _row(6, "attempt_start", {"attempt_id": "att_dup"}),
            _row(7, "attempt_end", {"attempt_id": "att_dup", "status": "completed"}),
            _row(8, "tool_start", {"action_id": "call_dup"}),
            _row(9, "tool_start", {"action_id": "call_dup"}),
            _row(10, "tool_result", {"action_id": "call_dup", "status": "completed"}),
            _row(11, "capture_end"),
        ]
    )
    assert findings == [
        "seq 2: run run_dup has no end in this capture",
        "seq 5: attempt att_dup has no end in this capture",
        "seq 8: tool call_dup has no end in this capture",
    ]


def test_check_missing_lifecycle_ids_report_findings():
    findings = check_rows(
        [
            _row(1, "capture_start"),
            _row(2, "run_start"),
            _row(3, "run_end", {"status": "finished"}, run_id=""),
            _row(4, "attempt_start", {}),
            _row(5, "attempt_end", {"attempt_id": "", "status": "completed"}),
            _row(6, "tool_start", {"tool_name": "echo"}),
            _row(7, "tool_result", {"status": "completed"}),
            _row(8, "capture_end"),
        ]
    )
    assert findings == [
        "seq 2: run_start missing run_id",
        "seq 3: run_end missing run_id",
        "seq 4: attempt_start missing attempt_id",
        "seq 5: attempt_end missing attempt_id",
        "seq 6: tool_start missing action_id",
        "seq 7: tool_result missing action_id",
    ]


def test_check_cli_exits_1_on_findings(tmp_path, capsys):
    journal = _write_journal(
        tmp_path / "bad.sqlite3",
        [
            (1, "capture_start", _row(1, "capture_start")),
            (2, "capture_gap", _row(2, "capture_gap", {"kind": "spool_lost"})),
        ],
    )

    with pytest.raises(SystemExit) as exit_info:
        main(["check", str(journal)])

    assert exit_info.value.code == 1
    out = capsys.readouterr().out.splitlines()
    assert out == [
        "seq 2: capture_gap spool_lost",
        "no capture_end (last row is capture_gap)",
    ]


def test_check_cli_exits_2_on_missing_sqlite_error_and_malformed_row(tmp_path, capsys):
    # Missing file
    with pytest.raises(SystemExit) as exit_info:
        main(["check", str(tmp_path / "missing.sqlite3")])
    assert exit_info.value.code == 2

    # Corrupt SQLite file
    corrupt = tmp_path / "corrupt.sqlite3"
    corrupt.write_bytes(b"not a sqlite database")
    with pytest.raises(SystemExit) as exit_info:
        main(["check", str(corrupt)])
    assert exit_info.value.code == 2

    # Malformed row: must report position, no traceback, no row content
    secret_marker = b"SENSITIVE_ROW_CONTENT_XYZ"
    malformed = _write_journal(
        tmp_path / "malformed.sqlite3",
        [
            (1, "capture_start", _row(1, "capture_start")),
            (2, "event", b"{not valid json: " + secret_marker),
        ],
    )
    capsys.readouterr()
    with pytest.raises(SystemExit) as exit_info:
        main(["check", str(malformed)])
    assert exit_info.value.code == 2
    err = capsys.readouterr().err
    assert "2" in err
    assert "Traceback" not in err
    assert "SENSITIVE_ROW_CONTENT_XYZ" not in err


@pytest.mark.parametrize(
    ("name", "bad_body"),
    [
        ("huge_int", b'{"n": ' + b"9" * 5000 + b"}"),
        ("deep_nesting", b"[" * 10000 + b"]" * 10000),
        ("text_invalid_json", "not valid json"),
        ("integer_body", 12345),
    ],
)
def test_check_cli_exits_2_on_edge_malformed_rows(tmp_path, capsys, name, bad_body):
    journal = _write_journal(
        tmp_path / f"{name}.sqlite3",
        [
            (1, "capture_start", _row(1, "capture_start")),
            (2, "event", bad_body),
        ],
    )
    with pytest.raises(SystemExit) as exit_info:
        main(["check", str(journal)])
    assert exit_info.value.code == 2
    err = capsys.readouterr().err
    assert "2" in err
    assert "Traceback" not in err


def test_check_cli_accepts_valid_json_stored_as_text(tmp_path, capsys):
    journal = _write_journal(
        tmp_path / "text_valid.sqlite3",
        [
            (1, "capture_start", _row(1, "capture_start").decode()),
            (2, "capture_end", _row(2, "capture_end").decode()),
        ],
    )
    with pytest.raises(SystemExit) as exit_info:
        main(["check", str(journal)])
    assert exit_info.value.code == 0
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_check_deeply_nested_valid_data_does_not_hit_recursion_limit():
    nested = b"[" * 1500 + b'{"$payload":"deadbeef"}' + b"]" * 1500
    raw = (
        b'{"v":1,"seq":2,"id":"id-2","kind":"event",'
        b'"time":"2026-01-01T00:00:00.000000Z","run_id":null,'
        b'"data":{"nested":' + nested + b'},"payloads":{}}'
    )
    findings = check_rows(
        [
            _row(1, "capture_start"),
            raw,
            _row(3, "capture_end"),
        ]
    )
    assert findings == ["seq 2: payload deadbeef not found"]


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("capture", []),
        ("fork", []),
        ("resumed", ["seq 2: capture_gap spool_lost"]),
    ],
)
def test_check_golden_fixtures(name, expected):
    lines = (FIXTURES / f"{name}.ndjson").read_bytes().splitlines()
    assert check_rows(lines) == expected
