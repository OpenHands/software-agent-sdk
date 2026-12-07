import asyncio
import hashlib
import json
import select
import stat
import subprocess
import sys
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from openhands.agent_server.persistence import trajectory_provider_census
from openhands.agent_server.persistence.trajectory import main
from openhands.agent_server.persistence.trajectory_archive import (
    DirectoryStore,
    seal_journal,
)
from openhands.agent_server.persistence.trajectory_provider_census import (
    ProviderCensusRecorder,
    provider_request_fingerprint,
    read_final_hop_inventory,
    read_provider_census,
)
from openhands.sdk.observability.trajectory_journal import Journal


def _fingerprint(*fields):
    wire = json.dumps(fields, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(wire.encode()).hexdigest()


def test_recorder_outputs_only_scoped_fingerprints_and_preserves_wire(
    tmp_path, monkeypatch, capsys
):
    conversation_id = uuid4()
    prefix = f"/_trajectory/{conversation_id}"
    app = FastAPI()
    received = []

    @app.post("/{endpoint:path}")
    async def accept(endpoint: str, request: Request):
        body = await request.body()
        received.append((endpoint, body, request.headers["authorization"]))
        return StreamingResponse(iter([b"data: result\n\n"]), status_code=429)

    @app.get("/v1/models")
    async def discover():
        return {"data": []}

    @app.get("/health")
    async def upstream_health():
        raise AssertionError("Health must not run a provider check")

    chat = (
        b' {"model":"chat","temperature":1.0,"messages":'
        b'[{"role":"user","content":"private prompt"}]} '
    )
    responses = {
        "model": "responses",
        "input": "private input",
        "instructions": "private instructions",
        "tools": [{"type": "function", "name": "example"}],
    }
    critic = {"model": "critic", "input": "private answer"}
    headers = {"Authorization": "Bearer private credential"}
    recorder = ProviderCensusRecorder(
        app, conversation_id=conversation_id, directory=tmp_path
    )
    closed = tmp_path / f"{conversation_id}.jsonl"
    with TestClient(recorder) as client:
        assert client.get("/health").is_success
        assert client.head("/health/readiness").is_success
        assert client.get(prefix + "/v1/models").json() == {"data": []}
        result = client.post(
            prefix + "/v1/chat/completions", content=chat, headers=headers
        )
        assert (result.status_code, result.content) == (429, b"data: result\n\n")
        client.post(prefix + "/v1/responses", json=responses, headers=headers)
        client.post(prefix + "/classify", json=critic, headers=headers)
        client.post(prefix + "/v1/chat/completions", content=chat, headers=headers)
        assert not closed.exists()

    assert (
        received[0]
        == received[-1]
        == ("v1/chat/completions", chat, headers["Authorization"])
    )
    assert b"private" not in closed.read_bytes()
    assert stat.S_IMODE(closed.stat().st_mode) == 0o600
    expected_chat = _fingerprint(
        "chat",
        "messages",
        json.loads(chat)["messages"],
        None,
        {"adapter": "chat", "options": {"temperature": 1}},
    )
    monkeypatch.setattr(sys, "argv", ["trajectory", "provider-census", str(closed)])
    main()
    inventory = json.loads(capsys.readouterr().out)
    assert inventory["observation"] == {
        "boundary": "gateway_ingress",
        "conversation_id": str(conversation_id),
        "fingerprint_version": 2,
        "source_sha256": hashlib.sha256(closed.read_bytes()).hexdigest(),
    }
    assert inventory["fingerprints"] == [
        expected_chat,
        _fingerprint(
            "responses",
            "input",
            responses["input"],
            responses["tools"],
            {"instructions": responses["instructions"]},
            {"adapter": "responses", "options": {}},
        ),
        _fingerprint(
            "critic",
            "input",
            critic["input"],
            None,
            {"adapter": "critic", "options": {}},
        ),
        expected_chat,
    ]
    with closed.open("ab") as stream:
        stream.write(b"\n")
    with pytest.raises(ValueError, match="Invalid provider census checkpoint"):
        read_provider_census(closed)


@pytest.mark.parametrize("version", [1, 2])
@pytest.mark.parametrize("command", ["witness", "witness-archive"])
def test_witness_validates_gateway_inventory_source(
    tmp_path, monkeypatch, capsys, version, command
):
    conversation = str(uuid4())
    path = tmp_path / f"{conversation}.jsonl"
    spool = tmp_path / "witness"
    journal = Journal(spool, conversation)
    journal.append("capture_contract", {"version": 2})
    if command == "witness-archive":
        store = DirectoryStore(tmp_path / "archive")
        seal = tmp_path / "seal.json"
        seal.write_text(seal_journal(journal, store).model_dump_json())
        runs = tmp_path / "runs.json"
        runs.write_text("[]")
        arguments = [str(store.root), str(seal), "--admitted-runs", str(runs)]
    else:
        arguments = [str(spool), conversation]
    fingerprint = _fingerprint("model", "input", "request", None)
    path.write_text(
        "\n".join(
            json.dumps(row)
            for row in (
                {"provider_census": version},
                {"sequence": 1, "sha256": fingerprint},
                {
                    "closed_through": 1,
                    "sha256": hashlib.sha256(fingerprint.encode()).hexdigest(),
                },
            )
        )
        + "\n"
    )
    inventory = read_provider_census(path)
    exported = tmp_path / "inventory.json"
    data = inventory.model_dump()
    if version == 1:
        del data["observation"]["fingerprint_version"]
    exported.write_text(json.dumps(data))

    def witness(option, source, *extra):
        monkeypatch.setattr(
            sys,
            "argv",
            ["trajectory", command, *arguments, option, str(source), *extra],
        )
        main()
        return json.loads(capsys.readouterr().out)

    def invalid_census(option, source):
        monkeypatch.setattr(
            sys,
            "argv",
            ["trajectory", "witness", str(spool), conversation, option, str(source)],
        )
        main()
        captured = capsys.readouterr()
        admission = json.loads(captured.out)
        assert admission["provider_census_status"] == "invalid"
        assert admission["expected_provider_requests"] is None
        return captured.err

    admission = witness("--expected-provider-requests", exported)
    assert admission == witness("--provider-census-recording", path)
    assert admission["expected_provider_requests"] == [fingerprint]
    assert (
        admission["provider_request_observation"] == inventory.observation.model_dump()
    )
    with pytest.raises(SystemExit) as failure:
        witness(
            "--expected-provider-requests",
            exported,
            "--provider-census-recording",
            str(path),
        )
    assert failure.value.code == 2
    assert "not allowed with argument" in capsys.readouterr().err

    for changed in (
        {**data, "observation": {**data["observation"], "source_sha256": "0" * 64}},
        {**data, "fingerprints": ["0" * 64]},
    ):
        exported.write_text(json.dumps(changed))
        assert "does not match its source SHA-256" in invalid_census(
            "--expected-provider-requests", exported
        )

    for duplicate, conflicting_value in (
        ("source_sha256", "0" * 64),
        ("fingerprints", ["0" * 64]),
        ("observation", {**data["observation"], "boundary": "provider_final_hop"}),
    ):
        exported.write_text(
            json.dumps(data).replace(
                f'"{duplicate}":',
                f'"{duplicate}": {json.dumps(conflicting_value)}, "{duplicate}":',
            )
        )
        assert "Duplicate field" in invalid_census(
            "--expected-provider-requests", exported
        )

    path.write_bytes(path.read_bytes().replace(b"\n", b"\r\n"))
    admission = witness("--provider-census-recording", path)
    assert admission["expected_provider_requests"] == [fingerprint]
    assert (
        admission["provider_request_observation"]["source_sha256"]
        == hashlib.sha256(path.read_bytes()).hexdigest()
    )

    with path.open("ab") as stream:
        stream.write(b"\n")
    assert "Invalid provider census checkpoint" in invalid_census(
        "--provider-census-recording", path
    )


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ('{"model":"m","input":"test","temperature":0,"temperature":1}', "Duplicate"),
        ('{"model":"m","input":"test","untracked":NaN}', "Invalid number"),
        ('{"model":"","input":"test"}', "name a model"),
    ],
)
def test_final_hop_reader_rejects_ambiguous_request_json(tmp_path, body, error):
    path = tmp_path / "requests.json"
    path.write_text(
        '{"conversation_id":"test","requests":[{"path":"/v1/responses","body":'
        + body
        + "}]}"
    )
    with pytest.raises(ValueError, match=error):
        read_final_hop_inventory(path)


