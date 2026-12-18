import json
from contextlib import closing
from pathlib import Path
from uuid import uuid4

import pytest
from opentelemetry.exporter.otlp.proto.common.trace_encoder import encode_spans
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.trace import StatusCode

from openhands.sdk.trajectory.journal import SPOOL_ENV, iter_rows, rejected
from openhands.sdk.trajectory.projection import project_spans
from tests.sdk.trajectory.support import (
    Provider,
    journals,
    opened,
    text_reply,
    tool_reply,
)


FIXTURES = Path(__file__).parents[2] / "agent_server" / "fixtures" / "trajectory"


def _rows(name="capture"):
    return (FIXTURES / f"{name}.ndjson").read_bytes().splitlines()


def _attrs(span: ReadableSpan):
    assert span.attributes is not None
    return span.attributes


def _ids(spans):
    return [(s.context.trace_id, s.context.span_id) for s in spans]


def test_projects_a_local_conversation_without_changing_the_journal(
    tmp_path, monkeypatch
):
    spool = tmp_path / "spool"
    monkeypatch.setenv(SPOOL_ENV, str(spool))
    conversation_id = uuid4()
    with closing(Provider()) as provider:
        provider.script(tool_reply("hello"), text_reply("done"))
        with opened(provider, tmp_path, conversation_id) as conversation:
            conversation.send_message("Say hello.")
            conversation.run()

    (journal,) = journals(spool, conversation_id)
    original = list(iter_rows(journal))
    spans = list(project_spans(iter_rows(journal)))
    assert [s.name for s in spans] == ["llm", "echo", "llm"]
    assert all("openhands.capture_open" not in _attrs(s) for s in spans)
    assert list(iter_rows(journal)) == original


def test_golden_capture_replays_as_exportable_spans():
    spans = list(project_spans(iter(_rows())))
    first, tool, failed, retry = spans
    ids = _ids(spans)
    assert ids == _ids(project_spans(_rows()))
    assert len({trace for trace, _ in ids}) == 1
    assert len({sid for _, sid in ids}) == 4
    assert all(trace and sid for trace, sid in ids)
    encoded = encode_spans(spans).resource_spans[0].scope_spans[0].spans
    assert len(encoded) == 4
    assert encoded[0].start_time_unix_nano == 1796751840145650000
    assert encoded[0].end_time_unix_nano > encoded[0].start_time_unix_nano

    attrs = _attrs(first)
    assert attrs["lmnr.span.type"] == "LLM"
    assert attrs["gen_ai.request.model"] == "gpt-4o-mini"
    assert attrs["gen_ai.usage.input_tokens"] == 11
    assert attrs["gen_ai.usage.output_tokens"] == 3
    assert attrs["gen_ai.usage.cost"] == 0.00000345
    assert attrs["openhands.cost_source"] == "usage_or_pricing"
    assert "choices" in json.loads(str(attrs["lmnr.span.output"]))

    assert tool.name == "echo"
    assert _attrs(tool)["lmnr.span.type"] == "TOOL"
    result = json.loads(str(_attrs(tool)["lmnr.span.output"]))[0]
    assert result["action_id"] == _attrs(tool)["openhands.action_id"]

    error, success = _attrs(failed), _attrs(retry)
    assert failed.status.status_code == StatusCode.ERROR
    assert error["error.type"] == "InternalServerError"
    assert "gen_ai.usage.cost" not in error
    assert error["openhands.request_id"] == success["openhands.request_id"]
    assert error["openhands.attempt_id"] != success["openhands.attempt_id"]
    assert success["openhands.attempt"] == 2
    assert success["openhands.cost_source"] == "provider_header"
    assert success["openhands.status"] == "completed"
    messages = json.loads(str(success["lmnr.span.input"]))
    assert messages[1]["content"][0]["text"] == "Say hello with the echo tool."


def test_streamed_attempt_and_fork():
    (span,) = project_spans(_rows("resumed"))
    assert _attrs(span)["gen_ai.usage.cost"] == 0.0007
    (event,) = span.events
    assert event.name == "stream_fragment"
    assert event.attributes == {"count": 5, "truncated": False}
    for fork_span in project_spans(_rows("fork")):
        assert _attrs(fork_span).get("lmnr.span.type") not in ("LLM", "TOOL")


