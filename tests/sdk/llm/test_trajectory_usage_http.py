import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from litellm import ModelResponse

from openhands.sdk import LLM
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.observability.trajectory_capture import ShadowCapture, capture_run
from openhands.sdk.observability.trajectory_journal import Journal


_COST_HEADERS = ("nan", "-0.031", "unparseable", None, "0.031")


def _responses_reply(model, usage):
    return {
        "id": "resp_probe",
        "object": "response",
        "created_at": 1,
        "model": model,
        "status": "completed",
        "usage": usage,
        "output": [
            {
                "type": "message",
                "id": "msg_probe",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "OK", "annotations": []}],
            }
        ],
    }


@pytest.fixture
def usage_provider():
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            model = request["model"]
            stream = request.get("stream")
            header = _COST_HEADERS[len(calls) % len(_COST_HEADERS)] if stream else None
            calls.append(header)
            tokens = (-8, 0) if stream else (10, 5)
            usage: dict[str, int | float] = {
                "total_tokens": sum(tokens) if not stream else 0
            }
            if not stream:
                usage["cost"] = 0.04
            if self.path.endswith("/responses"):
                usage.update(input_tokens=tokens[0], output_tokens=tokens[1])
                reply = _responses_reply(model, usage)
                events = [{"type": "response.completed", "response": reply}]
            else:
                usage.update(prompt_tokens=tokens[0], completion_tokens=tokens[1])
                base = {"id": "chat_probe", "model": model, "created": 1}
                message = {"role": "assistant", "content": "OK"}
                reply = {
                    **base,
                    "object": "chat.completion",
                    "usage": usage,
                    "choices": [
                        {"index": 0, "message": message, "finish_reason": "stop"}
                    ],
                }
                chunk = {**base, "object": "chat.completion.chunk"}
                events = [
                    {
                        **chunk,
                        "choices": [
                            {"index": 0, "delta": message, "finish_reason": "stop"}
                        ],
                    },
                    {**chunk, "choices": [], "usage": usage},
                ]
            if stream:
                body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
                content_type = "text/event-stream"
            else:
                body = json.dumps(reply)
                content_type = "application/json"
            content = body.encode()
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(content)))
            if header is not None:
                self.send_header("x-litellm-response-cost", header)
            self.end_headers()
            self.wfile.write(content)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("api", ["chat", "responses"])
def test_invalid_stream_usage_preserves_capture_and_valid_wire_charge(
    usage_provider, tmp_path, api
):
    base_url, calls = usage_provider
    llm = LLM(model="openai/gpt-4o", base_url=base_url, api_key="local", num_retries=0)
    messages = [
        Message(role="system", content=[TextContent(text="Reply briefly")]),
        Message(role="user", content=[TextContent(text="Say OK")]),
    ]
    invoke = llm.completion if api == "chat" else llm.responses
    journal = Journal(tmp_path / "shadow", "usage")
    witness = Journal(tmp_path / "witness", "usage")

    def stream():
        return [
            invoke(messages, stream=True, on_token=lambda _: None).message
            for _ in _COST_HEADERS
        ]

    control = stream()
    capture = ShadowCapture(journal, witness)
    with capture_run(capture, lambda: None, lambda: "finished"):
        assert stream() == control
        invoke(messages)
    capture.close()
    assert calls == [*_COST_HEADERS, *_COST_HEADERS, None]

    with journal.read() as (_, records):
        rows = [record for record, _ in records]
    attempt_ends = [row for row in rows if row.kind == "attempt_end"]
    assert [row.data["status"] for row in attempt_ends] == ["completed"] * 6
    assert rows[-1].kind == "run_end"
    assert not any(row.kind == "capture_gap" for row in rows)
    evidence = [row.data for row in rows if row.kind == "attempt_usage"]
    assert [row["attempt_id"] for row in evidence] == [
        row.data["attempt_id"] for row in attempt_ends
    ]
    assert [row["cost_usd"] for row in evidence] == [None] * 4 + [0.031, 0.04]
    assert [row["cost_source"] for row in evidence] == [None] * 4 + [
        "provider_header",
        "provider_usage",
    ]
    assert all(row["tokens"] is None for row in evidence[:-1])
    assert evidence[-1]["tokens"] == {"prompt_tokens": 10, "completion_tokens": 5}
    with witness.read() as (_, records):
        keys = [record.data.get("key", "") for record, _ in records]
    assert sum(key.startswith("attempt_response:") for key in keys) == 6


@pytest.mark.parametrize(("raw", "expected"), [(None, 0.23), ("nan", None), ("0", 0.0)])
def test_cost_header_uses_first_present_source(tmp_path, monkeypatch, raw, expected):
    response = ModelResponse(
        model="gpt-4o",
        choices=[{"index": 0, "message": {"role": "assistant", "content": "OK"}}],
    )
    if raw is not None:
        response._response_headers = {"X-LiteLLM-Response-Cost": raw}
    response._hidden_params["headers"] = {"x-litellm-response-cost": "0.23"}
    monkeypatch.setattr(
        "openhands.sdk.llm.llm.litellm_completion", lambda **_: response
    )
    journal = Journal(tmp_path / "shadow", "usage")
    capture = ShadowCapture(journal)
    with capture_run(capture, lambda: None, lambda: "finished"):
        LLM(model="openai/gpt-4o", api_key="local").completion(
            [Message(role="system", content=[TextContent(text="Reply briefly")])]
        )
    capture.close()
    with journal.read() as (_, records):
        (usage,) = (
            record.data for record, _ in records if record.kind == "attempt_usage"
        )
    assert usage["cost_usd"] == expected
    assert usage["cost_source"] == ("provider_header" if expected is not None else None)