def test_fingerprint_preserves_wire_options_and_adapter(tmp_path):
    base = {"input": "test", "model": "model"}
    reasoning = {"effort": "low"}
    sdk = {
        **base,
        "temperature": 1.0,
        "reasoning": {"effort": "high"},
        "extra_body": {"reasoning": reasoning},
        "stream": True,
        "tool_choice": None,
    }
    expected = provider_request_fingerprint(
        sdk, "input", adapter="responses", version=2, sdk_request=True
    )
    wire = {**base, "reasoning": reasoning, "temperature": 1, "stream": False}
    path = tmp_path / "requests.json"
    path.write_text(
        json.dumps(
            {
                "conversation_id": "test",
                "requests": [
                    {"path": "/v1/responses", "body": wire},
                    {"path": "/classify", "body": wire},
                    {
                        "path": "/responses",
                        "body": {**base, "extra_body": {"reasoning": reasoning}},
                    },
                    {"path": "/responses", "body": {**wire, "tool_choice": "none"}},
                ],
            }
        )
    )
    fingerprints = read_final_hop_inventory(path).fingerprints
    assert [fingerprint == expected for fingerprint in fingerprints] == [
        True,
        False,
        False,
        False,
    ]


def test_recorder_sequences_concurrent_complete_request_bodies(tmp_path):
    conversation_id = uuid4()
    path = f"/_trajectory/{conversation_id}/v1/responses"
    app = FastAPI()

    @app.post("/v1/responses")
    async def accept():
        return {"accepted": True}

    recorder = ProviderCensusRecorder(
        app, conversation_id=conversation_id, directory=tmp_path
    )

    async def send_concurrently():
        first_chunk = asyncio.Event()
        unblock = asyncio.Event()

        async def slowly():
            first_chunk.set()
            await unblock.wait()
            yield b'{"model":"model","input":"first"}'

        async with (
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=recorder), base_url="http://test"
            ) as client,
            asyncio.timeout(5),
        ):
            waiter = asyncio.create_task(client.post(path, content=slowly()))
            try:
                await first_chunk.wait()
                assert (
                    await client.post(path, json={"model": "model", "input": "second"})
                ).is_success
            finally:
                unblock.set()
                assert (await waiter).is_success

    with TestClient(recorder) as client:
        assert client.portal is not None
        client.portal.call(send_concurrently)

    assert read_provider_census(tmp_path / f"{conversation_id}.jsonl").fingerprints == [
        _fingerprint(
            "model", "input", "second", None, {"adapter": "responses", "options": {}}
        ),
        _fingerprint(
            "model", "input", "first", None, {"adapter": "responses", "options": {}}
        ),
    ]