def test_fragment_only_attempt_preserves_identity():
    rows = _rows("resumed")
    fragment = next(row for row in rows if json.loads(row)["kind"] == "stream_fragment")
    (span,) = project_spans([rows[0], fragment])

    assert _ids([span]) == _ids(project_spans(rows))
    attrs = _attrs(span)
    assert attrs["openhands.attempt_id"] == json.loads(fragment)["data"]["attempt_id"]
    assert attrs["openhands.missing_start"] is True
    assert attrs["openhands.status"] == "incomplete"


@pytest.mark.parametrize("field", ["conversation_id", "capture_id"])
def test_ids_include_capture_identity(field):
    rows = _rows()
    original = _ids(project_spans(rows))
    start = json.loads(rows[0])
    start["data"][field] = "a" * 32
    rows[0] = json.dumps(start).encode()
    changed = _ids(project_spans(rows))
    assert original[0][0] != changed[0][0]
    assert {sid for _, sid in original}.isdisjoint(sid for _, sid in changed)


def _row(kind, seq, **data):
    return json.dumps(
        {
            "kind": kind,
            "seq": seq,
            "id": str(seq),
            "v": 1,
            "time": f"2026-12-08T18:00:{seq:02d}Z",
            "data": data,
            "payloads": {},
            "run_id": None,
        }
    ).encode()


def test_interleaved_tools_scoped_to_child_conversation():
    rows = [
        _rows()[0],
        _row("tool_start", 2, action_id="a", tool_name="parent"),
        _row("tool_start", 3, action_id="a", tool_name="child", conversation_id="c"),
        _row(
            "tool_result",
            4,
            action_id="a",
            conversation_id="c",
            status="failed",
            error_type="ValueError",
        ),
        _row("tool_result", 5, action_id="a", status="completed", results=[]),
        _row("capture_end", 6),
    ]
    spans = {s.name: s for s in project_spans(rows)}
    assert spans["child"].status.status_code == StatusCode.ERROR
    assert _attrs(spans["parent"])["openhands.status"] == "completed"
    assert len(set(_ids(spans.values()))) == 2


def test_open_capture_missing_payload_and_cancelled_attempt():
    rows = [
        _rows()[0],
        _row("attempt_start", 2, attempt_id="a", input=[{"$payload": "missing"}]),
        _row("attempt_end", 3, attempt_id="a", status="cancelled", cost=0),
        _row("tool_start", 4, action_id="a", tool_name="unfinished"),
    ]
    attempt, tool = project_spans(rows)
    assert _attrs(attempt)["openhands.status"] == "cancelled"
    assert _attrs(attempt)["gen_ai.usage.cost"] == 0
    assert _attrs(attempt)["openhands.missing_payload"] is True
    assert _attrs(tool)["openhands.status"] == "incomplete"
    assert _attrs(tool)["openhands.capture_open"] is True
    assert tool.status.status_code == StatusCode.UNSET
    assert _ids([tool])[0] != _ids([attempt])[0]


def test_missing_start_preserves_result_and_id():
    rows = _rows()
    complete = list(project_spans(rows))
    partial = list(
        project_spans(r for r in rows if json.loads(r)["kind"] != "tool_start")
    )
    assert _ids(partial) == _ids(complete)
    assert _attrs(partial[1])["openhands.missing_start"] is True
    assert "openhands.missing_start" not in _attrs(complete[1])
    assert (
        _attrs(partial[1])["lmnr.span.output"]
        == _attrs(complete[1])["lmnr.span.output"]
    )


def test_surrogates_are_escaped_at_the_otlp_boundary():
    rows = [
        _rows()[0],
        _row("tool_start", 2, action_id="a", tool_name="回声\ud800"),
        _row("tool_result", 3, action_id="a", status="failed", error_type="E\udfff"),
        _row("attempt_start", 4, attempt_id="b", usage_id="agent\ud800"),
    ]
    spans = list(project_spans(rows))
    encoded = encode_spans(spans).resource_spans[0].scope_spans[0].spans
    assert encoded[0].name == "回声\\ud800"
    assert _attrs(spans[0])["error.type"] == r"E\udfff"
    assert _attrs(spans[1])["openhands.usage_id"] == r"agent\ud800"


