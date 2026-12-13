"""A tiny in-memory Cloud receiver implementing trajectory protocol v1."""

import asyncio
import json
from collections import defaultdict, deque
from dataclasses import dataclass, field

import httpx


MAX_ROWS = 1000
MAX_BYTES = 4 * 1024 * 1024
MAX_ROW_BYTES = 32 * 1024 * 1024


@dataclass
class Stored:
    acked_through: int = 0
    segments: dict[tuple[int, int], bytes] = field(default_factory=dict)

    def rows(self) -> list[bytes]:
        return [
            line
            for _, body in sorted(self.segments.items())
            for line in body.splitlines(keepends=True)
        ]


class Receiver:
    """Stores segments and a head per capture; scripted faults come first."""

    def __init__(self) -> None:
        self.captures: dict[str, Stored] = defaultdict(Stored)
        self.requests: list[tuple[str, str, int | None]] = []
        self.faults: deque[httpx.Response | str] = deque()
        self.waf_marker: bytes | None = None
        self.hang = False
        self.transport = httpx.MockTransport(self.handle)

    async def handle(self, request: httpx.Request) -> httpx.Response:
        _, _, conversation, capture = request.url.path.rsplit("/", 3)
        key = f"{conversation}/{capture}"
        first = request.url.params.get("first")
        self.requests.append((request.method, key, int(first) if first else None))
        if self.hang:
            await asyncio.sleep(3600)
        if self.waf_marker is not None and self.waf_marker in request.content:
            return httpx.Response(403, text="<html>Forbidden</html>")
        if self.faults:
            fault = self.faults.popleft()
            if fault == "lose_ack":
                self._store(self.captures[key], request)
                raise httpx.ReadError("connection reset", request=request)
            assert isinstance(fault, httpx.Response)
            return fault
        stored = self.captures[key]
        if request.method == "GET":
            return httpx.Response(200, json={"acked_through": stored.acked_through})
        return self._store(stored, request)

    def _store(self, stored: Stored, request: httpx.Request) -> httpx.Response:
        body = request.content
        lines = body.split(b"\n")[:-1]
        if not body.endswith(b"\n") or any(not line for line in lines):
            return httpx.Response(422)
        if len(lines) > 1 and (len(lines) > MAX_ROWS or len(body) > MAX_BYTES):
            return httpx.Response(413)
        if len(body) > MAX_ROW_BYTES:
            return httpx.Response(413)
        first = int(request.url.params["first"])
        last = first + len(lines) - 1
        conversation, capture = request.url.path.rsplit("/", 2)[-2:]
        for seq, line in enumerate(lines, first):
            row = json.loads(line)
            if row["seq"] != seq or (row["kind"] == "capture_start") != (seq == 1):
                return httpx.Response(422)
            if seq == 1 and (
                row["data"]["conversation_id"] != conversation
                or row["data"]["capture_id"] != capture
            ):
                return httpx.Response(422)
        existing = stored.segments.get((first, last))
        if existing is not None:
            if existing != body:
                return httpx.Response(422)
            return httpx.Response(200, json={"acked_through": stored.acked_through})
        if first != stored.acked_through + 1:
            return httpx.Response(409, json={"acked_through": stored.acked_through})
        stored.segments[(first, last)] = body
        stored.acked_through = last
        return httpx.Response(200, json={"acked_through": last})
