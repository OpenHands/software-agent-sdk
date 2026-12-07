import asyncio
import json
import sys
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from unittest.mock import Mock
from uuid import uuid4

import httpx
import pytest
from litellm import ModelResponse

from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.models import StartConversationRequest
from openhands.agent_server.persistence.trajectory_archive import (
    DirectoryStore,
    coverage,
    read_seal,
    read_segments,
    seal_journal,
)
from openhands.agent_server.persistence.trajectory_provider_census import (
    read_final_hop_inventory,
)
from openhands.agent_server.persistence.trajectory_validation import (
    compare_verified_archive,
    read_witness,
)
from openhands.sdk import LLM, Agent, LocalConversation
from openhands.sdk.agent.acp_agent import ACPAgent
from openhands.sdk.critic import APIBasedCritic
from openhands.sdk.llm import Message, TextContent, llm as llm_module
from openhands.sdk.observability.trajectory_capture import (
    ShadowCapture,
    capture_run,
    use_admission,
)
from openhands.sdk.observability.trajectory_journal import Journal
from openhands.sdk.workspace import LocalWorkspace


def _read_archive(journal, tmp_path):
    store = DirectoryStore(tmp_path / "archive")
    return list(read_segments(store, read_seal(store, seal_journal(journal, store))))


def _enroll(monkeypatch, tmp_path):
    conversation_id = uuid4()
    root = tmp_path / "spool"
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_SPOOL", str(root))
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_IDS", str(conversation_id))
    return conversation_id, root


@pytest.mark.asyncio
async def test_idle_eviction_records_a_gap_for_a_running_title(tmp_path, monkeypatch):
    conversation_id, root = _enroll(monkeypatch, tmp_path)
    monkeypatch.setattr(
        "openhands.agent_server.event_service._TITLE_CLOSE_GRACE_SECONDS", 0.01
    )
    started = asyncio.Event()
    release = Event()
    loop = asyncio.get_running_loop()

    def completion(**kwargs):
        loop.call_soon_threadsafe(started.set)
        assert release.wait(5)
        return ModelResponse(
            id="late-title",
            model=kwargs["model"],
            choices=[
                {"index": 0, "message": {"role": "assistant", "content": "Late title"}}
            ],
        )

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", completion)
    request = StartConversationRequest(
        conversation_id=conversation_id,
        agent=Agent(llm=LLM(model="gpt-4o"), tools=[]),
        workspace=LocalWorkspace(working_dir=tmp_path / "workspace"),
    )
    async with ConversationService(
        conversations_dir=tmp_path / "conversations"
    ) as service:
        await service.start_conversation(request)
        events = await service.get_event_service(conversation_id)
        assert events is not None
        try:
            await events.send_message(
                Message(role="user", content=[TextContent(text="Wait for title")]),
                run=False,
            )
            await asyncio.wait_for(started.wait(), timeout=2)
            await asyncio.wait_for(service._evict_idle_conversations(0), timeout=2)
            assert not events.is_open()
            assert events.stored.title is None

            with Journal(root, str(conversation_id)).read() as (_, records):
                entries = [(record.kind, record.data) for record, _ in records]
            (gap,) = [data for kind, data in entries if kind == "capture_gap"]
            assert gap["kind"] == "title_generation"
            assert gap["error_type"] == "TimeoutError"
            assert any(kind == "attempt_start" for kind, _ in entries)
        finally:
            release.set()


