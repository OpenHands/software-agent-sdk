"""Exercise custom-alias cost accounting through real SDK HTTP transports."""

import json
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from uuid import uuid4

import pytest
from litellm.types.llms.openai import ResponseAPIUsage, ResponsesAPIResponse
from pydantic import SecretStr

from openhands.sdk import LLM, Agent, Conversation
from openhands.sdk.conversation.types import ConversationID
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.trajectory.capture import TrajectoryCapture, bind_capture
from openhands.sdk.trajectory.journal import SPOOL_ENV, iter_rows
from tests.sdk.trajectory.support import (
    Provider,
    llm as chat_llm,
    streamed_reply,
    text_reply,
)


@pytest.fixture
def reported_cost_provider():
    requests = []
    charges: list[tuple[str | None, dict[str, object]]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append(body)
            header, usage_values = charges.pop(0) if charges else (None, {"cost": 0.04})
            base = {"id": "reported-cost", "model": body["model"], "created": 1}
            responses_api = self.path.endswith("/responses")
            usage: dict[str, object] = {"total_tokens": 110}
            if responses_api:
                usage.update(input_tokens=100, output_tokens=10)
            else:
                usage.update(prompt_tokens=100, completion_tokens=10)
            usage.update(usage_values)
            if responses_api:
                response = {
                    "id": base["id"],
                    "model": base["model"],
                    "created_at": 1,
                    "object": "response",
                    "status": "completed",
                    "output": [
                        {
                            "id": "message-cost",
                            "type": "message",
                            "role": "assistant",
                            "status": "completed",
                            "content": [{"type": "output_text", "text": "ok"}],
                        }
                    ],
                    "usage": usage,
                }
                if body["model"] == "raw-cost-auto":
                    response["parallel_tool_calls"] = "invalid boolean"
                if body.get("stream"):
                    event = {"type": "response.completed", "response": response}
                    payload = f"data: {json.dumps(event)}\n\n".encode()
                    content_type = "text/event-stream"
                else:
                    payload = json.dumps(response).encode()
                    content_type = "application/json"
            elif body.get("stream"):
                chunks = [
                    dict(
                        base,
                        object="chat.completion.chunk",
                        choices=[
                            {
                                "index": 0,
                                "delta": {"role": "assistant", "content": "ok"},
                                "finish_reason": None,
                            }
                        ],
                    ),
                    dict(
                        base,
                        object="chat.completion.chunk",
                        choices=[{"index": 0, "delta": {}, "finish_reason": "stop"}],
                    ),
                    dict(base, object="chat.completion.chunk", choices=[], usage=usage),
                ]
                text = "".join("data: " + json.dumps(c) + "\n\n" for c in chunks)
                payload = (text + "data: [DONE]\n\n").encode()
                content_type = "text/event-stream"
            else:
                message = {"role": "assistant", "content": "ok"}
                if body.get("tools"):
                    message = {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": f"finish-{len(requests)}",
                                "type": "function",
                                "function": {
                                    "name": "finish",
                                    "arguments": json.dumps({"message": "done"}),
                                },
                            }
                        ],
                    }
                payload = json.dumps(
                    dict(
                        base,
                        object="chat.completion",
                        choices=[
                            {
                                "index": 0,
                                "message": message,
                                "finish_reason": "tool_calls"
                                if body.get("tools")
                                else "stop",
                            }
                        ],
                        usage=usage,
                    )
                ).encode()
                content_type = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(payload)))
            if header is not None:
                self.send_header("X-LiteLLM-Response-Cost", header)
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", requests, charges
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.asyncio
@pytest.mark.parametrize("alias", ["gpt-luna", "cost-auto"])
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("use_async", [False, True])
async def test_reported_cost_through_http(
    reported_cost_provider, alias, streaming, use_async
):
    base_url, requests, _ = reported_cost_provider
    llm = LLM(
        model=f"openai/{alias}",
        api_key=SecretStr("synthetic-only"),
        base_url=base_url,
        stream=streaming,
        num_retries=0,
        max_output_tokens=32,
    )
    messages = [
        Message(role="system", content=[TextContent(text="Accounting probe.")]),
        Message(role="user", content=[TextContent(text="Say ok.")]),
    ]
    tokens = []
    callback = tokens.append if streaming else None
    if use_async:
        await llm.acompletion(messages, on_token=callback)
    else:
        llm.completion(messages, on_token=callback)
    assert llm.metrics.accumulated_cost == 0.04
    assert len(llm.metrics.costs) == 1
    assert llm.metrics.token_usages[0].prompt_tokens == 100
    assert len(requests) == 1
    if streaming:
        assert requests[0]["stream_options"]["include_usage"] is True
        assert tokens


