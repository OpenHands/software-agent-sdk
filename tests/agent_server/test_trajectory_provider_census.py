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
from openhands.agent_server.persistence.trajectory_provider_census import (
    ProviderCensusRecorder,
    read_provider_census,
)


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

    chat = b' {"model":"chat","messages":[{"role":"user","content":"private prompt"}]} '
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
    expected_chat = _fingerprint("chat", "messages", json.loads(chat)["messages"], None)
    monkeypatch.setattr(sys, "argv", ["trajectory", "provider-census", str(closed)])
    main()
    inventory = json.loads(capsys.readouterr().out)
    assert inventory["observation"] == {
        "boundary": "gateway_ingress",
        "conversation_id": str(conversation_id),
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
        ),
        _fingerprint("critic", "input", critic["input"], None),
        expected_chat,
    ]
    with closed.open("ab") as stream:
        stream.write(b"\n")
    with pytest.raises(ValueError, match="Invalid provider census checkpoint"):
        read_provider_census(closed)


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
        _fingerprint("model", "input", "second", None),
        _fingerprint("model", "input", "first", None),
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