def test_clock_regression_keeps_fragment_within_incomplete_attempt():
    fragment = json.loads(
        _row("stream_fragment", 3, attempt_id="a", count=1, truncated=True)
    )
    fragment["time"] = "2026-12-08T18:00:01Z"
    (span,) = project_spans(
        [
            _rows()[0],
            _row("attempt_start", 2, attempt_id="a"),
            json.dumps(fragment).encode(),
        ]
    )
    assert span.start_time == span.end_time == span.events[0].timestamp
    assert _attrs(span)["openhands.status"] == "incomplete"
    assert span.status.status_code == StatusCode.UNSET


def test_clock_regression_on_tool_result():
    result = json.loads(_row("tool_result", 3, action_id="a", status="completed"))
    result["time"] = "2026-12-08T18:00:01Z"
    (span,) = project_spans(
        [
            _rows()[0],
            _row("tool_start", 2, action_id="a", tool_name="echo"),
            json.dumps(result).encode(),
        ]
    )
    assert span.start_time == span.end_time
    assert _attrs(span)["openhands.status"] == "completed"


@pytest.mark.parametrize("kind", ["attempt_start", "attempt_response"])
def test_rejected_attempt_row_preserves_status_and_identity(kind):
    rows = _rows()
    original = _ids(project_spans(rows))
    index = next(i for i, row in enumerate(rows) if json.loads(row)["kind"] == kind)
    rows[index] = rejected(rows[index], 422)
    spans = list(project_spans(rows))
    assert _ids(spans) == original
    attrs = _attrs(spans[0])
    assert attrs["openhands.status"] == "completed"
    flag = "missing_start" if kind == "attempt_start" else "missing_response"
    assert attrs[f"openhands.{flag}"] is True
    assert "openhands.missing_response" not in _attrs(spans[2])


def test_capture_identity_required_even_when_first_row_rejected():
    rows = _rows()
    rows[0] = rejected(rows[0], 422)
    with pytest.raises(ValueError, match="capture_start"):
        list(project_spans(rows))
    with pytest.raises(ValueError, match="capture_id"):
        list(project_spans([_row("capture_start", 1, conversation_id="a")]))


def test_only_one_v1_capture_per_projection():
    with pytest.raises(ValueError, match="single capture"):
        list(project_spans(_rows() + _rows("resumed")))
    start = json.loads(_rows()[0])
    start["v"] = 2
    with pytest.raises(ValueError, match="protocol v1"):
        list(project_spans([json.dumps(start).encode()]))


@pytest.mark.parametrize("markers", ["both", "batch", "late"])
def test_interrupted_tool_preserves_execution_result(markers):
    rows = [
        _rows()[0],
        _row("tool_start", 2, action_id="a", tool_name="wait"),
        _row("tool_start", 3, action_id="a", tool_name="child", conversation_id="c"),
    ]
    result = _row("tool_result", 6, action_id="a", status="completed", results=[])
    unmarked, _ = project_spans([*rows, result])
    if markers != "late":
        rows.append(_row("tool_batch_interrupted", 4, pending_action_ids=["a", "b"]))
    rows.extend([_row("run_end", 5), result])
    if markers != "batch":
        rows.append(_row("tool_late_result", 7, action_id="a"))

    wait, child = project_spans(rows)
    attrs = _attrs(wait)
    assert attrs["openhands.interrupted"] is True
    assert attrs["openhands.status"] == "completed"
    assert attrs["lmnr.span.output"] == "[]"
    assert wait.status.status_code == StatusCode.UNSET
    assert "openhands.interrupted" not in _attrs(child)
    assert wait.end_time == unmarked.end_time
    assert _ids([wait]) == _ids([unmarked])


def test_batch_interruption_marks_only_pending_tools():
    done, pending = project_spans(
        [
            _rows()[0],
            _row("tool_start", 2, action_id="a"),
            _row("tool_start", 3, action_id="b"),
            _row("tool_result", 4, action_id="a", status="completed"),
            _row("tool_batch_interrupted", 5, pending_action_ids=["b", "c"]),
        ]
    )
    assert "openhands.interrupted" not in _attrs(done)
    assert _attrs(pending)["openhands.interrupted"] is True
    assert _attrs(pending)["openhands.status"] == "incomplete"
