from collections.abc import Callable, Mapping
from copy import copy
from dataclasses import dataclass, replace
from typing import Any, Literal
from weakref import WeakMethod

import httpx
from litellm.llms.custom_httpx.http_handler import (
    AsyncHTTPHandler,
    HTTPHandler,
    get_async_httpx_client,
    get_httpx_client,
)
from litellm.responses.streaming_iterator import (
    ResponsesAPIStreamingIterator,
    SyncResponsesAPIStreamingIterator,
)
from litellm.types.llms.openai import (
    ResponseCompletedEvent,
    ResponsesAPIResponse,
    ResponsesAPIStreamingResponse,
)

from openhands.sdk.llm.utils.provider_usage import (
    ObservedCostHeader,
    ResponsesUsageObservation,
    matches_responses_wire_id,
    observed_cost_header,
    responses_buffered_usage,
    responses_stream_usage,
)


_HTTP_RESPONSES_PROVIDERS = {
    "openai",
    "azure",
    "litellm_proxy",
    "openai_like",
    "openrouter",
}
_RESPONSES_CALLS = {"responses", "aresponses"}


def responses_wire_mode(
    headers: object,
) -> Literal["streaming", "non_streaming", "unknown"]:
    if isinstance(headers, Mapping):
        content_type = headers.get("content-type")
        if isinstance(content_type, str):
            mime_type = content_type.partition(";")[0].strip().lower()
            if mime_type == "text/event-stream":
                return "streaming"
            if mime_type == "application/json" or mime_type.endswith("+json"):
                return "non_streaming"
    return "unknown"


@dataclass(slots=True)
class ResponsesTransport:
    collect_tokens: bool
    usage: ResponsesUsageObservation | None = None
    buffered: bool = False
    buffered_header: ObservedCostHeader | None = None

    def with_observed_client(
        self, kwargs: dict[str, Any], *, use_async: bool
    ) -> dict[str, Any]:
        provider = kwargs.get("custom_llm_provider")
        if (
            not isinstance(provider, str)
            or provider not in _HTTP_RESPONSES_PROVIDERS
            or kwargs.get("use_chat_completions_api")
        ):
            return kwargs
        client = kwargs.get("client")
        params = {"ssl_verify": kwargs.get("ssl_verify")}
        if use_async:
            if client is None:
                client = get_async_httpx_client(
                    llm_provider=provider,
                    params=params,
                    shared_session=kwargs.get("shared_session"),
                )
            if isinstance(client, AsyncHTTPHandler):
                return {
                    **kwargs,
                    "client": _ObservedAsyncHTTPHandler(client, self.observe_http),
                }
        else:
            if client is None:
                client = get_httpx_client(params=params)
            if isinstance(client, HTTPHandler):
                return {
                    **kwargs,
                    "client": _ObservedHTTPHandler(client, self.observe_http),
                }
        return kwargs

    def observe_http(self, response: httpx.Response) -> None:
        self.usage = None
        self.buffered = False
        self.buffered_header = None
        if (
            not response.is_success
            or not response.is_stream_consumed
            or responses_wire_mode(response.headers) != "non_streaming"
            or "json" in vars(response)
        ):
            return
        parse_json = WeakMethod(response.json)
        header = observed_cost_header(response.headers)

        def observe_json(**kwargs: Any) -> Any:
            parse = parse_json()
            assert parse is not None
            body = parse(**kwargs)
            self.usage = responses_buffered_usage(
                body, collect_tokens=self.collect_tokens
            )
            self.buffered = self.usage is not None
            self.buffered_header = header
            return body

        # Observe the adapter's JSON read before it coerces usage fields.
        response.json = observe_json

    def observe_stream(self, stream: object) -> ObservedCostHeader | None:
        if not isinstance(
            stream, (ResponsesAPIStreamingIterator, SyncResponsesAPIStreamingIterator)
        ) or type(stream) not in (
            ResponsesAPIStreamingIterator,
            SyncResponsesAPIStreamingIterator,
        ):
            return None
        if stream.call_type not in _RESPONSES_CALLS or not stream.response.is_success:
            return None
        header = observed_cost_header(stream.response.headers)
        if (
            (self.collect_tokens or header is None or header.cost is None)
            and responses_wire_mode(stream.response.headers) == "streaming"
            and "_process_chunk" not in vars(stream)
        ):
            self._observe_terminal_usage(stream)
        return header

    def _observe_terminal_usage(
        self, stream: ResponsesAPIStreamingIterator | SyncResponsesAPIStreamingIterator
    ) -> None:
        config = stream.responses_api_provider_config
        if config is None or "transform_streaming_response" in vars(config):
            return
        local_config = copy(config)
        if local_config is config:
            return
        transform = WeakMethod(local_config.transform_streaming_response)
        process_chunk = WeakMethod(stream._process_chunk)
        pending: ResponsesUsageObservation | None = None

        def observe_raw(
            model: str, parsed_chunk: dict, logging_obj: Any
        ) -> ResponsesAPIStreamingResponse:
            nonlocal pending
            pending = responses_stream_usage(
                parsed_chunk, collect_tokens=self.collect_tokens
            )
            convert = transform()
            assert convert is not None
            return convert(model, parsed_chunk, logging_obj)

        def observe(chunk: str) -> ResponsesAPIStreamingResponse | None:
            parse = process_chunk()
            assert parse is not None
            event = parse(chunk)
            if isinstance(event, ResponseCompletedEvent) and isinstance(
                event.response, ResponsesAPIResponse
            ):
                response = event.response
                self.usage = None
                if (
                    pending is not None
                    and isinstance(response.id, str)
                    and matches_responses_wire_id(pending.response_id, response.id)
                ):
                    self.usage = replace(
                        pending, response=response, response_id=response.id
                    )
                self.buffered = False
            return event

        # Observe before coercion, then bind to the terminal LiteLLM actually returns.
        local_config.transform_streaming_response = observe_raw
        stream.responses_api_provider_config = local_config
        stream._process_chunk = observe

    def bind(self, response: ResponsesAPIResponse) -> ResponsesUsageObservation | None:
        usage = self.usage
        if usage is None or not isinstance(response.id, str):
            return None
        if self.buffered:
            if not matches_responses_wire_id(usage.response_id, response.id):
                return None
            usage = replace(usage, response=response, response_id=response.id)
        elif not usage.matches(response, response.id):
            return None
        return usage


class _ObservedHTTPHandler(HTTPHandler):
    def __init__(
        self, delegate: HTTPHandler, observe: Callable[[httpx.Response], None]
    ) -> None:
        self.client = delegate.client
        self._delegate = delegate
        self._observe = observe

    def post(self, url: str, *args: Any, **kwargs: Any):
        response = self._delegate.post(url, *args, **kwargs)
        if isinstance(response, httpx.Response):
            self._observe(response)
        return response


class _ObservedAsyncHTTPHandler(AsyncHTTPHandler):
    def __init__(
        self, delegate: AsyncHTTPHandler, observe: Callable[[httpx.Response], None]
    ) -> None:
        self.client = delegate.client
        self._delegate = delegate
        self._observe = observe

    async def post(self, url: str, *args: Any, **kwargs: Any):
        response = await self._delegate.post(url, *args, **kwargs)
        if isinstance(response, httpx.Response):
            self._observe(response)
        return response
