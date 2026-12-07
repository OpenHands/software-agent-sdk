import json
from collections import deque
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import httpx
import pytest
from litellm import ModelResponse
from litellm.llms.openai.responses.transformation import OpenAIResponsesAPIConfig
from litellm.responses.streaming_iterator import SyncResponsesAPIStreamingIterator
from litellm.types.llms.openai import ResponseCompletedEvent, ResponsesAPIResponse

from openhands.sdk import LLM, FallbackStrategy, LLMProfileStore
from openhands.sdk.llm import Message, TextContent, llm as llm_module
from openhands.sdk.observability.trajectory_capture import ShadowCapture, capture_run
from openhands.sdk.observability.trajectory_journal import Journal, boundary_evidence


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
def usage_provider(request):
    calls = []
    failure_headers = deque()
    response_replies = deque()
    response_usage = getattr(request, "param", {})

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if failure_headers:
                header = failure_headers.popleft()
                calls.append(header)
                self.reply(
                    429,
                    "application/json",
                    json.dumps({"error": {"message": "Retry fixture"}}),
                    header,
                )
                return
            model = request["model"]
            stream = request.get("stream")
            empty = None
            header = _COST_HEADERS[len(calls) % len(_COST_HEADERS)] if stream else None
            if response_replies:
                header, empty = response_replies.popleft()
            interrupted = empty is not None
            calls.append(header)
            tokens = (-8, 0) if stream else (10, 5)
            usage: dict[str, int | float] = {
                "total_tokens": sum(tokens) if not stream else 0
            }
            if not stream:
                usage["cost"] = 0.04
            if self.path.endswith("/responses"):
                usage.update(input_tokens=tokens[0], output_tokens=tokens[1])
                if response_usage is not None:
                    usage.update(response_usage)
                reply = _responses_reply(
                    model, usage if response_usage is not None else None
                )
                events = [
                    {
                        "type": "response.created",
                        "response": {
                            **reply,
                            "status": "in_progress",
                            "output": [],
                            "usage": {
                                "input_tokens": 333,
                                "output_tokens": 444,
                                "total_tokens": 777,
                                "cost": 3.0,
                            },
                        },
                    },
                    {"type": "response.completed", "response": reply},
                ]
                partial = {
                    "type": "response.output_text.delta",
                    "item_id": "msg_probe",
                    "output_index": 0,
                    "content_index": 0,
                    "sequence_number": 1,
                    "delta": "Partial",
                }
            else:
                usage.update(prompt_tokens=tokens[0], completion_tokens=tokens[1])
                if response_usage is not None:
                    usage.update(response_usage)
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
                partial = {
                    **chunk,
                    "choices": [{"index": 0, "delta": message, "finish_reason": None}],
                }
            if stream:
                if interrupted:
                    events = [] if empty else [partial]
                body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
                content_type = "text/event-stream"
            else:
                body = json.dumps(reply)
                content_type = "application/json"
            self.reply(200, content_type, body, header, interrupted=interrupted)

        def reply(self, status, content_type, body, header, *, interrupted=False):
            content = body.encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header(
                "Content-Length", str(len(content) + (100 if interrupted else 0))
            )
            if header is not None:
                for value in header if isinstance(header, tuple) else (header,):
                    self.send_header("x-litellm-response-cost", value)
            self.end_headers()
            self.wfile.write(content)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield (
            f"http://127.0.0.1:{server.server_port}/v1",
            calls,
            failure_headers,
            response_replies,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.parametrize("api", ["chat", "responses"])
def test_invalid_stream_usage_preserves_capture_and_valid_wire_charge(
    usage_provider, tmp_path, api
):
    base_url, calls, _, _ = usage_provider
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
    stream_tokens = {"completion_tokens": 0} if api == "responses" else None
    assert all(row["tokens"] == stream_tokens for row in evidence[:-1])
    assert [row.get("usage_status") for row in evidence[:-1]] == [
        "usage_missing" if api == "responses" else None
    ] * 5
    assert evidence[-1]["tokens"] == {"prompt_tokens": 10, "completion_tokens": 5}
    with witness.read() as (_, records):
        keys = [record.data.get("key", "") for record, _ in records]
    assert sum(key.startswith("attempt_response:") for key in keys) == 6


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("api", ["responses", "aresponses"])
@pytest.mark.parametrize(
    ("usage_provider", "reported_cost", "reasoning"),
    [
        (
            {
                "input_tokens": 100,
                "output_tokens": 10,
                "total_tokens": 110,
                "cost": "1,2",
            },
            None,
            0,
        ),
        (
            {
                "input_tokens": 100,
                "output_tokens": 10,
                "total_tokens": "1,2",
                "cost": 0.04,
            },
            0.04,
            0,
        ),
        (
            {
                "input_tokens": 100,
                "output_tokens": 10,
                "total_tokens": 110,
                "input_tokens_details": {"cached_tokens": "n/a"},
                "output_tokens_details": {"reasoning_tokens": 4},
                "cost": 0.08,
            },
            0.08,
            4,
        ),
    ],
    indirect=["usage_provider"],
)
async def test_responses_malformed_usage_preserves_valid_fields(
    usage_provider, tmp_path, monkeypatch, stream, api, reported_cost, reasoning
):
    base_url, calls, _, stream_replies = usage_provider
    if stream:
        stream_replies.append(("0.03", None))
    monkeypatch.setattr(
        "openhands.sdk.llm.utils.telemetry.litellm_completion_cost", lambda **_: "n/a"
    )
    llm = LLM(model="openai/gpt-4o", base_url=base_url, api_key="local", num_retries=0)
    journal = Journal(tmp_path / "shadow", "usage")
    capture = ShadowCapture(journal)
    messages = [
        Message(role="system", content=[TextContent(text="Reply briefly")]),
        Message(role="user", content=[TextContent(text="Say OK")]),
    ]
    with capture_run(capture, lambda: None, lambda: "finished"):
        outcome = getattr(llm, api)(messages, stream=stream, on_token=lambda _: None)
        if api == "aresponses":
            outcome = await outcome
    capture.close()

    assert outcome.message.content == [TextContent(text="OK")]
    assert calls == (["0.03"] if stream else [None])
    [metrics] = llm.metrics.token_usages
    assert (metrics.prompt_tokens, metrics.completion_tokens) == (100, 10)
    assert metrics.reasoning_tokens == reasoning
    if not stream:
        assert [cost.cost for cost in llm.metrics.costs] == (
            [] if reported_cost is None else [reported_cost]
        )
    with journal.read() as (_, records):
        [evidence] = [row.data for row, _ in records if row.kind == "attempt_usage"]
    observed_tokens = {"prompt_tokens": 100, "completion_tokens": 10}
    if reasoning:
        observed_tokens["reasoning_tokens"] = reasoning
    assert evidence["tokens"] == observed_tokens
    assert "usage_status" not in evidence
    assert evidence["cost_usd"] == (0.03 if stream else reported_cost)
    cost_source = "provider_usage" if reported_cost is not None else None
    assert evidence["cost_source"] == ("provider_header" if stream else cost_source)


@pytest.mark.parametrize(
    "api", ["completion", "acompletion", "responses", "aresponses"]
)
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "usage_provider,wire_type",
    [
        pytest.param({"cost": "invalid-secret-value"}, "string", id="invalid-string"),
        pytest.param({"cost": "inf"}, "string", id="infinite-string"),
        pytest.param({"cost": float("nan")}, "number", id="nan"),
        pytest.param({"cost": -0.25}, "number", id="negative"),
        pytest.param({"cost": {"value": 1}}, "object", id="unrecognized-object"),
        pytest.param({"cost": [1]}, "array", id="array"),
        pytest.param({"cost": None}, None, id="null"),
        pytest.param({"cost": 0}, None, id="zero"),
    ],
    indirect=["usage_provider"],
)
async def test_malformed_body_cost_records_only_type_and_source(
    usage_provider, tmp_path, stream, api, wire_type
):
    base_url, calls, _, replies = usage_provider
    replies.append(("0", None))
    llm = LLM(model="openai/gpt-4o", base_url=base_url, api_key="local", num_retries=0)
    journal = Journal(tmp_path / "shadow", "usage")
    capture = ShadowCapture(journal)
    messages = [Message(role="user", content=[TextContent(text="Say OK")])]
    with capture_run(capture, lambda: None, lambda: "finished"):
        outcome = getattr(llm, api)(messages, stream=stream, on_token=lambda _: None)
        if api.startswith("a"):
            outcome = await outcome
    capture.close()

    assert calls == ["0"]
    assert outcome.message.content == [TextContent(text="OK")]
    with journal.read() as (_, records):
        [evidence] = [row.data for row, _ in records if row.kind == "attempt_usage"]
    source = "parsed" if "completion" in api and stream else "wire"
    expected = {"type": wire_type, "source": source} if wire_type is not None else None
    assert evidence.get("malformed_body_cost") == expected
    assert evidence["cost_usd"] == 0
    assert evidence["cost_source"] == "provider_header"
    if wire_type is not None:
        assert "observed_body_cost_usd" not in evidence
    assert "invalid-secret-value" not in json.dumps(evidence)