def test_critic_records_exact_json_and_separate_http_attempts(tmp_path, monkeypatch):
    conversation_id, root = _enroll(monkeypatch, tmp_path)
    critic = APIBasedCritic(
        api_key="critic-transport-credential", mode="finish_and_message"
    )
    critic._template_renderer = Mock()
    critic._template_renderer.apply_chat_template.return_value = "rendered prompt"
    reply = {
        "id": "classification",
        "model": "actual-critic",
        "data": [{"probs": [0.8] * len(critic.all_labels)}],
        "usage": {"prompt_tokens": 9},
    }
    requests = []

    def classify(request):
        assert request.url.path.endswith("/classify")
        assert request.headers["Authorization"] == "Bearer critic-transport-credential"
        requests.append(json.loads(request.content))
        if len(requests) == 1:
            return httpx.Response(500, text="critic-transport-credential")
        return httpx.Response(200, json=reply)

    def completion(**kwargs):
        return ModelResponse(
            id="chat_1",
            model="gpt-4o",
            choices=[{"index": 0, "message": {"role": "assistant", "content": "done"}}],
        )

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", completion)
    with httpx.Client(transport=httpx.MockTransport(classify)) as client:
        critic._client = client
        conversation = LocalConversation(
            Agent(llm=LLM(model="openai/gpt-4o", api_key="local"), critic=critic),
            workspace=str(tmp_path),
            conversation_id=conversation_id,
            visualizer=None,
        )
        try:
            conversation.send_message("Please check the result")
            conversation.run()
        finally:
            conversation.close()

    records = _read_archive(Journal(root, str(conversation_id)), tmp_path)
    (operation,) = (
        row.record.data
        for row in records
        if row.record.kind == "operation_start"
        and row.record.data["operation"] == "critic"
    )
    starts = [
        row
        for row in records
        if row.record.kind == "attempt_start" and row.record.data["adapter"] == "critic"
    ]
    assert [row.model_input() for row in starts] == requests
    assert len(starts) == 2
    assert {row.record.data["operation_id"] for row in starts} == {
        operation["operation_id"]
    }
    attempts = [row.record.data["attempt_id"] for row in starts]
    assert [
        row.record.data["http_status"]
        for row in records
        if row.record.kind == "attempt_transport"
        and row.record.data["attempt_id"] in attempts
    ] == [500, 200]
    assert [
        row.record.data["status"]
        for row in records
        if row.record.kind == "attempt_end"
        and row.record.data["attempt_id"] in attempts
    ] == ["failed", "completed"]
    (response,) = (
        row.payloads[0]
        for row in records
        if row.record.kind == "attempt_response"
        and row.record.data["attempt_id"] in attempts
    )
    assert response == reply
    (usage,) = (
        row.record.data
        for row in records
        if row.record.kind == "attempt_usage"
        and row.record.data["attempt_id"] in attempts
    )
    assert usage["tokens"] == {"prompt_tokens": 9}
    assert usage["served_model"] == "actual-critic"
    assert usage["cost_usd"] is usage["cost_source"] is None
    assert "critic-transport-credential" not in str(records)


