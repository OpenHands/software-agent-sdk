import asyncio
import hashlib
import json
import os
from pathlib import Path
from threading import Lock
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, PositiveInt
from starlette.requests import Request
from starlette.responses import Response
from starlette.types import ASGIApp, Message, Receive, Scope, Send


_FORMAT = {"provider_census": 1}
_CHAT = {"/chat/completions", "/v1/chat/completions"}
_RESPONSES = {"/responses", "/v1/responses"}
_CRITIC = {"/classify", "/v1/classify"}
_DISCOVERY = {"/models", "/v1/models", "/model/info", "/v1/model/info"}
_HEALTH = {"/health", "/ready", "/health/liveliness", "/health/readiness"}
_Hash = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]


class _Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    sequence: PositiveInt
    sha256: _Hash


class _Checkpoint(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    closed_through: PositiveInt
    sha256: _Hash


class ProviderRequestObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    conversation_id: str = Field(min_length=1)
    boundary: Literal["gateway_ingress", "provider_final_hop"]
    source_sha256: _Hash


class ProviderRequestInventory(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    observation: ProviderRequestObservation
    fingerprints: list[_Hash]


class _FinalHopRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str
    body: dict[str, Any]


class _FinalHopRecording(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversation_id: str = Field(min_length=1)
    requests: list[_FinalHopRequest]


def provider_request_fingerprint(
    request: dict[str, Any], input_key: str, *, responses: bool = False
) -> str:
    fields = [request.get("model"), input_key, request[input_key], request.get("tools")]
    if responses and (instructions := request.get("instructions")) is not None:
        fields.append({"instructions": instructions})
    normalized = json.dumps(
        fields,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )
    return hashlib.sha256(normalized.encode()).hexdigest()


def read_provider_census(path: Path) -> ProviderRequestInventory:
    if path.suffix != ".jsonl":
        raise ValueError("Expected a published provider census .jsonl file")
    with path.open("rb") as source:
        header = source.readline()
        if header.strip() != json.dumps(_FORMAT).encode():
            raise ValueError("Invalid provider census format")
        fingerprints = []
        checksum = hashlib.sha256()
        source_digest = hashlib.sha256(header)
        for line in source:
            source_digest.update(line)
            row = json.loads(line)
            if isinstance(row, dict) and "closed_through" in row:
                checkpoint = _Checkpoint.model_validate(row)
                if (
                    checkpoint.closed_through != len(fingerprints)
                    or checkpoint.sha256 != checksum.hexdigest()
                    or source.read(1)
                ):
                    raise ValueError("Invalid provider census checkpoint")
                return ProviderRequestInventory(
                    observation=ProviderRequestObservation(
                        conversation_id=str(UUID(path.stem)),
                        boundary="gateway_ingress",
                        source_sha256=source_digest.hexdigest(),
                    ),
                    fingerprints=fingerprints,
                )
            receipt = _Receipt.model_validate(row)
            if receipt.sequence != len(fingerprints) + 1:
                raise ValueError("Discontinuous provider census")
            fingerprints.append(receipt.sha256)
            checksum.update(receipt.sha256.encode("ascii"))
    raise ValueError("Provider census is missing its final checkpoint")


def read_final_hop_inventory(path: Path) -> ProviderRequestInventory:
    source = path.read_bytes()
    recording = _FinalHopRecording.model_validate_json(source)
    return ProviderRequestInventory(
        observation=ProviderRequestObservation(
            conversation_id=recording.conversation_id,
            boundary="provider_final_hop",
            source_sha256=hashlib.sha256(source).hexdigest(),
        ),
        fingerprints=[_fingerprint(row.path, row.body) for row in recording.requests],
    )


class _ReceiptWriter:
    def __init__(self, path: Path) -> None:
        self._pid = os.getpid()
        self._publish_path = path
        self._path = path.with_suffix(".open")
        self._sequence = 0
        self._checksum = hashlib.sha256()
        self._lock = Lock()
        self._closed = False
        fd = os.open(self._path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as stream:
            stream.write(json.dumps(_FORMAT).encode() + b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def append(self, fingerprint: str) -> None:
        self._check_process()
        with self._lock:
            if self._closed:
                raise ValueError("Provider census is closed")
            sequence = self._sequence + 1
            self._write({"sequence": sequence, "sha256": fingerprint})
            self._sequence = sequence
            self._checksum.update(fingerprint.encode("ascii"))

    def close(self, *, complete: bool) -> None:
        self._check_process()
        with self._lock:
            if self._closed:
                return
            self._closed = True
            if complete and self._sequence:
                self._write(
                    {
                        "closed_through": self._sequence,
                        "sha256": self._checksum.hexdigest(),
                    }
                )
                # Retain the reserved name to prevent reopening this route.
                os.link(self._path, self._publish_path)

    def _check_process(self) -> None:
        if os.getpid() != self._pid:
            raise ValueError("Provider census requires a single proxy worker")

    def _write(self, record: dict[str, int | str]) -> None:
        with self._path.open("ab") as stream:
            stream.write(json.dumps(record).encode() + b"\n")
            stream.flush()
            os.fsync(stream.fileno())


class ProviderCensusRecorder:
    def __init__(self, app: ASGIApp, *, conversation_id: UUID, directory: Path) -> None:
        self._app = app
        self._prefix = f"/_trajectory/{conversation_id}"
        self._writer = _ReceiptWriter(directory / f"{conversation_id}.jsonl")
        self._ready = False
        self._complete = True
        self._pending = 0
        self._order = asyncio.Lock()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(scope, receive, send)
            return
        if scope["type"] == "websocket":
            self._complete = False
            await send({"type": "websocket.close", "code": 1008})
            return
        if scope["type"] != "http":
            self._complete = False
            raise ValueError("Unsupported provider census protocol")

        path = scope["path"]
        method = scope["method"]
        ready = self._ready and self._complete
        if method in ("GET", "HEAD") and path in _HEALTH:
            await Response(status_code=200 if ready else 503)(scope, receive, send)
            return
        if not path.startswith(self._prefix + "/"):
            self._complete = False
            await Response(status_code=404)(scope, receive, send)
            return
        if not ready:
            await Response(status_code=503)(scope, receive, send)
            return
        path = path.removeprefix(self._prefix)
        forwarded = {**scope, "path": path, "raw_path": path.encode()}
        if method in ("GET", "HEAD") and path in _DISCOVERY:
            await self._app(forwarded, receive, send)
            return
        if method != "POST" or path not in _CHAT | _RESPONSES | _CRITIC:
            self._complete = False
            await Response(status_code=400)(scope, receive, send)
            return

        self._pending += 1
        try:
            body = await Request(scope, receive).body()
            async with self._order:
                if not self._ready or not self._complete:
                    raise ValueError("Provider census no longer accepts requests")
                await asyncio.to_thread(self._record, path, body)
        except asyncio.CancelledError:
            self._complete = False
            raise
        except Exception:
            self._complete = False
            await Response(status_code=503)(scope, receive, send)
            return
        finally:
            self._pending -= 1

        buffered: bytes | None = body

        async def replay() -> Message:
            nonlocal buffered
            if buffered is None:
                return await receive()
            message = {"type": "http.request", "body": buffered, "more_body": False}
            buffered = None
            return message

        await self._app(forwarded, replay, send)

    def _record(self, path: str, body: bytes) -> None:
        self._writer.append(_fingerprint(path, json.loads(body)))

    async def _lifespan(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def lifecycle_send(message: Message) -> None:
            if message["type"] == "lifespan.startup.complete":
                self._ready = True
            if message["type"] == "lifespan.shutdown.complete":
                self._ready = False
                await asyncio.to_thread(
                    self._writer.close,
                    complete=self._complete and self._pending == 0,
                )
            await send(message)

        await self._app(scope, receive, lifecycle_send)


def _fingerprint(path: str, request: Any) -> str:
    if path not in _CHAT | _RESPONSES | _CRITIC:
        raise ValueError("Unsupported provider request path")
    if not isinstance(request, dict) or not isinstance(request.get("model"), str):
        raise ValueError("Provider request must name a model")
    key = "messages" if path in _CHAT else "input"
    if key not in request:
        raise ValueError("Provider request is missing its input")
    return provider_request_fingerprint(request, key, responses=path in _RESPONSES)


def litellm_recorder() -> ASGIApp:
    from litellm.proxy.proxy_server import app

    return ProviderCensusRecorder(
        app,
        conversation_id=UUID(os.environ["OPENHANDS_PROVIDER_CENSUS_CONVERSATION"]),
        directory=Path(os.environ["OPENHANDS_PROVIDER_CENSUS_DIRECTORY"]),
    )