@pytest.mark.parametrize("use_async", [False, True])
@pytest.mark.parametrize(
    ("api", "streaming"),
    [
        ("chat", False),
        ("chat", True),
        ("responses", False),
        ("responses", True),
        ("raw", False),
    ],
)
async def test_invalid_counters_preserve_the_reply_and_valid_siblings(
    reported_cost_provider, streaming, use_async, api
):
    base_url, requests, charges = reported_cost_provider
    prompt, output = (
        ("prompt_tokens", "completion_tokens")
        if api == "chat"
        else ("input_tokens", "output_tokens")
    )
    charges.extend(
        [
            ("0.03", {prompt: -1}),
            ("0.04", {output: -1}),
            (
                "0.02",
                {
                    f"{prompt}_details": {
                        "cached_tokens": -2,
                        "cache_write_tokens": -1,
                    },
                    f"{output}_details": {"reasoning_tokens": -3},
                },
            ),
        ]
    )
    llm = LLM(
        model="openai/raw-cost-auto" if api == "raw" else "openai/gpt-4o",
        api_key="synthetic-only",
        base_url=base_url,
        stream=streaming,
        num_retries=0,
        max_output_tokens=32,
    )
    messages = [Message(role="user", content=[TextContent(text="Say ok.")])]
    callback = (lambda _: None) if streaming else None
    for _ in range(3):
        if api != "chat":
            reply = (
                await llm.aresponses(messages, on_token=callback)
                if use_async
                else llm.responses(messages, on_token=callback)
            )
        else:
            reply = (
                await llm.acompletion(messages, on_token=callback)
                if use_async
                else llm.completion(messages, on_token=callback)
            )
        assert reply.message.content == [TextContent(text="ok")]
    assert len(requests) == 3
    assert [cost.cost for cost in llm.metrics.costs] == [0.03, 0.04, 0.02]
    usages = llm.metrics.token_usages
    assert [(u.prompt_tokens, u.completion_tokens) for u in usages] == [
        (0, 10),
        (100, 0),
        (100, 10),
    ]
    last = usages[-1]
    assert (
        last.cache_read_tokens == last.cache_write_tokens == last.reasoning_tokens == 0
    )
    assert llm.metrics.accumulated_token_usage is not None
    assert llm.metrics.accumulated_token_usage.prompt_tokens == 200
    assert llm.metrics.accumulated_token_usage.completion_tokens == 20


@pytest.mark.parametrize("input_tokens", [-1, "invalid", 0])
def test_usage_evidence_keeps_unknown_and_reported_zero_distinct(
    reported_cost_provider, tmp_path, monkeypatch, input_tokens
):
    from uuid import uuid4

    from openhands.sdk.trajectory.capture import (
        TrajectoryCapture,
        bind_capture,
        capture_enabled,
    )
    from openhands.sdk.trajectory.journal import SPOOL_ENV, iter_rows

    spool = tmp_path / "spool"
    monkeypatch.setenv(SPOOL_ENV, str(spool))
    if not capture_enabled():
        pytest.skip("Trajectory capture is disabled on this platform")

    base_url, _, charges = reported_cost_provider
    charges.append(
        (
            "0.01",
            {
                "input_tokens": input_tokens,
                "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": -2},
                "output_tokens_details": {"reasoning_tokens": 4},
            },
        )
    )
    cid = uuid4()
    capture = TrajectoryCapture.for_conversation(str(cid), resumed=False)
    assert capture is not None
    llm = LLM(
        model="openai/gpt-4o",
        api_key="synthetic-only",
        base_url=base_url,
        log_completions_to_file=True,
        log_completions_folder=str(tmp_path),
        num_retries=0,
    )
    try:
        with bind_capture(capture):
            llm.responses([Message(role="user", content=[TextContent(text="ok")])])
    finally:
        capture.close()

    (usage,) = llm.metrics.token_usages
    assert (usage.prompt_tokens, usage.completion_tokens) == (0, 10)
    (log,) = tmp_path.glob("*.json")
    logged = json.loads(log.read_bytes())["usage_summary"]
    (journal,) = (spool / cid.hex).glob("*.sqlite3")
    (attempt,) = [
        row["data"]
        for row in map(json.loads, iter_rows(journal))
        if row["kind"] == "attempt_end"
    ]
    expected = {
        "prompt_tokens": 0 if input_tokens == 0 else None,
        "completion_tokens": 10,
        "reasoning_tokens": 4,
        "cache_read_tokens": 0,
    }
    assert logged == expected
    assert attempt["usage"] == {**expected, "cache_write_tokens": None}