@pytest.mark.parametrize(
    ("method", "path", "body", "status"),
    [
        ("POST", "/other", b"{}", 400),
        ("PATCH", "/v1/responses", b"{}", 400),
        ("POST", "/v1/responses", b"", 503),
        ("POST", "/v1/responses", b'{"model":"model"}', 503),
    ],
)
def test_scoped_gaps_prevent_a_final_checkpoint(tmp_path, method, path, body, status):
    conversation_id = uuid4()
    prefix = f"/_trajectory/{conversation_id}"
    with TestClient(
        ProviderCensusRecorder(
            FastAPI(), conversation_id=conversation_id, directory=tmp_path
        )
    ) as client:
        assert (
            client.post(
                prefix + "/v1/responses",
                json={"model": "model", "input": "already seen"},
            ).status_code
            == 404
        )
        assert client.request(method, prefix + path, content=body).status_code == status
    assert not (tmp_path / f"{conversation_id}.jsonl").exists()


@pytest.mark.parametrize(
    "path",
    [
        "/v1/chat/completions",
        "/_trajectory/00000000-0000-0000-0000-000000000000/v1/responses",
        "/v1/messages",
    ],
)
def test_unscoped_posts_do_not_reach_upstream_or_allow_a_seal(tmp_path, path):
    conversation_id = uuid4()
    scoped = f"/_trajectory/{conversation_id}/v1/responses"
    app = FastAPI()
    received = []

    @app.post("/{endpoint:path}")
    async def accept(endpoint: str):
        received.append(endpoint)
        return {"ok": True}

    with TestClient(
        ProviderCensusRecorder(app, conversation_id=conversation_id, directory=tmp_path)
    ) as client:
        body = {"model": "m", "input": "request"}
        assert client.post(scoped, json=body).is_success
        assert client.post(path, json=body).status_code == 404
        assert client.get("/ready").status_code == 503
    assert received == ["v1/responses"]
    assert not (tmp_path / f"{conversation_id}.jsonl").exists()