@pytest.fixture
def responses_provider():
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, request))
            response = {
                "id": "resp_probe",
                "object": "response",
                "created_at": 1,
                "model": request["model"],
                "status": "completed",
                "usage": {"input_tokens": 10, "output_tokens": 0, "total_tokens": 10},
                "output": [
                    {
                        "type": "message",
                        "id": "msg_probe",
                        "role": "assistant",
                        "status": "completed",
                        "content": [
                            {"type": "output_text", "text": "OK", "annotations": []}
                        ],
                    }
                ],
            }
            if request.get("stream"):
                event = {
                    "type": "response.completed",
                    "response": response,
                    "sequence_number": 1,
                }
                body = f"data: {json.dumps(event)}\n\n".encode()
                content_type = "text/event-stream"
            else:
                body = json.dumps(response).encode()
                content_type = "application/json"
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.mark.asyncio
@pytest.mark.parametrize("use_async", [False, True])
@pytest.mark.parametrize(
    ("model", "request_stream", "wire_stream"),
    [
        ("gpt-4o", True, True),
        ("gpt-4o", False, False),
        ("trajectory-unknown-model", True, False),
    ],
)
async def test_responses_witnesses_delivery_separate_from_request_stream(
    responses_provider, tmp_path, model, request_stream, wire_stream, use_async
):
    url, requests = responses_provider
    llm = LLM(
        model=f"openai/{model}",
        base_url=url,
        api_key="local",
        stream=request_stream,
        num_retries=0,
        max_output_tokens=16,
    )
    messages = [
        Message(role="system", content=[TextContent(text="Reply briefly")]),
        Message(role="user", content=[TextContent(text="Say OK")]),
    ]
    journal = Journal(tmp_path / "spool", "conversation")
    witness = Journal(tmp_path / "witness", "conversation")
    with capture_run(ShadowCapture(journal, witness), lambda: None, lambda: "finished"):
        if use_async:
            await llm.aresponses(messages, on_token=lambda _: None)
        else:
            llm.responses(messages, on_token=lambda _: None)

    ((path, wire_request),) = requests
    assert path == "/v1/responses"
    assert bool(wire_request.get("stream")) is wire_stream
    records = _read_archive(journal, tmp_path)
    (start,) = (row for row in records if row.record.kind == "attempt_start")
    (delivery,) = (
        row.record.data for row in records if row.record.kind == "attempt_transport"
    )
    attempt_id = start.record.data["attempt_id"]
    assert bool(start.model_input().get("stream")) is request_stream
    assert delivery == {
        "attempt_id": attempt_id,
        "boundary": "litellm_return",
        "delivery_mode": "streaming" if request_stream else "non_streaming",
        "wire_mode": "streaming" if wire_stream else "non_streaming",
    }
    assert (
        any(row.record.kind == "stream_fragment" for row in records) is request_stream
    )
    (usage,) = (
        row.record.data for row in records if row.record.kind == "attempt_usage"
    )
    reported = coverage(iter(records)).responses_stream_tokens_unavailable
    if request_stream and not wire_stream:
        assert usage["tokens"] is None
        assert usage["usage_status"] == "usage_missing"
        assert reported == [attempt_id]
    else:
        assert usage["tokens"] == {"prompt_tokens": 10, "completion_tokens": 0}
        assert "usage_status" not in usage
        assert reported == []
    with witness.read() as (_, items):
        assert any(
            record.data.get("key") == f"attempt_transport:{attempt_id}"
            for record, _ in items
        )


@pytest.mark.asyncio
async def test_enrolled_acp_turn_and_ask_expose_opaque_provider_gap(
    tmp_path, monkeypatch
):
    conversation_id, root = _enroll(monkeypatch, tmp_path)
    fake_server = (
        Path(__file__).parents[1] / "sdk" / "agent" / "fake_acp_models_server.py"
    )
    monkeypatch.setattr("openhands.sdk.agent.acp_agent._USAGE_UPDATE_TIMEOUT", 0)
    conversation = LocalConversation(
        ACPAgent(acp_command=[sys.executable, str(fake_server)]),
        workspace=str(tmp_path),
        conversation_id=conversation_id,
        visualizer=None,
    )
    try:
        conversation.send_message("Use the remote agent")
        await conversation.arun()
        assert conversation.ask_agent("Check the remote session") == "OK"
    finally:
        conversation.close()

    records = _read_archive(Journal(root, str(conversation_id)), tmp_path)
    starts = {
        row.record.data["operation_id"]: row.record.data["purpose"]
        for row in records
        if row.record.kind == "operation_start"
        and row.record.data["operation"] == "acp_prompt"
    }
    gaps = [
        row.record.data
        for row in records
        if row.record.kind == "capture_gap"
        and row.record.data["kind"] == "acp_internal_model_calls"
    ]
    assert [starts[gap["operation_id"]] for gap in gaps] == [
        "Run the next turn in the ACP agent",
        "Answer a follow-up question using the ACP session",
    ]
    assert not any(row.record.kind == "attempt_start" for row in records)
    assert coverage(iter(records)).observed_gaps == [
        "acp_internal_model_calls:UnobservableProvider",
        "acp_internal_model_calls:UnobservableProvider",
    ]


