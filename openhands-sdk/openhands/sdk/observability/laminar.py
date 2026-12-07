"""OpenTelemetry tracing integration (optional, OTLP-compatible).

When enabled (via env vars such as ``LMNR_PROJECT_API_KEY``/an OTLP endpoint, or a
user-side ``Laminar.initialize()`` call), each LLM call is wrapped in a span
and annotated with request/response message content on
``gen_ai.input.messages`` and ``gen_ai.output.messages``. Enabling tracing is
a deliberate choice to export conversation content to the configured OTLP
backend, and configuring that backend is a separate step from
``LLM.log_completions_to_file`` / ``Telemetry.completion_logging_enabled``, which
controls completion JSON logging through a folder or callback. Additional tool
instrumentation controls its own recorded inputs and outputs.
"""

from __future__ import annotations

import contextlib
import functools
import inspect
import json
import sys
from collections.abc import Callable, Iterator, Mapping
from typing import TYPE_CHECKING, Any, Final, Literal, cast

from openhands.sdk.logger import get_logger
from openhands.sdk.observability.utils import get_env


if TYPE_CHECKING:
    from openhands.sdk.conversation.types import TraceMetadataValue


logger = get_logger(__name__)


# Cache of positive results for should_enable_observability. Once observability
# is enabled (via env vars or a user-side Laminar.initialize() call), it stays
# enabled for the lifetime of the process.
_observability_enabled: bool = False


_OBSERVABILITY_ENV_KEYS: Final[tuple[str, ...]] = (
    "LMNR_PROJECT_API_KEY",
    "OTEL_ENDPOINT",
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
    "OTEL_EXPORTER_OTLP_ENDPOINT",
)


OPERATION_METADATA_KEY: Final[str] = "openhands.operation"
"""Metadata key naming the side-utility operation a span subtree belongs to."""

_OBSERVABILITY_METADATA_ENV: Final[str] = "OPENHANDS_OBSERVABILITY_METADATA"
_OBSERVABILITY_TAGS_ENV: Final[str] = "OPENHANDS_OBSERVABILITY_TAGS"
_OBSERVABILITY_SPAN_NAME_ENV: Final[str] = "OPENHANDS_OBSERVABILITY_SPAN_NAME"
_OBSERVABILITY_PARENT_CONTEXT_ENV: Final[str] = (
    "OPENHANDS_OBSERVABILITY_PARENT_SPAN_CONTEXT"
)
_LAMINAR_PARENT_CONTEXT_ENV: Final[str] = "LMNR_SPAN_CONTEXT"


def _is_trace_metadata_value(value: Any) -> bool:
    if isinstance(value, str | bool | int | float):
        return True
    if isinstance(value, list):
        return (
            all(isinstance(item, str) for item in value)
            or all(isinstance(item, bool) for item in value)
            or all(
                isinstance(item, int) and not isinstance(item, bool) for item in value
            )
            or all(isinstance(item, float) for item in value)
        )
    return False


def _clean_trace_metadata(value: Any) -> dict[str, TraceMetadataValue]:
    if not isinstance(value, dict):
        return {}
    cleaned: dict[str, TraceMetadataValue] = {}
    for key, item in value.items():
        if isinstance(key, str) and key and _is_trace_metadata_value(item):
            cleaned[key] = item
    return cleaned


def observability_metadata_from_env() -> dict[str, TraceMetadataValue]:
    """Return generic observability metadata supplied by the process env."""
    raw_metadata = get_env(_OBSERVABILITY_METADATA_ENV)
    if not raw_metadata:
        return {}
    try:
        return _clean_trace_metadata(json.loads(raw_metadata))
    except json.JSONDecodeError:
        logger.debug("Ignoring invalid %s", _OBSERVABILITY_METADATA_ENV)
        return {}


def merge_observability_metadata(
    metadata: Mapping[str, TraceMetadataValue] | None,
) -> dict[str, TraceMetadataValue]:
    """Merge generic env defaults with caller-supplied metadata."""
    merged = observability_metadata_from_env()
    if metadata:
        merged.update(metadata)
    return merged