def _reject_json_constant(value):
    raise ValueError(f"Invalid JSON constant {value}")


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("use_async", [False, True])
async def test_responses_journal_binds_reported_usage(
    reported_cost_provider, tmp_path, monkeypatch, streaming, use_async
):
    monkeypatch.setenv(SPOOL_ENV, str(tmp_path))
    base_url, _, charges = reported_cost_provider
    charges.extend([("0.03", {"cost": 0.04}), (None, {"cost": 0.05})])
    llm = LLM(
        model="openai/gpt-4o",
        api_key=SecretStr("synthetic-only"),
        base_url=base_url,
        stream=streaming,
        num_retries=0,
    )
    messages = [Message(role="user", content=[TextContent(text="Say ok.")])]
    callback = (lambda _: None) if streaming else None
    conversation_id = uuid4()
    capture = TrajectoryCapture.for_conversation(str(conversation_id), resumed=False)
    assert capture is not None
    try:
        with bind_capture(capture):
            for _ in range(2):
                if use_async:
                    await llm.aresponses(messages, on_token=callback)
                else:
                    llm.responses(messages, on_token=callback)
    finally:
        capture.close()
    (path,) = (tmp_path / conversation_id.hex).glob("*.sqlite3")
    captured = [json.loads(row) for row in iter_rows(path)]
    first, second = [r["data"] for r in captured if r["kind"] == "attempt_end"]
    assert first["attempt_id"] != second["attempt_id"]
    assert first["cost"] == 0.03
    assert first["cost_basis"] == "provider_header"
    payloads = {
        key: value for row in captured for key, value in row["payloads"].items()
    }
    assert payloads[first["cost_header"]["$payload"]] == "0.03"
    assert second["cost_header"] is None
    assert first["reported_usage_cost"] == 0.04
    assert second["cost"] == 0.05
    assert second["cost_basis"] == "raw_responses_usage"
    for end in (first, second):
        assert end["reported_usage"] == {"prompt_tokens": 100, "completion_tokens": 10}
        assert end["usage_source"] == "raw_responses_usage"
        assert end["provider_model"] == "gpt-4o"
        assert end["provider_response_id"] == "reported-cost"


