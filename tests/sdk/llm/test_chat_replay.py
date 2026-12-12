"""Observe replay on the second HTTP request, not just the normalized SDK message."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from pydantic import SecretStr

from openhands.sdk import LLM
from openhands.sdk.llm import Message, TextContent


@pytest.fixture
def endpoint():
    bodies = []
    details = [
        {
            "type": "reasoning.text",
            "id": "r1",
            "index": 0,
            "text": "hello",
            "signature": "signed",
        },
        {"type": "reasoning.encrypted", "index": 1, "data": "opaque"},
    ]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            bodies.append(body)
            base = {"model": body["model"], "created": 1, "id": "test"}
            tc = {
                "id": "call_1",
                "type": "function",
                "function": {"name": "read", "arguments": "{}"},
            }
            if body.get("tools"):
                tc["function"] = {"name": "finish", "arguments": '{"message":"done"}'}
            if body.get("stream"):
                chunks = []
                for delta, end in [
                    (
                        {
                            "role": "assistant",
                            "reasoning": "hello",
                            "reasoning_details": [
                                dict(details[0], text="hel", signature="")
                            ],
                        },
                        None,
                    ),
                    (
                        {
                            "reasoning_details": [
                                {"index": 0, "text": "lo", "signature": "signed"},
                                details[1],
                            ],
                            "tool_calls": [dict(tc, index=0)],
                        },
                        None,
                    ),
                    ({}, "tool_calls"),
                ]:
                    chunks.append(
                        dict(
                            **base,
                            object="chat.completion.chunk",
                            choices=[dict(delta=delta, index=0, finish_reason=end)],
                        )
                    )
                content = (
                    "".join("data: " + json.dumps(c) + "\n\n" for c in chunks)
                    + "data: [DONE]\n\n"
                ).encode()
                mime = "text/event-stream"
            else:
                msg = dict(
                    role="assistant",
                    content=None,
                    reasoning_content="hello",
                    reasoning_details=details,
                    tool_calls=[tc],
                )
                content = json.dumps(
                    dict(
                        **base,
                        object="chat.completion",
                        choices=[
                            dict(index=0, message=msg, finish_reason="tool_calls")
                        ],
                        usage={
                            "prompt_tokens": 12,
                            "completion_tokens": 4,
                            "total_tokens": 16,
                        },
                    )
                ).encode()
                mime = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", bodies, details
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def client(model, url, **kwargs):
    return LLM(
        model=model,
        base_url=url,
        api_key=SecretStr("synthetic"),
        native_tool_calling=True,
        num_retries=0,
        max_output_tokens=128,
        **kwargs,
    )


@pytest.mark.parametrize("stream", [False, True])
def test_openrouter_second_request(endpoint, stream):
    url, bodies, details = endpoint
    llm = client("openrouter/example/model", url, stream=stream)
    history = [
        Message(role="system", content=[TextContent(text="Test tools.")]),
        Message(role="user", content=[TextContent(text="Read.")]),
    ]
    result = (
        llm.completion(history, on_token=lambda _: None)
        if stream
        else llm.completion(history)
    )
    msg = Message.model_validate_json(result.message.model_dump_json())
    history.extend(
        [
            msg,
            Message(
                role="tool",
                name="read",
                tool_call_id="call_1",
                content=[TextContent(text="ok")],
            ),
        ]
    )
    llm.completion(history)
    wire = bodies[-1]["messages"][-2]
    assert wire["reasoning_details"] == details
    assert "reasoning_content" not in wire
    assert wire["tool_calls"][0]["id"] == "call_1"
    for dest in [
        client("openrouter/other", url),
        client(llm.model, url + "/elsewhere"),
        client("openai/example/model", url),
        client(llm.model, url, capability_overrides={"send_reasoning_content": False}),
    ]:
        out = dest.format_messages_for_llm([msg])[0]
        assert "reasoning_details" not in out and "reasoning_content" not in out


def test_scalar_replay_requires_route_capability(endpoint):
    url, bodies, _ = endpoint
    llm = client(
        "openai/ripple", url, capability_overrides={"send_reasoning_content": True}
    )
    m = llm.completion(
        [
            Message(role="system", content=[TextContent(text="Test.")]),
            Message(role="user", content=[TextContent(text="Read.")]),
        ]
    ).message
    assert llm.format_messages_for_llm([m])[0]["reasoning_content"] == "hello"
    for other in [
        client("openai/ripple", url),
        client(
            "openai/ripple",
            url + "/different",
            capability_overrides={"send_reasoning_content": True},
        ),
    ]:
        assert "reasoning_content" not in other.format_messages_for_llm([m])[0]


def test_replay_survives_conversation_close_and_resume(endpoint, tmp_path):
    from openhands.sdk import Agent, Conversation

    url, bodies, details = endpoint

    def conversation(conversation_id=None):
        return Conversation(
            agent=Agent(
                llm=client("openrouter/example/model", url, stream=False), tools=[]
            ),
            workspace=tmp_path,
            persistence_dir=tmp_path / "sessions",
            delete_on_close=False,
            conversation_id=conversation_id,
            visualizer=None,
            max_iteration_per_run=1,
        )

    first = conversation()
    try:
        first.send_message("Finish this task.")
        first.run()
        cid = first.id
    finally:
        first.close()
    second = conversation(cid)
    try:
        second.send_message("Continue with another task.")
        second.run()
    finally:
        second.close()
    assert len(bodies) == 2
    old = [m for m in bodies[1]["messages"] if m.get("tool_calls")]
    assert len(old) == 1
    assert old[0]["reasoning_details"] == details


def test_openrouter_env_endpoint_switch(monkeypatch, endpoint):
    url, _, _ = endpoint
    monkeypatch.setenv("OPENROUTER_API_BASE", url)
    llm = client("openrouter/example/model", None, stream=False)
    msg = llm.completion(
        [
            Message(role="system", content=[TextContent(text="Test.")]),
            Message(role="user", content=[TextContent(text="Read.")]),
        ]
    ).message
    assert "reasoning_details" in llm.format_messages_for_llm([msg])[0]
    monkeypatch.setenv("OPENROUTER_API_BASE", url + "/other")
    assert "reasoning_details" not in llm.format_messages_for_llm([msg])[0]
