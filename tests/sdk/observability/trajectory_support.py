"""A scripted OpenAI-compatible provider and a small agent for capture tests."""

import json
import sqlite3
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from typing import Any, ClassVar, Self
from uuid import UUID

from pydantic import SecretStr

from openhands.sdk import Action, Agent, Observation, Tool, ToolDefinition
from openhands.sdk.conversation import LocalConversation
from openhands.sdk.event import MessageEvent
from openhands.sdk.llm import LLM, Message, TextContent
from openhands.sdk.observability.trajectory_journal import iter_rows, last_row
from openhands.sdk.tool import ToolExecutor, register_tool


COST_HEADER = "x-litellm-response-cost"


@dataclass
class Reply:
    status: int = 200
    body: dict[str, Any] = field(default_factory=dict)
    chunks: list[dict[str, Any]] | None = None
    cost: str | None = None


def _message(content: str | None, tool_calls: list[dict[str, Any]] | None) -> dict:
    return {"role": "assistant", "content": content, "tool_calls": tool_calls}


def _completion(index: int, message: dict[str, Any], finish: str) -> dict[str, Any]:
    return {
        "id": f"chatcmpl-{index}",
        "object": "chat.completion",
        "created": 1,
        "model": "gpt-4o-mini",
        "choices": [{"index": 0, "message": message, "finish_reason": finish}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 3, "total_tokens": 14},
    }


def text_reply(text: str, *, cost: str | None = "0.0005") -> Reply:
    return Reply(body=_completion(0, _message(text, None), "stop"), cost=cost)


def tool_reply(text: str, *, call_id: str = "call_1") -> Reply:
    call = {
        "id": call_id,
        "type": "function",
        "function": {"name": EchoTool.name, "arguments": json.dumps({"text": text})},
    }
    return Reply(body=_completion(0, _message(None, [call]), "tool_calls"))


def error_reply(status: int = 500) -> Reply:
    return Reply(status=status, body={"error": {"message": "unavailable"}})


def streamed_reply(text: str) -> Reply:
    base = {"id": "chatcmpl-s", "object": "chat.completion.chunk", "created": 1}
    base["model"] = "gpt-4o-mini"
    chunks = [
        {**base, "choices": [{"index": 0, "delta": {"role": "assistant"}}]},
        *(
            {**base, "choices": [{"index": 0, "delta": {"content": part}}]}
            for part in text.split(" ")
        ),
        {**base, "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]},
    ]
    return Reply(chunks=chunks, cost="0.0007")


class Provider:
    """Answers chat completions with the scripted replies, in order."""

    def __init__(self) -> None:
        self.replies: deque[Reply] = deque()
        self.requests: list[dict[str, Any]] = []
        provider = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers["Content-Length"])
                provider.requests.append(json.loads(self.rfile.read(length)))
                reply = provider.replies.popleft()
                self.send_response(reply.status)
                if reply.cost is not None:
                    self.send_header(COST_HEADER, reply.cost)
                if reply.chunks is None:
                    data = json.dumps(reply.body).encode()
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                    return
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Connection", "close")
                self.end_headers()
                for chunk in reply.chunks:
                    self.wfile.write(f"data: {json.dumps(chunk)}\n\n".encode())
                self.wfile.write(b"data: [DONE]\n\n")
                self.close_connection = True

            def log_message(self, format: str, *args: object) -> None:
                pass

        self._server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._thread = Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self.url = f"http://127.0.0.1:{self._server.server_port}/v1"

    def script(self, *replies: Reply) -> None:
        self.replies.extend(replies)

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()


class EchoAction(Action):
    text: str


class EchoObservation(Observation):
    pass


class EchoExecutor(ToolExecutor[EchoAction, EchoObservation]):
    def __call__(self, action: EchoAction, conversation=None) -> EchoObservation:
        return EchoObservation.from_text(action.text)


class EchoTool(ToolDefinition[EchoAction, EchoObservation]):
    name: ClassVar[str] = "echo"

    @classmethod
    def create(cls, conv_state, **params) -> list[Self]:
        return [
            cls(
                description="Echo the text back.",
                action_type=EchoAction,
                observation_type=EchoObservation,
                executor=EchoExecutor(),
            )
        ]


register_tool(EchoTool.name, EchoTool)


def llm(provider: Provider, **overrides: Any) -> LLM:
    settings: dict[str, Any] = {
        "model": "openai/gpt-4o-mini",
        "base_url": provider.url,
        "api_key": SecretStr("test-key"),
        "usage_id": "agent",
        "num_retries": 2,
        "retry_min_wait": 0,
        "retry_max_wait": 0,
        **overrides,
    }
    return LLM(**settings)


def conversation(
    provider: Provider,
    root: Path,
    conversation_id: UUID,
    *,
    workspace: Path | None = None,
    **llm_overrides: Any,
) -> LocalConversation:
    callbacks = [lambda _chunk: None] if llm_overrides.get("stream") else []
    return LocalConversation(
        agent=Agent(llm=llm(provider, **llm_overrides), tools=[Tool(name="echo")]),
        workspace=workspace or root / "workspace",
        persistence_dir=root / "conversations",
        conversation_id=conversation_id,
        token_callbacks=callbacks,
        visualizer=None,
        delete_on_close=False,
    )


@contextmanager
def opened(*args: Any, **kwargs: Any) -> Iterator[LocalConversation]:
    with closing(conversation(*args, **kwargs)) as conv:
        yield conv


def journals(spool: Path, conversation_id: UUID) -> list[Path]:
    return sorted((spool / conversation_id.hex).glob("*.sqlite3"))


def wait_for(condition: Callable[[], object], timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        time.sleep(0.01)


def started_journal(spool: Path, conversation_id: UUID) -> Path:
    """Wait until the capture's journal holds its first row; return it."""

    def started() -> bool:
        with suppress(sqlite3.Error):
            return any(last_row(path)[0] for path in journals(spool, conversation_id))
        return False

    wait_for(started)
    (journal,) = journals(spool, conversation_id)
    return journal


def message_event(text: str) -> MessageEvent:
    return MessageEvent(
        source="user",
        llm_message=Message(role="user", content=[TextContent(text=text)]),
    )


def rows(journal: Path) -> list[dict[str, Any]]:
    return [json.loads(row) for row in iter_rows(journal)]


def kinds(journal_rows: list[dict[str, Any]]) -> list[str]:
    return [
        f"{row['kind']}:{row['data']['kind']}"
        if row["kind"] == "capture_gap"
        else row["kind"]
        for row in journal_rows
    ]


def payload(journal_rows: list[dict[str, Any]], ref: dict[str, str]) -> Any:
    key = ref["$payload"]
    return next(row["payloads"][key] for row in journal_rows if key in row["payloads"])


class WaitExecutor(ToolExecutor[EchoAction, EchoObservation]):
    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()

    def __call__(self, action: EchoAction, conversation=None) -> EchoObservation:
        self.started.set()
        if not self.release.wait(10):
            raise TimeoutError("the test did not release the tool")
        return EchoObservation.from_text(action.text)


class WaitTool(ToolDefinition[EchoAction, EchoObservation]):
    name: ClassVar[str] = "wait"

    @classmethod
    def create(cls, conv_state, **params) -> list[Self]:
        return [
            cls(
                description="Wait until released, then echo the text.",
                action_type=EchoAction,
                observation_type=EchoObservation,
                executor=WaitExecutor(),
            )
        ]


register_tool(WaitTool.name, WaitTool)
