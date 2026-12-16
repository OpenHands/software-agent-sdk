"""Stream `llm.acompletion(..., stream=True, on_token=...)` from a transport
that hands back a synchronous iterable of chunks instead of an async one, and
compare it with the same chunks as an async iterable.

LiteLLM's own `acompletion` returns an async stream; a wrapped or instrumented
transport can return a plain generator, which the SDK accepts. The program
stands in for LiteLLM's `acompletion` with a function that yields three real
LiteLLM `ModelResponseStream` chunks ("Hello", " world", "!") and records, in
order, each chunk it yields and each `on_token` call.

Usage: sync_stream.py
Scenarios, each for kind `sync` and `async`:
  ok              the three chunks, then the end of the stream
  provider_error  the provider raises right after the first chunk
  callback_error  the callback raises on the first chunk
"""

import asyncio
from unittest.mock import patch

from litellm.types.utils import Delta, ModelResponseStream, StreamingChoices
from pydantic import SecretStr
from sdk_verify import emit

from openhands.sdk import LLM
from openhands.sdk.llm import Message, TextContent


WORDS = ["Hello", " world", "!"]


def make_llm() -> LLM:
    return LLM(
        model="gpt-4o",
        usage_id="sync-stream",
        api_key=SecretStr("offline"),
        num_retries=1,
        retry_min_wait=0,
        retry_max_wait=0,
    )


async def scenario(kind: str, name: str) -> dict:
    events: list[str] = []
    stream_flags: list = []

    def produce():
        for i, word in enumerate(WORDS):
            events.append(f"yield:{i}")
            yield ModelResponseStream(
                model="gpt-4o",
                id="chunk",
                created=1700000000,
                choices=[
                    StreamingChoices(
                        index=0,
                        finish_reason="stop" if i == len(WORDS) - 1 else None,
                        delta=Delta(
                            content=word, role="assistant" if i == 0 else None
                        ),
                    )
                ],
            )
            if i == 0 and name == "provider_error":
                events.append("provider_error")
                raise RuntimeError("provider stopped")
        events.append("end")

    async def produce_async():
        for item in produce():
            yield item

    async def transport(**kwargs):
        stream_flags.append(kwargs.get("stream"))
        return produce() if kind == "sync" else produce_async()

    def on_token(chunk) -> None:
        events.append("callback:" + chunk.choices[0].delta.content)
        if name == "callback_error":
            raise RuntimeError("callback stopped")

    text = error = None
    with patch("openhands.sdk.llm.llm.litellm_acompletion", new=transport):
        try:
            response = await make_llm().acompletion(
                messages=[Message(role="user", content=[TextContent(text="Hi")])],
                stream=True,
                on_token=on_token,
            )
            text = "".join(getattr(c, "text", "") for c in response.message.content)
        except Exception as exc:  # report it; the recipe judges
            error = f"{type(exc).__name__}: {exc}"[:200]

    def index(event: str) -> int | None:
        return events.index(event) if event in events else None

    first_callback = index("callback:Hello")
    return {
        "events": events,
        "transport_calls": len(stream_flags),
        "stream_requested": stream_flags[:1] == [True],
        "text": text,
        "error": error,
        "callbacks": [e for e in events if e.startswith("callback:")],
        # True when "Hello" reached on_token before the provider made chunk 2
        "first_callback_before_second_yield": first_callback is not None
        and (index("yield:1") is None or first_callback < index("yield:1")),
        "chunks_made": sum(e.startswith("yield:") for e in events),
    }


async def main() -> dict:
    result: dict = {"ok": True}
    for kind in ("async", "sync"):
        result[kind] = {
            name: await scenario(kind, name)
            for name in ("ok", "provider_error", "callback_error")
        }
    return result


emit(asyncio.run(main()))
