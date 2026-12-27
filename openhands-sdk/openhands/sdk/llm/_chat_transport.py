import json
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from weakref import WeakMethod

from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper
from openai.types.chat import ChatCompletionChunk

from openhands.sdk.llm.utils.provider_usage import (
    ProviderUsage,
    reported_token_fields,
    reported_usage_cost,
)


@dataclass(slots=True)
class ChatTransport:
    on_body: Callable[[str], None] | None = None
    _response_id: str | None = None
    _model: str | None = None
    _usage: dict[str, Any] | None = None
    _source: str | None = None
    _id_conflict: bool = False
    _model_conflict: bool = False
    _usage_conflict: bool = False
    _stream_counts: dict[str, int] = field(default_factory=dict)

    def observe_request(self, kwargs: dict[str, Any]) -> dict[str, Any]:
        if kwargs.get("stream"):
            return kwargs
        previous = kwargs.get("logger_fn")

        def observe(details: dict[str, Any]) -> None:
            if details.get("log_event_type") == "post_api_call":
                body = details.get("original_response")
                if isinstance(body, str) and body:
                    if self.on_body is not None:
                        self.on_body(body)
                    try:
                        self._observe_body(json.loads(body))
                    except (ValueError, RecursionError):
                        self._response_id = None
            if callable(previous):
                previous(details)

        return {**kwargs, "logger_fn": observe}

    def _observe_body(self, body: object) -> None:
        if not isinstance(body, Mapping):
            return
        response_id = body.get("id")
        self._response_id = response_id if isinstance(response_id, str) else None
        model = body.get("model")
        self._model = model if isinstance(model, str) and model else None
        usage = body.get("usage")
        self._usage = usage if isinstance(usage, dict) else None
        self._source = "raw_chat_usage"

    def observe_stream(self, stream: object) -> None:
        if type(stream) is not CustomStreamWrapper or "chunk_creator" in vars(stream):
            return
        try:
            create = WeakMethod(stream.chunk_creator)
        except TypeError:
            return

        def observe(chunk: Any) -> Any:
            # LiteLLM can estimate missing usage or insert zeros during conversion.
            if isinstance(chunk, ChatCompletionChunk):
                try:
                    self._observe_chunk(chunk)
                except Exception:
                    self._usage_conflict = True
            convert = create()
            assert convert is not None
            return convert(chunk=chunk)

        stream.chunk_creator = observe

    def _observe_chunk(self, chunk: ChatCompletionChunk) -> None:
        if isinstance(chunk.id, str) and chunk.id.strip():
            if self._response_id is None:
                self._response_id = chunk.id
            elif self._response_id != chunk.id:
                self._id_conflict = True
        if isinstance(chunk.model, str) and chunk.model:
            if self._model is None:
                self._model = chunk.model
            elif self._model != chunk.model:
                self._model_conflict = True
        if chunk.usage is None:
            return
        usage = chunk.usage.model_dump(exclude_unset=True, warnings=False)
        counts = reported_token_fields(usage, responses=False, primary_zero=True)
        total = usage.get("total_tokens")
        if type(total) is int and total >= 0:
            counts["total_tokens"] = total
        if not counts and reported_usage_cost(usage) is None:
            return
        if any(
            value < self._stream_counts.get(key, 0) for key, value in counts.items()
        ):
            self._usage_conflict = True
        self._stream_counts.update(counts)
        self._usage = usage
        self._source = "chat_stream_usage"

    def bind(self, response_id: str) -> ProviderUsage | None:
        if self._source == "chat_stream_usage" and not response_id.strip():
            response_id = self._response_id or ""
        mismatch = self._response_id and response_id != self._response_id
        if self._id_conflict or (mismatch and self._source != "raw_chat_usage"):
            return ProviderUsage(
                stream_id_conflict=True,
                stream_model_conflict=self._model_conflict,
                stream_usage_conflict=self._usage_conflict,
            )
        if not response_id or response_id != self._response_id:
            return None
        usage = None if self._usage_conflict else self._usage
        return ProviderUsage(
            response_id=response_id,
            model=None if self._model_conflict else self._model,
            stream_model_conflict=self._model_conflict,
            stream_usage_conflict=self._usage_conflict,
            source=self._source if usage is not None else None,
            tokens=reported_token_fields(usage, responses=False, primary_zero=True)
            if usage is not None
            else None,
            cost=reported_usage_cost(usage) if usage is not None else None,
        )