def observability_parent_span_context_from_env() -> str | None:
    """Return serialized parent span context propagated by the host process."""
    return get_env(_OBSERVABILITY_PARENT_CONTEXT_ENV) or get_env(
        _LAMINAR_PARENT_CONTEXT_ENV
    )


def default_observability_span_name_from_env() -> str | None:
    """Return the default conversation child span name from generic env."""
    return get_env(_OBSERVABILITY_SPAN_NAME_ENV)


def observability_tags_from_env() -> list[str]:
    """Return comma-separated observability tags supplied by generic env."""
    raw_tags = get_env(_OBSERVABILITY_TAGS_ENV)
    if not raw_tags:
        return []
    return [tag.strip() for tag in raw_tags.split(",") if tag.strip()]


def observability_headers_from_env() -> dict[str, str]:
    """Build generic observability headers for agent-server API calls."""
    headers: dict[str, str] = {}
    metadata = observability_metadata_from_env()
    if metadata:
        headers["X-OpenHands-Observability-Metadata"] = json.dumps(
            metadata, separators=(",", ":")
        )
    tags = observability_tags_from_env()
    if tags:
        headers["X-OpenHands-Observability-Tags"] = ",".join(tags)
    span_name = default_observability_span_name_from_env()
    if span_name:
        headers["X-OpenHands-Observability-Span-Name"] = span_name
    parent_context = observability_parent_span_context_from_env()
    if parent_context:
        headers["X-OpenHands-Observability-Parent-Span-Context"] = parent_context
    try:
        from opentelemetry.propagate import inject

        inject(headers)
    except Exception:
        logger.debug(
            "Failed to inject OpenTelemetry propagation headers", exc_info=True
        )
    return headers


def _get_int_env(key: str) -> int | None:
    """Read an environment variable as an optional int."""
    val = get_env(key)
    if val is not None and val != "":
        try:
            return int(val)
        except ValueError:
            logger.warning("%s must be an integer, got %r", key, val)
            return None
    return None


def maybe_init_laminar():
    """Initialize Laminar if the environment variables are set.

    Example configuration:

    ```bash
    OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://otel-collector:4317/v1/traces

    # comma separated, key=value url-encoded pairs
    OTEL_EXPORTER_OTLP_TRACES_HEADERS="Authorization=Bearer%20<KEY>,X-Key=<CUSTOM_VALUE>"

    # grpc is assumed if not specified
    OTEL_EXPORTER_OTLP_TRACES_PROTOCOL=http/protobuf # or grpc/protobuf
    # or
    OTEL_EXPORTER=otlp_http # or otlp_grpc
    ```

    For self-hosted Laminar, set the base URL and ports via environment variables:
    LMNR_BASE_URL=https://api.lmnr.ai  # optional, defaults to https://api.lmnr.ai
    LMNR_HTTP_PORT=8000
    LMNR_GRPC_PORT=8001

    To force HTTP instead of gRPC for Laminar communication:
    LMNR_FORCE_HTTP=true  # or 1, yes, on

    To initialize only selected Laminar integrations:
    LMNR_INSTRUMENTS=litellm,mcp
    """
    if not should_enable_observability():
        logger.debug(
            "Observability/OTEL environment variables are not set. "
            "Skipping Laminar initialization."
        )
        return

    from lmnr import Instruments, Laminar

    if Laminar.is_initialized():
        return

    base_url = get_env("LMNR_BASE_URL") or None
    force_http = (get_env("LMNR_FORCE_HTTP") or "").lower() in (
        "true",
        "1",
        "yes",
        "on",
    )
    instruments_env = get_env("LMNR_INSTRUMENTS")
    instruments = None
    if instruments_env is not None:
        instruments = set()
        for value in map(str.strip, instruments_env.split(",")):
            if not value:
                continue
            try:
                instruments.add(Instruments(value))
            except ValueError:
                logger.warning("Ignoring invalid LMNR_INSTRUMENTS value %r", value)

    if _is_otel_backend_laminar():
        Laminar.initialize(
            base_url=base_url,
            http_port=_get_int_env("LMNR_HTTP_PORT"),
            grpc_port=_get_int_env("LMNR_GRPC_PORT"),
            instruments=instruments,
            force_http=force_http,
        )
    else:
        # Do not enable browser session replays for non-laminar backends
        Laminar.initialize(
            instruments=instruments,
            disabled_instruments=[
                Instruments.BROWSER_USE_SESSION,
                Instruments.PATCHRIGHT,
                Instruments.PLAYWRIGHT,
            ],
            force_http=force_http,
        )