@pytest.mark.parametrize("api", ["completion", "aresponses"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "usage_provider",
    [
        {
            "cost": -0.25,
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "input_tokens": 10,
            "output_tokens": 5,
            "total_tokens": 15,
        }
    ],
    indirect=True,
)
async def test_malformed_body_cost_preserves_independent_estimate(
    usage_provider, tmp_path, stream, api
):
    base_url, calls, _, replies = usage_provider
    replies.append((None, None))
    llm = LLM(
        model="openai/gpt-4o",
        base_url=base_url,
        api_key="local",
        num_retries=0,
        input_cost_per_token=0.1,
        output_cost_per_token=0.2,
    )
    journal = Journal(tmp_path / "shadow", "usage")
    capture = ShadowCapture(journal)
    messages = [Message(role="user", content=[TextContent(text="Say OK")])]
    with capture_run(capture, lambda: None, lambda: "finished"):
        outcome = getattr(llm, api)(messages, stream=stream, on_token=lambda _: None)
        if api.startswith("a"):
            outcome = await outcome
    capture.close()

    assert calls == [None]
    assert outcome.message.content == [TextContent(text="OK")]
    with journal.read() as (_, records):
        [evidence] = [row.data for row, _ in records if row.kind == "attempt_usage"]
    assert evidence["malformed_body_cost"]["type"] == "number"
    assert evidence["cost_source"] == "configured_token_rates"
    assert evidence["cost_estimate_source"] == "configured_token_rates"
    assert evidence["estimated_cost_usd"] == pytest.approx(2.0)
    assert "observed_body_cost_usd" not in evidence


@pytest.mark.parametrize("api", ["responses", "aresponses"])
@pytest.mark.parametrize(
    ("usage_provider", "expected"),
    [
        pytest.param(None, None, id="synthesized-usage"),
        pytest.param(
            {"input_tokens": "9", "output_tokens": True, "total_tokens": 10},
            None,
            id="coerced-counts",
        ),
        pytest.param(
            {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
            {"prompt_tokens": 0, "completion_tokens": 0},
            id="reported-zeroes",
        ),
    ],
    indirect=["usage_provider"],
)
async def test_responses_stream_uses_only_tokens_reported_in_wire_completion(
    usage_provider, tmp_path, api, expected
):
    base_url, calls, _, replies = usage_provider
    replies.append((None, None))
    llm = LLM(
        model="openai/gpt-4o",
        base_url=base_url,
        api_key="local",
        num_retries=0,
        input_cost_per_token=0.01,
        output_cost_per_token=0.02,
    )
    journal = Journal(tmp_path / "shadow", "usage")
    capture = ShadowCapture(journal)
    messages = [Message(role="user", content=[TextContent(text="Say OK")])]
    with capture_run(capture, lambda: None, lambda: "finished"):
        outcome = getattr(llm, api)(messages, stream=True, on_token=lambda _: None)
        if api == "aresponses":
            outcome = await outcome
    capture.close()

    assert calls == [None]
    assert outcome.message.content == [TextContent(text="OK")]
    assert isinstance(outcome.raw_response, ResponsesAPIResponse)
    assert outcome.raw_response.usage is not None
    with journal.read() as (_, records):
        [evidence] = [row.data for row, _ in records if row.kind == "attempt_usage"]
    assert evidence["tokens"] == expected
    assert "observed_body_cost_usd" not in evidence
    if expected is None:
        assert evidence["usage_status"] == "usage_missing"
        assert evidence["cost_usd"] is evidence["cost_source"] is None
        assert "estimated_cost_usd" not in evidence
    else:
        assert "usage_status" not in evidence
        assert evidence["estimated_cost_usd"] == 0.0
        assert evidence["cost_estimate_source"] == "configured_token_rates"


@pytest.mark.parametrize("api", ["responses", "aresponses"])
@pytest.mark.parametrize("model", ["openai/gpt-4o", "litellm_proxy/gpt-4o"])
@pytest.mark.parametrize(
    "usage_provider",
    [
        {
            "input_tokens": 100,
            "output_tokens": 10,
            "total_tokens": 110,
            "input_tokens_details": {"cached_tokens": 0},
            "output_tokens_details": {"reasoning_tokens": 4},
            "cost": 0.04,
        }
    ],
    indirect=True,
)
async def test_responses_stream_retains_body_header_and_independent_estimate(
    usage_provider, tmp_path, api, model
):
    base_url, calls, _, replies = usage_provider
    replies.extend([("0", None)] * 2)
    llm = LLM(
        model=model,
        base_url=base_url,
        api_key="local",
        num_retries=0,
        input_cost_per_token=0.01,
        output_cost_per_token=0.02,
    )
    journal = Journal(tmp_path / "shadow", "usage")
    capture = ShadowCapture(journal)
    messages = [Message(role="user", content=[TextContent(text="Say OK")])]
    for enrollment in (
        nullcontext(),
        capture_run(capture, lambda: None, lambda: "finished"),
    ):
        with enrollment:
            outcome = getattr(llm, api)(messages, stream=True, on_token=lambda _: None)
            if api == "aresponses":
                outcome = await outcome
            assert outcome.message.content == [TextContent(text="OK")]
    capture.close()

    assert calls == ["0", "0"]
    assert [cost.cost for cost in llm.metrics.costs] == [0.0, 0.0]
    with journal.read() as (_, records):
        [evidence] = [row.data for row, _ in records if row.kind == "attempt_usage"]
    assert evidence["tokens"] == {
        "prompt_tokens": 100,
        "completion_tokens": 10,
        "cache_read_tokens": 0,
        "reasoning_tokens": 4,
    }
    assert evidence["cost_usd"] == evidence["observed_header_cost_usd"] == 0.0
    assert evidence["cost_source"] == "provider_header"
    assert evidence["observed_body_cost_usd"] == 0.04
    assert evidence["body_cost_source"] == "raw_responses_usage"
    assert evidence["estimated_cost_usd"] == pytest.approx(1.2)
    assert evidence["cost_estimate_source"] == "configured_token_rates"


@pytest.mark.parametrize("api", ["responses", "aresponses"])
@pytest.mark.parametrize("usage_provider", [None], indirect=True)
async def test_responses_stream_retry_uses_only_final_attempt_evidence(
    usage_provider, tmp_path, api
):
    base_url, calls, _, replies = usage_provider
    replies.extend([("0.27", True), ("0", None)])
    llm = LLM(
        model="openai/gpt-4o",
        base_url=base_url,
        api_key="local",
        num_retries=2,
        retry_min_wait=0,
        retry_max_wait=0,
    )
    journal = Journal(tmp_path / "shadow", "usage")
    capture = ShadowCapture(journal)
    messages = [Message(role="user", content=[TextContent(text="Say OK")])]
    with capture_run(capture, lambda: None, lambda: "finished"):
        outcome = getattr(llm, api)(messages, stream=True, on_token=lambda _: None)
        if api == "aresponses":
            outcome = await outcome
    capture.close()

    assert calls == ["0.27", "0"]
    assert outcome.message.content == [TextContent(text="OK")]
    assert [cost.cost for cost in llm.metrics.costs] == [0.0]
    with journal.read() as (_, records):
        rows = [row for row, _ in records]
    failed, completed = [row.data for row in rows if row.kind == "attempt_end"]
    assert [failed["status"], completed["status"]] == ["failed", "completed"]
    [response] = [row.data for row in rows if row.kind == "attempt_response"]
    assert response["attempt_id"] == completed["attempt_id"]
    assert "raw_terminal_cost" not in response
    evidence = [row.data for row in rows if row.kind == "attempt_usage"]
    assert [
        (row["attempt_id"], row["observed_header_cost_usd"]) for row in evidence
    ] == [(failed["attempt_id"], 0.27), (completed["attempt_id"], 0.0)]
    assert evidence[1]["usage_status"] == "usage_missing"
    for row in evidence:
        assert row["tokens"] is None
        assert "observed_body_cost_usd" not in row
        assert "estimated_cost_usd" not in row


@pytest.mark.parametrize("mismatch", ["wire-id", "response-object"])
@pytest.mark.parametrize(
    "usage_provider", [{"cost": 1.0}, {"cost": "invalid"}], indirect=True
)
def test_mismatched_responses_stream_completion_cannot_claim_wire_usage(
    usage_provider, tmp_path, monkeypatch, mismatch
):
    base_url, _, _, replies = usage_provider
    replies.append((None, None))
    llm = LLM(model="openai/gpt-4o", base_url=base_url, api_key="local", num_retries=0)
    original = llm_module.litellm_responses

    def replace_completion(**kwargs):
        stream = original(**kwargs)
        assert isinstance(stream, SyncResponsesAPIStreamingIterator)

        async def hook(chunk):
            if isinstance(chunk, ResponseCompletedEvent):
                replacement = chunk.response.model_copy()
                stream.completed_response = chunk.model_copy(
                    update={"response": replacement}
                )
            return chunk

        monkeypatch.setattr(stream, "_call_post_streaming_deployment_hook", hook)
        return stream

    transform = OpenAIResponsesAPIConfig.transform_streaming_response

    def replace_wire_id(self, model, parsed_chunk, logging_obj):
        event = transform(self, model, parsed_chunk, logging_obj)
        if isinstance(event, ResponseCompletedEvent):
            if isinstance(event.response, dict):
                return event.model_copy(
                    update={"response": {**event.response, "id": "resp_wrong"}}
                )
            event.response.id = "resp_wrong"
        return event

    if mismatch == "wire-id":
        monkeypatch.setattr(
            OpenAIResponsesAPIConfig, "transform_streaming_response", replace_wire_id
        )
    else:
        monkeypatch.setattr(llm_module, "litellm_responses", replace_completion)
    journal = Journal(tmp_path / "shadow", "usage")
    capture = ShadowCapture(journal)
    with capture_run(capture, lambda: None, lambda: "finished"):
        result = llm.responses(
            [Message(role="user", content=[TextContent(text="Say OK")])],
            stream=True,
            on_token=lambda _: None,
        )
    capture.close()

    assert result.message.content == [TextContent(text="OK")]
    with journal.read() as (_, records):
        rows = [row for row, _ in records]
    [evidence] = [row.data for row in rows if row.kind == "attempt_usage"]
    [response] = [row.data for row in rows if row.kind == "attempt_response"]
    assert evidence["tokens"] is evidence["cost_usd"] is None
    assert evidence["usage_status"] == "usage_missing"
    assert "observed_body_cost_usd" not in evidence
    assert "malformed_body_cost" not in evidence
    assert "raw_terminal_cost" not in response


@pytest.mark.parametrize("api", ["responses", "aresponses"])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    "usage_provider,header,cost_kind,wire_value",
    [
        pytest.param({"cost": True}, None, "typed-bool", True, id="typed-boolean"),
        pytest.param(
            {"cost": {"total_cost": True}},
            None,
            "typed-bool",
            True,
            id="typed-nested-boolean",
        ),
        pytest.param({"cost": 1}, None, "typed-one", 1, id="typed-integer"),
        pytest.param({"cost": 1.0}, None, "typed-one", 1.0, id="typed-float"),
        pytest.param({"cost": "1.0"}, None, "typed-one", "1.0", id="typed-string"),
        pytest.param(
            {"cost": "1.00000000000000000001"},
            None,
            "typed-rounded",
            "1.00000000000000000001",
            id="string-rounds-to-one",
        ),
        pytest.param({"cost": True}, "0", "typed-bool", True, id="header-zero"),
        pytest.param({"cost": True}, "0.03", "typed-bool", True, id="header-fraction"),
        pytest.param({"cost": True}, "1.0", "typed-bool", True, id="header-numeric"),
        pytest.param(
            {"cost": True, "total_tokens": "invalid"},
            None,
            "raw-bool",
            True,
            id="raw-boolean",
        ),
        pytest.param(
            {"cost": 1.0, "total_tokens": "invalid"},
            None,
            "raw-one",
            1.0,
            id="raw-numeric",
        ),
        pytest.param(
            {"cost": "1.0", "total_tokens": "invalid"},
            None,
            "raw-one",
            "1.0",
            id="raw-string",
        ),
    ],
    indirect=["usage_provider"],
)
async def test_responses_one_dollar_requires_provenance(
    usage_provider, tmp_path, monkeypatch, api, stream, header, cost_kind, wire_value
):
    base_url, calls, _, replies = usage_provider
    replies.extend([(header, None)] * 2)
    monkeypatch.setattr(
        "openhands.sdk.llm.utils.telemetry.litellm_completion_cost", lambda **_: None
    )
    llm = LLM(
        model="openai/gpt-4o",
        base_url=base_url,
        api_key="local",
        num_retries=0,
        log_completions_to_file=True,
    )
    logs = []
    llm.telemetry.set_log_completions_callback(
        lambda _, body: logs.append(json.loads(body))
    )
    journal = Journal(tmp_path / "shadow", "usage")
    capture = ShadowCapture(journal)
    messages = [Message(role="user", content=[TextContent(text="Say OK")])]
    for enrollment in (
        nullcontext(),
        capture_run(capture, lambda: None, lambda: "finished"),
    ):
        with enrollment:
            result = getattr(llm, api)(messages, stream=stream, on_token=lambda _: None)
            if api == "aresponses":
                result = await result
            assert result.message.content == [TextContent(text="OK")]
    capture.close()

    assert calls == [header] * 2
    reported_one = "one" in cost_kind
    expected_cost = (
        float(header) if header is not None else (1.0 if reported_one else None)
    )
    ambiguous = header is None and not reported_one
    assert [cost.cost for cost in llm.metrics.costs] == (
        [] if expected_cost is None else [expected_cost] * 2
    )
    assert [log["cost"] for log in logs] == [expected_cost] * 2
    expected_status = "ambiguous_responses_usage" if ambiguous else None
    assert [log.get("cost_status") for log in logs] == [expected_status] * 2
    with journal.read() as (_, records):
        rows = [row for row, _ in records]
    [evidence] = [row.data for row in rows if row.kind == "attempt_usage"]
    [response] = [row.data for row in rows if row.kind == "attempt_response"]
    assert response["attempt_id"] == evidence["attempt_id"]
    wire = response["raw_terminal_cost"]
    assert wire == {"response_id": "resp_probe", "value": wire_value}
    assert type(wire["value"]) is type(wire_value)
    if isinstance(wire_value, bool):
        assert evidence["malformed_body_cost"] == {"type": "boolean", "source": "wire"}
    else:
        assert "malformed_body_cost" not in evidence
    assert evidence.get("cost_status") == expected_status
    if header is not None:
        assert evidence["cost_usd"] == expected_cost
        assert evidence["cost_source"] == "provider_header"
    elif reported_one:
        assert evidence["cost_usd"] == 1.0
        assert evidence["cost_source"] == "provider_usage"
        expected_origin = (
            "raw_responses_stream_usage" if stream else "raw_responses_buffered_usage"
        )
        assert evidence["cost_origin"] == expected_origin
    else:
        assert evidence["cost_usd"] is None
        assert evidence["cost_source"] is None
    if "one" in cost_kind or cost_kind == "typed-rounded":
        assert evidence["observed_body_cost_usd"] == 1.0
        assert evidence["body_cost_source"] == "raw_responses_usage"
    if header is not None:
        assert evidence["observed_header_cost_usd"] == float(header)
    assert "estimated_cost_usd" not in evidence


@pytest.mark.parametrize("usage_provider", [{"cost": 1.0}], indirect=True)
async def test_responses_wire_price_witness_binds_transformed_proxy_id(
    usage_provider, tmp_path
):
    base_url, calls, _, replies = usage_provider
    replies.append((None, None))
    llm = LLM(
        model="litellm_proxy/gpt-4o", base_url=base_url, api_key="local", num_retries=0
    )
    journal = Journal(tmp_path / "shadow", "usage")
    witness = Journal(tmp_path / "witness", "usage")
    capture = ShadowCapture(journal, witness)
    with capture_run(capture, lambda: None, lambda: "finished"):
        outcome = await llm.aresponses(
            [Message(role="user", content=[TextContent(text="Say OK")])],
            stream=True,
            on_token=lambda _: None,
        )
    capture.close()

    assert calls == [None]
    with journal.read() as (_, records):
        rows = list(records)
    [(response, payloads)] = [
        (row, blobs) for row, blobs in rows if row.kind == "attempt_response"
    ]
    [evidence] = [row.data for row, _ in rows if row.kind == "attempt_usage"]
    body = payloads[response.data["payload_refs"][0]]
    assert isinstance(outcome.raw_response, ResponsesAPIResponse)
    assert body["id"] == outcome.raw_response.id
    assert body["id"] != "resp_probe"
    assert response.data["raw_terminal_cost"] == {
        "response_id": "resp_probe",
        "value": 1.0,
    }
    assert evidence["attempt_id"] == response.data["attempt_id"]
    assert evidence["cost_usd"] == 1.0
    assert evidence["cost_origin"] == "raw_responses_stream_usage"

    with witness.read() as (_, records):
        [receipt] = [
            row.data
            for row, _ in records
            if row.data.get("key") == f"attempt_response:{evidence['attempt_id']}"
        ]
    assert boundary_evidence(
        response.kind, response.run_id, response.data, (body,)
    ) == (receipt["key"], receipt["sha256"])
    changed = {
        **response.data,
        "raw_terminal_cost": {**response.data["raw_terminal_cost"], "value": True},
    }
    assert boundary_evidence(response.kind, response.run_id, changed, (body,)) != (
        receipt["key"],
        receipt["sha256"],
    )


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize(
    ("usage_provider", "reported"),
    [
        (
            {"cost": 1.0, "input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            1.0,
        ),
        (
            {"cost": True, "input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            None,
        ),
        (
            {"cost": 0.37, "input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
            0.37,
        ),
    ],
    indirect=["usage_provider"],
)
def test_responses_retry_keeps_provider_and_configured_cost_separate(
    usage_provider, tmp_path, stream, reported
):
    base_url, calls, failures, replies = usage_provider
    failures.append("1.0")
    replies.append((None, None))
    llm = LLM(
        model="openai/gpt-4o",
        base_url=base_url,
        api_key="local",
        input_cost_per_token=0.1,
        output_cost_per_token=0.2,
        log_completions_to_file=True,
        num_retries=2,
        retry_min_wait=0,
        retry_max_wait=0,
    )
    journal = Journal(tmp_path / "shadow", "usage")
    capture = ShadowCapture(journal)
    completion_logs = []
    llm.telemetry.set_log_completions_callback(
        lambda _, body: completion_logs.append(json.loads(body))
    )
    with capture_run(capture, lambda: None, lambda: "finished"):
        llm.responses(
            [Message(role="user", content=[TextContent(text="Say OK")])],
            stream=stream,
            on_token=lambda _: None,
        )
    capture.close()

    assert calls == ["1.0", None]
    completed_log = completion_logs[-1]
    assert completed_log["estimated_cost_usd"] == pytest.approx(2.0)
    assert completed_log["cost_estimate_source"] == "configured_token_rates"
    assert completed_log.get("observed_body_cost_usd") == reported
    if reported is None:
        assert not llm.metrics.costs
        assert completed_log["cost"] is None
    else:
        assert [cost.cost for cost in llm.metrics.costs] == [pytest.approx(2.0)]
        assert completed_log["cost"] == pytest.approx(2.0)
    with journal.read() as (_, records):
        rows = [row for row, _ in records]
    assert [row.data["status"] for row in rows if row.kind == "attempt_end"] == [
        "failed",
        "completed",
    ]
    failed, completed = [row.data for row in rows if row.kind == "attempt_usage"]
    assert failed["cost_usd"] == 1.0
    assert failed["cost_source"] == "provider_header"
    assert "estimated_cost_usd" not in failed
    if reported is not None:
        assert completed["cost_usd"] == reported
        assert completed["cost_source"] == "provider_usage"
        if reported == 1.0:
            assert completed["cost_origin"] == (
                "raw_responses_stream_usage"
                if stream
                else "raw_responses_buffered_usage"
            )
        assert "cost_status" not in completed
    else:
        assert completed["cost_usd"] is None
        assert completed["cost_source"] is None
        assert completed["cost_status"] == "ambiguous_responses_usage"
    assert completed.get("observed_body_cost_usd") == reported
    if reported is not None:
        assert completed["body_cost_source"] == "raw_responses_usage"
    assert completed["estimated_cost_usd"] == pytest.approx(2.0)
    assert completed["cost_estimate_source"] == "configured_token_rates"
    assert completed["priced_model"] == "openai/gpt-4o"


@pytest.mark.parametrize(
    "api", ["completion", "acompletion", "responses", "aresponses"]
)
@pytest.mark.parametrize("stream", [False, True])
async def test_failed_attempt_records_its_http_cost(
    usage_provider, tmp_path, api, stream
):
    base_url, calls, failures, _ = usage_provider
    failures.extend(["0.02", None, "nan", "0"])
    llm = LLM(
        model="openai/gpt-4o",
        base_url=base_url,
        api_key="local",
        num_retries=5,
        retry_min_wait=0,
        retry_max_wait=0,
    )
    journal = Journal(tmp_path / "shadow", "usage")
    capture = ShadowCapture(journal)
    messages = [Message(role="user", content=[TextContent(text="Say OK")])]
    with capture_run(capture, lambda: None, lambda: "finished"):
        outcome = getattr(llm, api)(messages, stream=stream, on_token=lambda _: None)
        if api.startswith("a"):
            await outcome
    capture.close()

    assert calls == ["0.02", None, "nan", "0", "0.031" if stream else None]
    with journal.read() as (_, records):
        rows = [record for record, _ in records]
    ends = [row.data for row in rows if row.kind == "attempt_end"]
    assert [row["status"] for row in ends] == ["failed"] * 4 + ["completed"]
    evidence = [row.data for row in rows if row.kind == "attempt_usage"]
    assert [row["attempt_id"] for row in evidence] == [
        ends[index]["attempt_id"] for index in (0, 3, 4)
    ]
    assert [row["cost_usd"] for row in evidence] == [0.02, 0, 0.031 if stream else 0.04]
    assert [row["cost_source"] for row in evidence] == [
        "provider_header",
        "http_error_header",
        "provider_header" if stream else "provider_usage",
    ]
    assert all(row["tokens"] is None for row in evidence[:-1])


def test_fallback_does_not_inherit_the_primary_attempt_cost(usage_provider, tmp_path):
    base_url, calls, failures, _ = usage_provider
    failures.extend(["0.02", None])
    fallback = LLM(
        model="openai/gpt-4o", base_url=base_url, api_key="local", num_retries=0
    )
    profiles = tmp_path / "profiles"
    store = LLMProfileStore(profiles)
    for name in ("fails", "succeeds"):
        store.save(name, fallback, include_secrets=True)
    llm = fallback.model_copy(
        update={
            "fallback_strategy": FallbackStrategy(
                fallback_llms=["fails", "succeeds"], profile_store_dir=profiles
            )
        }
    )
    journal = Journal(tmp_path / "shadow", "usage")
    capture = ShadowCapture(journal)
    with capture_run(capture, lambda: None, lambda: "finished"):
        llm.completion([Message(role="user", content=[TextContent(text="Say OK")])])
    capture.close()

    assert calls == ["0.02", None, None]
    with journal.read() as (_, records):
        rows = [record for record, _ in records]
    ends = [row.data for row in rows if row.kind == "attempt_end"]
    assert [row["status"] for row in ends] == ["failed", "failed", "completed"]
    evidence = [row.data for row in rows if row.kind == "attempt_usage"]
    assert [(row["attempt_id"], row["cost_usd"]) for row in evidence] == [
        (ends[0]["attempt_id"], 0.02),
        (ends[2]["attempt_id"], 0.04),
    ]


@pytest.mark.parametrize("conflicting", [False, True])
def test_unrelated_http_errors_do_not_supply_a_charge(
    usage_provider, tmp_path, monkeypatch, conflicting
):
    base_url, _, failures, _ = usage_provider
    failures.extend(["0.02", "0.03"])

    def fail(**_):
        with httpx.Client() as client:
            try:
                client.post(f"{base_url}/first", json={}).raise_for_status()
            except httpx.HTTPStatusError as previous:
                if conflicting:
                    client.post(f"{base_url}/second", json={}).raise_for_status()
                raise ValueError("Fixture error") from previous

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", fail)
    journal = Journal(tmp_path / "shadow", "usage")
    capture = ShadowCapture(journal)
    with capture_run(capture, lambda: None, lambda: "finished"):
        with pytest.raises(httpx.HTTPStatusError if conflicting else ValueError):
            LLM(
                model="openai/gpt-4o", base_url=base_url, api_key="local", num_retries=0
            ).completion([Message(role="user", content=[TextContent(text="Say OK")])])
    capture.close()

    with journal.read() as (_, records):
        assert all(record.kind != "attempt_usage" for record, _ in records)


@pytest.mark.parametrize(
    "api", ["completion", "acompletion", "responses", "aresponses"]
)
@pytest.mark.parametrize(
    "header,empty,expected",
    [
        ("0.02", False, 0.02),
        ("0", True, 0.0),
        (("0.02", "0.06"), False, None),
        (None, True, None),
    ],
)
async def test_interrupted_stream_cost(
    usage_provider, tmp_path, api, header, empty, expected
):
    base_url, calls, _, stream_replies = usage_provider
    stream_replies.extend([(header, empty), ("0.25", None)])
    llm = LLM(
        model="openai/gpt-4o",
        base_url=base_url,
        api_key="local",
        num_retries=2,
        retry_min_wait=0,
        retry_max_wait=0,
    )
    journal = Journal(tmp_path / "shadow", "usage")
    capture = ShadowCapture(journal)
    messages = [Message(role="user", content=[TextContent(text="Say OK")])]
    terminal = api in {"responses", "aresponses"} and not empty
    error = pytest.raises(httpx.TransportError) if terminal else nullcontext()
    with error, capture_run(capture, lambda: None, lambda: "finished"):
        result = getattr(llm, api)(messages, stream=True, on_token=lambda _: None)
        if api.startswith("a"):
            result = await result
        assert result.message.content[0].text == "OK"
    capture.close()

    assert calls == ([header] if terminal else [header, "0.25"])
    with journal.read() as (_, records):
        rows = [record for record, _ in records]
    ends = [row.data for row in rows if row.kind == "attempt_end"]
    assert [row["status"] for row in ends] == (
        ["failed"] if terminal else ["failed", "completed"]
    )
    assert (
        any(
            row.kind == "stream_fragment"
            and row.data["attempt_id"] == ends[0]["attempt_id"]
            for row in rows
        )
        is not empty
    )
    evidence = [row.data for row in rows if row.kind == "attempt_usage"]
    expected_costs = [] if terminal else [(ends[-1]["attempt_id"], 0.25)]
    if expected is not None:
        expected_costs.insert(0, (ends[0]["attempt_id"], expected))
    assert [(row["attempt_id"], row["cost_usd"]) for row in evidence] == expected_costs
    assert [row.get("cost_origin") for row in evidence] == (
        (["stream_response"] if expected is not None else [])
        + ([] if terminal else [None])
    )
    assert all(row["cost_source"] == "provider_header" for row in evidence)
    for row in evidence:
        assert row["tokens"] == (
            {"completion_tokens": 0}
            if row["attempt_id"] == ends[-1]["attempt_id"]
            and not terminal
            and api in {"responses", "aresponses"}
            else None
        )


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