@pytest.mark.asyncio
@pytest.mark.parametrize("api", ["chat", "responses"])
@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("use_async", [False, True])
async def test_wire_cost_and_nonfinite_usage_through_http(
    reported_cost_provider, tmp_path, monkeypatch, api, streaming, use_async
):
    base_url, requests, charges = reported_cost_provider
    charges.extend(
        [
            (None, {"cost": "NaN"}),
            ("inf", {"cost": "Infinity"}),
            ("0", {"cost": 0.04}),
            ("0.03", {"cost": 0.04}),
            (None, {"cost": "1,2"}),
            ("0.02", {"cost": "1,2"}),
        ]
    )
    expected_costs = [None, None, 0.0, 0.03, None, 0.02]
    expected_body_costs = [None, None, 0.04, 0.04, None, None]
    expected_reasoning = [0] * 6
    if api == "responses":
        charges.extend(
            [
                (None, {"total_tokens": "1,2", "cost": 0.04}),
                (
                    None,
                    {
                        "input_tokens_details": {"cached_tokens": "n/a"},
                        "output_tokens_details": {"reasoning_tokens": 4},
                        "cost": 0.08,
                    },
                ),
            ]
        )
        expected_costs.extend([0.04, 0.08])
        expected_body_costs.extend([0.04, 0.08])
        expected_reasoning.extend([0, 4])
    monkeypatch.setattr(
        "openhands.sdk.llm.utils.telemetry.litellm_completion_cost", lambda **_: "n/a"
    )
    llm = LLM(
        model="openai/gpt-4o" if api == "responses" else "openai/cost-auto",
        api_key="synthetic-only",
        base_url=base_url,
        stream=streaming,
        num_retries=0,
        max_output_tokens=32,
        log_completions_to_file=True,
        log_completions_folder=str(tmp_path),
    )
    messages = [
        Message(role="system", content=[TextContent(text="Accounting probe.")]),
        Message(role="user", content=[TextContent(text="Say ok.")]),
    ]
    callback = (lambda _: None) if streaming else None

    total = 0.0
    monkeypatch.delenv(SPOOL_ENV, raising=False)
    attempt_ids = set()
    log_files = set()
    logs = []
    for cost, body_cost in zip(expected_costs, expected_body_costs, strict=True):
        if api == "responses":
            result = (
                await llm.aresponses(messages, on_token=callback)
                if use_async
                else llm.responses(messages, on_token=callback)
            )
        else:
            result = (
                await llm.acompletion(messages, on_token=callback)
                if use_async
                else llm.completion(messages, on_token=callback)
            )
        assert result.attempt_id is not None
        attempt_ids.add(result.attempt_id)
        usage = result.provider_usage
        assert usage is not None
        assert usage.response_id == "reported-cost"
        assert usage.tokens is not None
        assert usage.tokens["prompt_tokens"] == 100
        assert usage.tokens["completion_tokens"] == 10
        assert usage.cost == body_cost
        assert llm.metrics.token_usages[-1].attempt_id == result.attempt_id
        cost_basis = None
        if cost is not None:
            cost_basis = (
                "provider_header" if cost != body_cost else "raw_responses_usage"
            )
            assert llm.metrics.costs[-1].source == cost_basis
        (log_file,) = set(tmp_path.glob("*.json")) - log_files
        log_files.add(log_file)
        log = json.loads(log_file.read_text(), parse_constant=_reject_json_constant)
        assert log["cost_basis"] == cost_basis
        assert log["provider_usage"]["tokens"] == usage.tokens
        assert log["provider_usage"]["cost"] == usage.cost
        logs.append(log)
        assert result.message.content == [TextContent(text="ok")]
        total += cost or 0.0
        assert result.metrics.accumulated_cost == pytest.approx(total)

    count = len(expected_costs)
    assert [bool(request.get("stream")) for request in requests] == [streaming] * count
    assert [cost.cost for cost in llm.metrics.costs] == [
        cost for cost in expected_costs if cost is not None
    ]
    assert [usage.prompt_tokens for usage in llm.metrics.token_usages] == [100] * count
    assert [usage.completion_tokens for usage in llm.metrics.token_usages] == [
        10
    ] * count
    assert [usage.reasoning_tokens for usage in llm.metrics.token_usages] == (
        expected_reasoning
    )
    assert len(attempt_ids) == count
    assert all(
        "attempt_id" not in request and "provider_usage" not in request
        for request in requests
    )
    assert sorted(log["cost"] for log in logs) == sorted(
        cost or 0.0 for cost in expected_costs
    )
    assert [log["usage_summary"]["prompt_tokens"] for log in logs] == [100] * count
    assert [log["usage_summary"]["completion_tokens"] for log in logs] == [10] * count
    assert sorted(log["usage_summary"]["reasoning_tokens"] for log in logs) == (
        expected_reasoning
    )


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("use_async", [False, True])
@pytest.mark.parametrize(
    "model,rates,estimate,estimate_source",
    [
        ("cost-auto", {}, None, None),
        ("gpt-4o", {}, 0.00035, "litellm_pricing"),
        (
            "cost-auto",
            {"input_cost_per_token": 0.001, "output_cost_per_token": 0.002},
            0.12,
            "configured_token_rates",
        ),
    ],
)
async def test_responses_ambiguous_usage_cost_through_http(
    reported_cost_provider,
    streaming,
    use_async,
    model,
    rates,
    estimate,
    estimate_source,
):
    base_url, requests, charges = reported_cost_provider
    body_cost = estimate if rates else 1.0
    cases = [
        (None, True, None),
        ("invalid", {"total_cost": True}, None),
        (None, 1.0, body_cost),
        (None, {"total_cost": 1}, body_cost),
        ("invalid", "1.0", body_cost),
        ("0", True, 0.0),
        ("1", True, 1.0),
        ("0.03", True, 0.03),
    ]
    charges.extend((header, {"cost": usage}) for header, usage, _ in cases)
    coerced = (
        ResponseAPIUsage.model_validate(
            {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2, "cost": True}
        ).cost
        == 1.0
    )
    llm = LLM(
        model=f"openai/{model}",
        api_key=SecretStr("synthetic-only"),
        base_url=base_url,
        stream=streaming,
        num_retries=0,
        log_completions_to_file=True,
        **rates,
    )
    logs = []
    llm.telemetry.set_log_completions_callback(
        lambda _, data: logs.append(
            json.loads(data, parse_constant=_reject_json_constant)
        )
    )
    messages = [Message(role="user", content=[TextContent(text="Say ok.")])]
    callback = (lambda _: None) if streaming else None
    expected_costs = []
    for _, _, expected in cases:
        if expected is not None:
            expected_costs.append(expected)
        result = (
            await llm.aresponses(messages, on_token=callback)
            if use_async
            else llm.responses(messages, on_token=callback)
        )
        assert result.message.content == [TextContent(text="ok")]
        assert isinstance(result.raw_response, ResponsesAPIResponse)
        assert isinstance(result.raw_response.usage, ResponseAPIUsage)
        log = logs[-1]
        if coerced:
            assert result.raw_response.usage.cost == 1.0
            assert log["response"]["usage"]["cost"] == 1.0
        assert log["usage_summary"]["prompt_tokens"] == 100
        if expected is None:
            assert log["cost"] is None
            assert log["cost_status"] == "ambiguous_responses_usage"
            if estimate is None:
                assert "estimated_cost_usd" not in log
            else:
                assert log["estimated_cost_usd"] == pytest.approx(estimate)
                assert log["cost_estimate_source"] == estimate_source
        else:
            assert log["cost"] == pytest.approx(expected or 0.0)
            assert "cost_status" not in log
            assert "estimated_cost_usd" not in log
    assert [row.cost for row in llm.metrics.costs] == pytest.approx(expected_costs)
    assert llm.metrics.accumulated_cost == pytest.approx(sum(expected_costs))
    assert len(llm.metrics.token_usages) == len(requests) == len(cases)