@pytest.mark.parametrize("scoped", [False, True])
def test_websocket_cannot_bypass_the_recorder(tmp_path, scoped):
    conversation_id = uuid4()
    prefix = f"/_trajectory/{conversation_id}"
    app = FastAPI()

    @app.websocket("/{endpoint:path}")
    async def upstream_websocket():
        raise AssertionError("WebSocket must not reach upstream")

    with TestClient(
        ProviderCensusRecorder(app, conversation_id=conversation_id, directory=tmp_path)
    ) as client:
        assert (
            client.post(
                prefix + "/v1/responses", json={"model": "m", "input": "request"}
            ).status_code
            == 404
        )
        with (
            pytest.raises(WebSocketDisconnect) as error,
            client.websocket_connect((prefix if scoped else "") + "/v1/realtime"),
        ):
            pytest.fail("WebSocket was accepted")
        assert error.value.code == 1008
    assert not (tmp_path / f"{conversation_id}.jsonl").exists()


def test_empty_recorder_does_not_publish_a_census(tmp_path):
    conversation_id = uuid4()
    recorder = ProviderCensusRecorder(
        FastAPI(), conversation_id=conversation_id, directory=tmp_path
    )
    with TestClient(recorder):
        assert not (tmp_path / f"{conversation_id}.jsonl").exists()
    with pytest.raises(FileNotFoundError):
        read_provider_census(tmp_path / f"{conversation_id}.jsonl")


def test_process_death_cannot_return_a_checkpoint_or_reopen_the_route(tmp_path):
    conversation_id = uuid4()
    script = """
import sys
from pathlib import Path
from uuid import UUID
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, sys.argv[3])
from trajectory_provider_census import ProviderCensusRecorder

recorder = ProviderCensusRecorder(
    FastAPI(), conversation_id=UUID(sys.argv[1]), directory=Path(sys.argv[2])
)
with TestClient(recorder) as client:
    client.post(
        f"/_trajectory/{sys.argv[1]}/v1/responses", json={"model": "m", "input": "one"}
    )
    print("ready", flush=True)
    sys.stdin.read()
"""
    args = [
        sys.executable,
        "-c",
        script,
        str(conversation_id),
        str(tmp_path),
        str(Path(trajectory_provider_census.__file__).parent),
    ]
    with subprocess.Popen(
        args, stdin=subprocess.PIPE, stdout=subprocess.PIPE
    ) as writer:
        try:
            assert writer.stdout is not None
            ready, _, _ = select.select([writer.stdout], [], [], 10)
            assert ready
            assert writer.stdout.readline() == b"ready\n"
            concurrent = subprocess.run(
                args, input=b"", capture_output=True, timeout=10
            )
            assert concurrent.returncode != 0
            assert b"FileExistsError" in concurrent.stderr
        finally:
            writer.kill()
            writer.wait(timeout=5)
    assert not (tmp_path / f"{conversation_id}.jsonl").exists()
    again = subprocess.run(args, input=b"", capture_output=True, timeout=10)
    assert again.returncode != 0 and b"FileExistsError" in again.stderr