def observe[**P, R](
    *,
    name: str | None = None,
    session_id: str | None = None,
    user_id: str | None = None,
    ignore_input: bool = False,
    ignore_output: bool = False,
    span_type: Literal["DEFAULT", "LLM", "TOOL"] = "DEFAULT",
    ignore_inputs: list[str] | None = None,
    input_formatter: Callable[P, str] | None = None,
    output_formatter: Callable[[R], str] | None = None,
    metadata: dict[str, Any] | None = None,
    tags: list[str] | None = None,
    preserve_global_context: bool = False,
    **kwargs: dict[str, Any],
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Lazy-resolving observe decorator.

    When observability is not enabled, decorated functions run as pass-throughs
    with no `lmnr` import. The first call after observability becomes enabled
    imports `lmnr` and caches the wrapped function.
    """

    def _build_wrapped(func: Any) -> Any:
        from lmnr import observe as laminar_observe

        return laminar_observe(
            name=name,
            session_id=session_id,
            user_id=user_id,
            ignore_input=ignore_input,
            ignore_output=ignore_output,
            span_type=span_type,
            ignore_inputs=ignore_inputs,
            input_formatter=input_formatter,
            output_formatter=output_formatter,
            metadata=metadata,
            tags=tags,
            preserve_global_context=preserve_global_context,
            **kwargs,
        )(func)

    def decorator(func: Callable[P, R]) -> Callable[P, R]:
        wrapped: Any = None

        # Branch on async-ness at decoration time so that
        # inspect.iscoroutinefunction(decorated) matches the original. A sync
        # wrapper around an async function would hide its asyncness from
        # callers like run_async that introspect the function.
        if inspect.iscoroutinefunction(func):

            @functools.wraps(func)
            async def async_wrapper(*args: P.args, **fkwargs: P.kwargs) -> Any:
                nonlocal wrapped
                if wrapped is not None:
                    with _maybe_use_root_span(args):
                        return await wrapped(*args, **fkwargs)
                if not should_enable_observability():
                    return await func(*args, **fkwargs)
                wrapped = _build_wrapped(func)
                with _maybe_use_root_span(args):
                    return await wrapped(*args, **fkwargs)

            return async_wrapper  # type: ignore[return-value]

        @functools.wraps(func)
        def sync_wrapper(*args: P.args, **fkwargs: P.kwargs) -> R:
            nonlocal wrapped
            if wrapped is not None:
                with _maybe_use_root_span(args):
                    return wrapped(*args, **fkwargs)
            if not should_enable_observability():
                return func(*args, **fkwargs)
            wrapped = _build_wrapped(func)
            with _maybe_use_root_span(args):
                return wrapped(*args, **fkwargs)

        return sync_wrapper

    return decorator


# Keep owner first so observe can restore its conversation root span.
def _return_tool_result(owner: object, tool_input: Any, tool_output: Any) -> Any:
    _ = owner, tool_input
    return tool_output


def record_tool_result(
    owner: object,
    *,
    name: str,
    tool_call_id: str,
    tool_input: Any,
    tool_output: Any,
) -> None:
    if not should_enable_observability():
        return
    observe(
        name=name,
        span_type="TOOL",
        ignore_inputs=["owner", "tool_output"],
        metadata={"tool_call_id": tool_call_id},
    )(_return_tool_result)(owner, tool_input, tool_output)


def should_enable_observability() -> bool:
    global _observability_enabled
    if _observability_enabled:
        return True
    if any(get_env(key) for key in _OBSERVABILITY_ENV_KEYS):
        _observability_enabled = True
        return True
    # Only probe Laminar.is_initialized() if the user has already imported
    # lmnr themselves — otherwise importing it here defeats the purpose of
    # lazy loading.
    if "lmnr" in sys.modules:
        from lmnr import Laminar

        if Laminar.is_initialized():
            _observability_enabled = True
            return True
    return False


def _is_otel_backend_laminar():
    """Simple heuristic to check if the OTEL backend is Laminar.
    Caveat: This will still be True if another backend uses the same
    authentication scheme, and the user uses LMNR_PROJECT_API_KEY
    instead of OTEL_HEADERS to authenticate.
    """
    key = get_env("LMNR_PROJECT_API_KEY")
    return key is not None and key != ""


_ROOT_SPAN_ATTR: Final[str] = "_observability_root_span"


class RootSpan:
    """A long-lived Laminar span owned by a single object (e.g. a Conversation).

    The span is created via ``Laminar.start_span`` (which does NOT attach the
    span to the current OpenTelemetry context). To make the span the parent of
    nested ``@observe``-decorated calls, the ``observe`` wrapper in this module
    re-attaches the span via ``Laminar.use_span`` at every entry point. This
    allows the root span to span across asyncio tasks, threads, and processes
    where naive ``contextvars`` propagation breaks down.

    The ``Laminar.start_active_span`` API was previously used for this purpose
    but its docstring explicitly warns:

        "ending the started span in a different async context yields
         unexpected results. … Use Laminar.start_span + Laminar.use_span
         where possible."

    Empirically, ``start_active_span`` produced trace-context loss for ~60% of
    conversations (orphan ``conversation.send_message`` / ``conversation.run``
    traces with no ``session_id``), so we switched to the recommended pattern.
    """

    def __init__(
        self,
        name: str,
        session_id: str | None = None,
        user_id: str | None = None,
        attributes: Mapping[str, TraceMetadataValue] | None = None,
        metadata: dict[str, TraceMetadataValue] | None = None,
        tags: list[str] | None = None,
        parent_span_context: str | None = None,
    ) -> None:
        from lmnr import Laminar

        parent = None
        if parent_span_context:
            with contextlib.suppress(Exception):
                parent = Laminar.deserialize_span_context(parent_span_context)

        # ``start_span`` returns a span without attaching it as the current
        # OTel context; we'll restore it on every entry point via ``use_span``.
        if parent is not None:
            self.span = Laminar.start_span(name, parent_span_context=parent)
        else:
            self.span = Laminar.start_span(name)
        if attributes:
            with contextlib.suppress(Exception):
                for key, value in attributes.items():
                    self.span.set_attribute(key, value)
        if session_id or user_id or metadata or tags:
            # These trace/span helpers require an active span; briefly enter
            # the span context to apply conversation-level observability data.
            with contextlib.suppress(Exception):
                with Laminar.use_span(
                    self.span,
                    # Don't mark the span ERROR if a helper raises.
                    record_exception=False,
                    set_status_on_exception=False,
                ):
                    if session_id:
                        Laminar.set_trace_session_id(session_id)
                    if user_id:
                        Laminar.set_trace_user_id(user_id)
                    if metadata:
                        # dict is invariant: dict[str, TraceMetadataValue] is
                        # not assignable to dict[str, Any] without a cast.
                        Laminar.set_trace_metadata(cast(dict[str, Any], metadata))
                    if tags:
                        Laminar.set_span_tags(tags)
        self._ended = False

    def end(self) -> None:
        if self._ended:
            return
        self._ended = True
        try:
            if self.span and self.span.is_recording():
                self.span.end()
        except Exception:
            logger.debug("Error ending observability root span", exc_info=True)


def start_root_span(
    name: str,
    session_id: str | None = None,
    user_id: str | None = None,
    attributes: Mapping[str, TraceMetadataValue] | None = None,
    metadata: dict[str, TraceMetadataValue] | None = None,
    tags: list[str] | None = None,
    parent_span_context: str | None = None,
) -> RootSpan | None:
    """Create a long-lived root span for an owning object.

    Returns ``None`` if observability is not enabled.
    """
    if not should_enable_observability():
        return None
    try:
        return RootSpan(
            name,
            session_id=session_id,
            user_id=user_id,
            attributes=attributes,
            metadata=metadata,
            tags=tags,
            parent_span_context=parent_span_context,
        )
    except Exception:
        logger.debug("Failed to create observability root span", exc_info=True)
        return None


def end_root_span(root: RootSpan | None) -> None:
    """End a previously-started root span. Safe to call with ``None``."""
    if root is None:
        return
    root.end()


def start_child_span(
    root: RootSpan | None,
    name: str,
    tags: list[str] | None = None,
) -> None:
    """Create and immediately end a child span under a conversation root span."""
    if root is None or root.span is None:
        return
    try:
        from lmnr import Laminar

        with Laminar.use_span(
            root.span,
            record_exception=False,
            set_status_on_exception=False,
        ):
            with Laminar.start_as_current_span(name=name):
                if tags:
                    Laminar.set_span_tags(tags)
    except Exception:
        logger.debug("Failed to create observability child span", exc_info=True)


@contextlib.contextmanager
def llm_call_span(name: str) -> Iterator[Any]:
    """Open a span that stays current for the duration of one LLM call.

    lmnr's LiteLLM instrumentation builds its span with ``Laminar.start_span``
    (detached from the OTel context) and ends it in a ``finally`` before
    ``litellm.completion`` returns, so attributes cannot be attached to it
    afterwards -- OTel silently drops writes to an ended span. This span is
    *current* while the call runs, so lmnr's span nests underneath it, and it
    stays open long enough for Telemetry to attach the authoritative cost.

    Yields ``None`` when observability is disabled, so callers stay branch-free.
    """
    if not should_enable_observability():
        yield None
        return
    try:
        from lmnr import Laminar

        cm = Laminar.start_as_current_span(name=name, span_type="LLM")
    except Exception:
        logger.debug("Failed to open LLM observability span", exc_info=True)
        yield None
        return
    with cm as span:
        yield span


# Trace-metadata key set by software-agent-sdk#4010 on the parent's `task`
# TOOL span; copied onto a detached delegate trace when present so the
# originating tool call is visible from the delegate's trace alone.
_TOOL_CALL_ID_META_KEY: Final[str] = "tool_call_id"


@contextlib.contextmanager
def detached_delegate_context() -> Iterator[dict[str, TraceMetadataValue]]:
    """Clear the ambient span so a conversation constructed inside this block
    starts a genuinely new Laminar trace, instead of ``RootSpan`` silently
    joining whatever span is currently active.

    ``Laminar.start_span`` without an explicit ``context=`` parents onto the
    ambient span — its "isolated context" helper just returns whatever is
    current. Laminar tracks that "current" span via its OWN isolated
    ``ContextVar`` (``lmnr...tracing.context._ISOLATED_RUNTIME_CONTEXT``),
    separate from the standard ``opentelemetry.context`` one, so attaching an
    empty/no-parent context through the standard API (as ``RootSpan`` does
    for cross-thread re-attachment) has no effect here — ``Laminar.use_span``
    is the one call that updates both. Pushing ``INVALID_SPAN`` through it is
    what actually severs the link, so a sub-agent conversation constructed
    synchronously inside its parent's ``task`` TOOL span (see TaskManager)
    starts its own trace instead of inheriting the parent's
    (software-agent-sdk#4365).

    Yields trace-metadata linking the delegate back to the severed parent
    span (``delegate.parent_trace_id``/``delegate.parent_span_id``, plus a
    best-effort ``tool_call_id`` copied from the parent's TOOL span) for the
    caller to merge into the delegate's ``observability_metadata``. Yields an
    empty dict if there is no active span, or if observability is disabled.
    """
    if not should_enable_observability():
        yield {}
        return
    try:
        from lmnr import Laminar
        from opentelemetry import trace as otel_trace

        parent = Laminar.get_laminar_span_context()
    except Exception:
        logger.debug("Failed to capture parent span for delegate", exc_info=True)
        yield {}
        return

    link: dict[str, TraceMetadataValue] = {}
    if parent is not None:
        link["delegate.parent_trace_id"] = str(parent.trace_id)
        link["delegate.parent_span_id"] = str(parent.span_id)
        tool_call_id = (parent.metadata or {}).get(_TOOL_CALL_ID_META_KEY)
        if tool_call_id:
            link[_TOOL_CALL_ID_META_KEY] = tool_call_id

    # Only guard *entering* Laminar.use_span (a caller exception raised
    # inside the ``with`` block below must propagate normally, not be
    # swallowed here).
    with contextlib.ExitStack() as stack:
        try:
            stack.enter_context(
                Laminar.use_span(
                    otel_trace.INVALID_SPAN,
                    record_exception=False,
                    set_status_on_exception=False,
                )
            )
        except Exception:
            logger.debug("Failed to detach ambient span for delegate", exc_info=True)
        yield link


@contextlib.contextmanager
def _maybe_use_root_span(args: tuple[Any, ...]) -> Iterator[None]:
    """Re-attach an argument-owned ``RootSpan`` when the ambient context is lost.

    This is what ties ``@observe``-decorated methods (called from arbitrary
    asyncio tasks or threads) back to the conversation's long-lived root span.
    If a live span is already active in the current context (e.g. ``agent.astep``
    running inside ``conversation.arun``), it is kept as the parent so the trace
    tree keeps its natural nesting; the root is only re-attached as a fallback
    when no live parent survived the async/thread boundary.
    """
    root = _root_span_from_args(args)
    if root is None or root.span is None:
        yield
        return
    try:
        from lmnr import Laminar
    except Exception:
        yield
        return
    # When the caller itself owns the root (a conversation entry point such as
    # ``run``/``arun``/``send_message``), re-attach it unconditionally — that is
    # the deliberate guarantee that the conversation trace survives any ambient
    # context. When the root is owned by a *later* argument (e.g.
    # ``Agent.astep(self, conversation, ...)``), only re-attach it as a fallback
    # for a lost ambient context, so a live parent (``conversation.arun``) keeps
    # its natural nesting instead of being flattened onto the root.
    owner_is_self = bool(args) and getattr(args[0], _ROOT_SPAN_ATTR, None) is root
    if not owner_is_self:
        try:
            current = Laminar.get_current_span()
            if current is not None and current.is_recording():
                yield
                return
        except Exception:
            logger.debug("get_current_span failed; re-attaching root", exc_info=True)
    try:
        span_context = Laminar.use_span(root.span)
        span_context.__enter__()
    except Exception:
        # Never let an observability error break the wrapped function.
        logger.debug("use_span failed; calling without parent", exc_info=True)
        yield
        return

    exc_info = (None, None, None)
    try:
        yield
    except BaseException:
        exc_info = sys.exc_info()
        raise
    finally:
        with contextlib.suppress(Exception):
            span_context.__exit__(*exc_info)


def _root_span_from_args(args: tuple[Any, ...]) -> RootSpan | None:
    # Scan every positional argument, not just ``self``: entry points such as
    # ``Agent.astep(self, conversation, ...)`` receive the root-span owner
    # (the conversation) as a later argument. Re-attaching it keeps the span
    # on the conversation trace even when the ambient context was lost across
    # an async/thread boundary. First match (argument order) wins.
    for arg in args:
        candidate = getattr(arg, _ROOT_SPAN_ATTR, None)
        if isinstance(candidate, RootSpan):
            return candidate
    return None


def init_laminar_for_external():
    """Initialize Laminar for external callers and return parent span context.

    This is a convenience function for integrations (e.g., GitHub, Slack webhooks)
    that need to:
    1. Initialize Laminar if env vars are set (via maybe_init_laminar)
    2. Capture the parent span context from the external trigger

    Returns:
        The parent span context if observability is enabled, None otherwise.

    Example:
        ```python
        from openhands.sdk.observability import init_laminar_for_external
        from lmnr import Laminar

        # At the start of handling an external event (webhook, etc.)
        laminar_span_context = init_laminar_for_external()

        if laminar_span_context:
            with Laminar.start_as_current_span(
                name='my-integration',
                parent_span_context=laminar_span_context,
            ):
                # Do work - traces will be children of the external trigger
                await do_something()
        else:
            await do_something()
        ```
    """
    maybe_init_laminar()
    if should_enable_observability():
        from lmnr import Laminar

        return Laminar.get_laminar_span_context()
    return None