@pytest.mark.parametrize("use_async", [False, True])
async def test_responses_raw_cost_mapping_through_http(
    reported_cost_provider, use_async
):
    base_url, _, charges = reported_cost_provider
    costs = [
        True,
        {"total_cost": True},
        1.0,
        {"total_cost": 1},
        "1.0",
        {"total_cost": "1.0"},
    ]
    charges.extend((None, {"cost": cost}) for cost in costs)
    llm = LLM(
        model="openai/raw-cost-auto",
        api_key=SecretStr("synthetic-only"),
        base_url=base_url,
        num_retries=0,
        log_completions_to_file=True,
    )
    logs = []
    llm.telemetry.set_log_completions_callback(
        lambda _, data: logs.append(json.loads(data))
    )
    messages = [Message(role="user", content=[TextContent(text="Say ok.")])]
    for wire, expected in zip(costs, [None, None, 1.0, 1.0, 1.0, 1.0], strict=True):
        result = (
            await llm.aresponses(messages) if use_async else llm.responses(messages)
        )
        assert isinstance(result.raw_response, ResponsesAPIResponse)
        assert isinstance(result.raw_response.usage, dict)
        assert result.raw_response.usage["cost"] == wire
        assert logs[-1]["cost"] == expected
    assert [row.cost for row in llm.metrics.costs] == [1.0] * 4
    assert [row.prompt_tokens for row in llm.metrics.token_usages] == [100] * len(costs)


def test_reported_cost_survives_conversation_restart(reported_cost_provider, tmp_path):
    base_url, requests, _ = reported_cost_provider

    def make_agent():
        return Agent(
            llm=LLM(
                model="openai/cost-auto",
                api_key=SecretStr("synthetic-only"),
                base_url=base_url,
                usage_id="reported-cost",
                stream=False,
                native_tool_calling=True,
                num_retries=0,
                max_output_tokens=32,
            ),
            tools=[],
        )

    def make_conversation(conversation_id: ConversationID | None = None):
        return Conversation(
            agent=make_agent(),
            workspace=tmp_path,
            persistence_dir=tmp_path / "state",
            delete_on_close=False,
            visualizer=None,
            max_iteration_per_run=2,
            conversation_id=conversation_id,
        )

    first = make_conversation()
    try:
        first.send_message("Complete this accounting probe.")
        first.run()
        conversation_id = first.id
        assert first.conversation_stats.get_combined_metrics().accumulated_cost == 0.04
    finally:
        first.close()

    resumed = make_conversation(conversation_id)
    try:
        assert (
            resumed.conversation_stats.get_combined_metrics().accumulated_cost == 0.04
        )
        resumed.send_message("Complete one more accounting probe.")
        resumed.run()
        assert (
            resumed.conversation_stats.get_combined_metrics().accumulated_cost == 0.08
        )
        assert len(requests) == 2
    finally:
        resumed.close()


