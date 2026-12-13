import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from weakref import WeakMethod

from litellm.litellm_core_utils.streaming_handler import CustomStreamWrapper
from litellm.types.utils import ModelResponse
from openai.types.chat import ChatCompletionChunk

from openhands.sdk.llm.utils.provider_usage import (
    ProviderUsage,
    reported_token_fields,
    reported_usage_cost,
)


_OLLAMA_FINGERPRINT = "fp_ollama"
_OLLAMA_NORMALIZED_ID = re.compile(
    r"chatcmpl-[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
)


def _expects_ollama_normalization(fingerprint: object, fields: object) -> bool:
    return fingerprint == _OLLAMA_FINGERPRINT and not (
        isinstance(fields, Mapping)
        and isinstance(fields.get("original_response_id"), str)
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
    _wire_expects_ollama_normalization: bool = False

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
        self._wire_expects_ollama_normalization = _expects_ollama_normalization(
            body.get("system_fingerprint"), body.get("provider_specific_fields")
        )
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
        if not isinstance(chunk.id, str) or not chunk.id:
            self._id_conflict = True
        elif self._response_id is None:
            self._response_id = chunk.id
            self._wire_expects_ollama_normalization = _expects_ollama_normalization(
                chunk.system_fingerprint,
                (chunk.model_extra or {}).get("provider_specific_fields"),
            )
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
        if self._usage is not None and usage != self._usage:
            self._usage_conflict = True
        self._usage = usage
        self._source = "chat_stream_usage"

    def _matches_ollama_normalization(self, response: ModelResponse) -> bool:
        fields = (response.model_extra or {}).get("provider_specific_fields")
        return (
            self._wire_expects_ollama_normalization
            and response.system_fingerprint == _OLLAMA_FINGERPRINT
            and isinstance(fields, Mapping)
            and fields.get("original_response_id") == self._response_id
            and _OLLAMA_NORMALIZED_ID.fullmatch(response.id) is not None
        )

    def bind(self, response: ModelResponse) -> ProviderUsage | None:
        response_id = self._response_id
        matches = response.id == response_id or self._matches_ollama_normalization(
            response
        )
        if self._id_conflict or (
            response_id and not matches and self._source != "raw_chat_usage"
        ):
            return ProviderUsage(
                stream_id_conflict=True,
                stream_model_conflict=self._model_conflict,
                stream_usage_conflict=self._usage_conflict,
            )
        if not response_id or not matches:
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
