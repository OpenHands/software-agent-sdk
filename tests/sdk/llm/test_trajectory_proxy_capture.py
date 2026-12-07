import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest

from openhands.agent_server.persistence.trajectory_archive import (
    DirectoryStore,
    seal_journal,
)
from openhands.agent_server.persistence.trajectory_validation import (
    Admission,
    compare_verified_archive,
)
from openhands.sdk import LLM
from openhands.sdk.llm import Message, TextContent
from openhands.sdk.observability.trajectory_capture import ShadowCapture, capture_run
from openhands.sdk.observability.trajectory_journal import Journal


_USAGE = {"prompt_tokens": 17, "completion_tokens": 3, "total_tokens": 20}
_ECHO = {
    "instructions": "Follow the repository rules. " * 4000,
    "tools": [
        {
            "type": "function",
            "name": f"tool_{index}",
            "description": "Run a command. " * 400,
            "parameters": {"type": "object", "properties": {}},
            "strict": False,
        }
        for index in range(8)
    ],
}


def _serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread


def _reply(handler, body, content_type, header=None):
    content = body.encode()
    handler.send_response(200)
    handler.send_header("Content-Type", content_type)
    handler.send_header("Content-Length", str(len(content)))
    if header is not None:
        handler.send_header("x-litellm-response-cost", header)
    handler.end_headers()
    handler.wfile.write(content)


@pytest.fixture
def proxy_provider():
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path.endswith("/responses"):
                self._responses(request)
                return
            base = {"id": "chatcmpl-proxy", "model": request["model"], "created": 1}
            usage = {**_USAGE, "cost": 0.0438}
            if not request.get("stream"):
                body = {
                    **base,
                    "object": "chat.completion",
                    "usage": usage,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "OK"},
                            "finish_reason": "stop",
                        }
                    ],
                }
                _reply(self, json.dumps(body), "application/json", "0.0019")
                return
            chunk = {**base, "object": "chat.completion.chunk"}
            events = [
                {
                    **chunk,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant", "content": "OK"},
                            "finish_reason": None,
                        }
                    ],
                },
                {
                    **chunk,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                },
                {**chunk, "choices": [], "usage": usage},
            ]
            body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
            _reply(self, body + "data: [DONE]\n\n", "text/event-stream")

        def _responses(self, request):
            response = {
                "id": "resp_echo",
                "object": "response",
                "created_at": 1,
                "model": request["model"],
                "status": "in_progress",
                "output": [],
                **_ECHO,
            }
            message = {
                "type": "message",
                "id": "msg_echo",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "OK", "annotations": []}],
            }
            done = {
                **response,
                "status": "completed",
                "output": [message],
                "usage": {"input_tokens": 17, "output_tokens": 3, "total_tokens": 20},
            }
            events = [
                {"type": "response.created", "response": response},
                {"type": "response.in_progress", "response": response},
                {
                    "type": "response.output_text.delta",
                    "item_id": "msg_echo",
                    "output_index": 0,
                    "content_index": 0,
                    "sequence_number": 1,
                    "delta": "OK",
                },
                {"type": "response.completed", "response": done},
            ]
            header = getattr(self.server, "responses_cost_header", None)
            if not request.get("stream"):
                _reply(self, json.dumps(done), "application/json", header)
                return
            body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
            _reply(self, body, "text/event-stream", header)

    server, thread = _serve(Handler)
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def _capture(tmp_path, call):
    journal = Journal(tmp_path / "shadow", "proxy")
    capture = ShadowCapture(journal, Journal(tmp_path / "witness", "proxy"))
    with capture_run(capture, lambda: None, lambda: "finished"):
        call()
    capture.close()
    with journal.read() as (_, records):
        return list(records)


def _compare(tmp_path, records):
    journal = Journal(tmp_path / "shadow", "proxy")
    store = DirectoryStore(tmp_path / "archive")
    admission = Admission(
        conversation_id="proxy",
        origin="interactive",
        run_ids={record.run_id for record, _ in records if record.kind == "run_start"},
        evidence={},
    )
    return compare_verified_archive(
        store, seal_journal(journal, store), admission.model_dump_json().encode()
    )


def _payload(payloads):
    (body,) = payloads.values()
    return body


_MESSAGES = [Message(role="user", content=[TextContent(text="Say OK")])]


@pytest.mark.parametrize("provider", ["openai", "litellm_proxy"])
@pytest.mark.parametrize("stream", [False, True])
def test_proxy_chat_usage_is_captured_like_openai(
    proxy_provider, tmp_path, provider, stream
):
    llm = LLM(
        model=f"{provider}/gpt-4o",
        base_url=proxy_provider[0],
        api_key="local",
        num_retries=0,
    )
    callback = (lambda _: None) if stream else None
    records = _capture(
        tmp_path,
        lambda: llm.completion(_MESSAGES, stream=stream, on_token=callback),
    )
    (usage,) = [record.data for record, _ in records if record.kind == "attempt_usage"]
    assert usage["tokens"] == {"prompt_tokens": 17, "completion_tokens": 3}
    expected = (0.0438, "provider_usage") if stream else (0.0019, "provider_header")
    assert (usage["cost_usd"], usage["cost_source"]) == expected
    assert "usage_status" not in usage
    assert "malformed_header_cost" not in usage


def test_repeated_responses_echo_is_stored_once(proxy_provider, tmp_path):
    llm = LLM(
        model="openai/gpt-4o",
        base_url=proxy_provider[0],
        api_key="local",
        num_retries=0,
    )
    records = _capture(
        tmp_path,
        lambda: llm.responses(_MESSAGES, stream=True, on_token=lambda _: None),
    )
    kinds = [record.kind for record, _ in records]
    assert "stream_limit" not in kinds
    fragments = [
        (record.data, _payload(payloads))
        for record, payloads in records
        if record.kind == "stream_fragment"
    ]
    echoed = [(data, body) for data, body in fragments if "response" in body]
    first_data, first_body = echoed[0]
    assert "echo_omitted" not in first_data
    assert first_body["response"]["instructions"] == _ECHO["instructions"]
    for data, body in echoed[1:]:
        assert set(data["echo_omitted"]) == {"instructions", "tools"}
        assert {ref["stored_in"] for ref in data["echo_omitted"].values()} == {
            "stream_fragment:0"
        }
        assert "instructions" not in body["response"]
        assert "tools" not in body["response"]
    ((data, body),) = [
        (record.data, _payload(payloads))
        for record, payloads in records
        if record.kind == "attempt_response"
    ]
    assert set(data["echo_omitted"]) == {"instructions", "tools"}
    assert body["output"][0]["content"][0]["text"] == "OK"
    report = _compare(tmp_path, records)
    assert not any(gap.startswith("echo_reference") for gap in report["shadow_gaps"])


@pytest.mark.parametrize("stream", [False, True])
def test_unparseable_responses_cost_header_is_recorded(
    proxy_provider, tmp_path, stream
):
    base_url, server = proxy_provider
    server.responses_cost_header = "abc"
    llm = LLM(model="openai/gpt-4o", base_url=base_url, api_key="local", num_retries=0)
    callback = (lambda _: None) if stream else None
    records = _capture(
        tmp_path,
        lambda: llm.responses(_MESSAGES, stream=stream, on_token=callback),
    )
    (usage,) = [record.data for record, _ in records if record.kind == "attempt_usage"]
    assert usage["malformed_header_cost"] is True
    assert usage["cost_source"] != "provider_header"