def _responses_llm(base_url: str, model: str, streaming: bool, logs: list) -> LLM:
    llm = LLM(
        model=model,
        api_key=SecretStr("synthetic-only"),
        base_url=base_url,
        stream=streaming,
        num_retries=0,
        log_completions_to_file=True,
    )
    llm.telemetry.set_log_completions_callback(
        lambda _, data: logs.append(
            json.loads(data, parse_constant=_reject_json_constant)
        )
    )
    return llm


@pytest.mark.parametrize("streaming", [False, True])
def test_unobserved_responses_unit_cost_is_kept_and_flagged(
    reported_cost_provider, streaming
):
    base_url, _, charges = reported_cost_provider
    charges.extend([(None, {"cost": 1.0}), (None, {"cost": 1}), (None, {"cost": 0.5})])
    coerced = (
        ResponseAPIUsage.model_validate(
            {"input_tokens": 1, "output_tokens": 1, "total_tokens": 2, "cost": True}
        ).cost
        == 1.0
    )
    logs: list = []
    llm = _responses_llm(base_url, "hosted_vllm/cost-auto", streaming, logs)
    messages = [Message(role="user", content=[TextContent(text="Say ok.")])]
    callback = (lambda _: None) if streaming else None
    for _ in range(3):
        llm.responses(messages, on_token=callback)
    assert [row.cost for row in llm.metrics.costs] == pytest.approx([1.0, 1.0, 0.5])
    assert [log["cost"] for log in logs] == pytest.approx([1.0, 1.0, 0.5])
    status = "ambiguous_responses_usage" if coerced else None
    assert [log.get("cost_status") for log in logs] == [status, status, None]


@pytest.mark.parametrize("streaming", [False, True])
def test_reported_false_responses_cost_falls_back_to_pricing(
    reported_cost_provider, streaming
):
    base_url, _, charges = reported_cost_provider
    charges.append((None, {"cost": False}))
    logs: list = []
    llm = _responses_llm(base_url, "openai/gpt-4o", streaming, logs)
    messages = [Message(role="user", content=[TextContent(text="Say ok.")])]
    llm.responses(messages, on_token=(lambda _: None) if streaming else None)
    assert [row.cost for row in llm.metrics.costs] == pytest.approx([0.00035])
    assert "cost_status" not in logs[-1]


@pytest.mark.parametrize("streaming", [False, True])
@pytest.mark.parametrize("use_async", [False, True])
async def test_chat_usage_before_normalization_without_capture(
    monkeypatch, streaming, use_async
):
    monkeypatch.delenv(SPOOL_ENV, raising=False)
    messages = [Message(role="user", content=[TextContent(text="Say ok.")])]
    callback = (lambda _: None) if streaming else None
    with closing(Provider()) as provider:
        model = chat_llm(provider, stream=streaming, num_retries=0)
        zero = {"prompt_tokens": 0, "completion_tokens": 0}
        partial = {"prompt_tokens": 7}
        full = {**partial, "completion_tokens": 3}
        for body, counters in (
            (None, None),
            (zero, zero),
            (partial, partial),
            ({**full, "total_tokens": 10, "cost": {"total_cost": 0.081}}, full),
        ):
            reply = streamed_reply("ok") if streaming else text_reply("ok")
            reply.cost = None
            if reply.chunks is not None:
                if body is not None:
                    reply.chunks.append(
                        {**reply.chunks[0], "choices": [], "usage": body}
                    )
            elif body is not None:
                reply.body["usage"] = body
            else:
                del reply.body["usage"]
            provider.script(reply)
            result = (
                await model.acompletion(messages, on_token=callback)
                if use_async
                else model.completion(messages, on_token=callback)
            )
            usage = result.provider_usage
            assert usage is not None
            assert usage.response_id == result.id
            assert usage.tokens == counters
        assert usage.cost == 0.081
        assert len(provider.requests) == 4
        selected = model.metrics.costs[-1]
        assert selected.cost == usage.cost
        assert (
            selected.source
            == usage.source
            == ("chat_stream_usage" if streaming else "raw_chat_usage")
        )