@pytest.mark.parametrize(
    ("instructions", "wire_override", "wire_temperature", "matches"),
    [
        ("Réponds brièvement.", None, 0, True),
        ("Réponds brièvement.", "Reply at length.", 0, False),
        ("Réponds brièvement.", "", 0, False),
        ("", None, 0, True),
        ("", None, 0.75, False),
        ("", None, None, False),
    ],
)
def test_responses_provider_census_verifies_instructions_and_temperature(
    tmp_path,
    monkeypatch,
    responses_provider,
    instructions,
    wire_override,
    wire_temperature,
    matches,
):
    url, requests = responses_provider
    send = llm_module.litellm_responses

    def override_options(**kwargs):
        kwargs["temperature"] = wire_temperature
        if wire_override is not None:
            kwargs["instructions"] = wire_override
        return send(**kwargs)

    monkeypatch.setattr(llm_module, "litellm_responses", override_options)
    llm = LLM(
        model="openai/gpt-4o",
        base_url=url,
        api_key="local",
        num_retries=0,
        stream=True,
        temperature=0.0,
    )
    journal = Journal(tmp_path / "spool", "conversation")
    witness = Journal(tmp_path / "witness", "conversation")
    capture = ShadowCapture(journal, witness, origin="evaluation")
    ticket = capture.admit()
    assert ticket is not None
    try:
        with (
            use_admission(ticket),
            capture_run(capture, lambda: None, lambda: "finished"),
        ):
            llm.responses(
                [
                    Message(role="system", content=[TextContent(text=instructions)]),
                    Message(role="user", content=[TextContent(text="Say OK")]),
                ],
                on_token=lambda _: None,
            )
    finally:
        capture.close()

    ((path, wire_request),) = requests
    assert path == "/v1/responses"
    observed_instructions = wire_request.get("instructions")
    assert observed_instructions == (
        wire_override if wire_override is not None else instructions or None
    )
    assert wire_request.get("temperature") == wire_temperature
    store = DirectoryStore(tmp_path / "archive")
    ref = seal_journal(journal, store)
    seal = read_seal(store, ref)
    (start,) = (
        row for row in read_segments(store, seal) if row.record.kind == "attempt_start"
    )
    archived_request = start.model_input()
    assert archived_request["instructions"] == (instructions or None)
    assert archived_request["temperature"] == 0.0
    base = [
        wire_request["model"],
        "input",
        wire_request["input"],
        wire_request.get("tools"),
    ]
    assert base == [
        archived_request["model"],
        "input",
        archived_request["input"],
        archived_request.get("tools"),
    ]
    admission = read_witness(witness, "evaluation", {ticket.run_id})
    recording = tmp_path / "final-hop.json"
    recording.write_text(
        json.dumps(
            {
                "conversation_id": admission.conversation_id,
                "requests": [{"path": path, "body": wire_request}],
            }
        )
    )
    observed = read_final_hop_inventory(recording)

    def compare_fingerprints(fingerprints, observation):
        manifest = {
            **admission.model_dump(mode="json"),
            "expected_through": seal.through,
            "expected_provider_requests": fingerprints,
            "provider_request_observation": observation,
        }
        return compare_verified_archive(store, ref, json.dumps(manifest).encode())

    def fingerprint(fields):
        return sha256(
            json.dumps(
                fields, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode()
        ).hexdigest()

    historical = observed.observation.model_dump(exclude={"fingerprint_version"})

    if instructions:
        legacy = compare_fingerprints([fingerprint(base)], historical)
        assert legacy["shadow_eligible"] is False
        assert legacy["shadow_gaps"] == ["provider_request_mismatch:1"]
        assert legacy["strict_delivery_authorization"] is None

    historical_fields = (
        base
        if observed_instructions is None
        else [*base, {"instructions": observed_instructions}]
    )
    old_report = compare_fingerprints([fingerprint(historical_fields)], historical)
    assert old_report["provider_request_observation"] == historical
    assert old_report["provider_requests_verified"] is (wire_override is None)

    assert observed.observation.fingerprint_version == 2
    report = compare_fingerprints(
        observed.fingerprints, observed.observation.model_dump()
    )
    assert report["provider_requests_verified"] is matches, (
        wire_request,
        archived_request,
    )
    assert report["shadow_eligible"] is matches
    assert report["shadow"]["responses_stream_tokens_unavailable"] == []
    if matches:
        assert report["strict_delivery_authorization"] is not None
    else:
        assert report["shadow_gaps"] == ["provider_request_mismatch:1"]
        assert report["strict_delivery_authorization"] is None
