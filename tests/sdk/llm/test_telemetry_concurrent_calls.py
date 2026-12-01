"""Concurrent LLM calls sharing one Telemetry must keep their own spans.

A single ``Telemetry`` (one LLM/session) is used concurrently by the agent loop,
auto-title generation and the condenser. Before the fix, the request span lived
in instance attributes (``_span`` / ``_span_cm``), so a second call's
``on_request`` closed the first call's span and exited its context manager in the
wrong thread/task. The result was empty or mis-attributed LLM spans and a
corrupted Laminar context (orphan roots, lost ``session_id``).

The span state is now per-call (a ``ContextVar``), so each asyncio task / thread
owns its span. This test forces the race deterministically with a barrier: both
``on_request`` calls run before either ``on_response``. On the old code one span
ends empty and the other carries the wrong usage; with the fix each span carries
its own output and token counts.

Runs in a subprocess because ``Laminar.initialize()`` flips process-global
tracing on for good (same pattern as test_auto_title_span_metadata.py).
"""

import json
import os
import subprocess
import sys
from typing import Any


def _probe_concurrent_telemetry() -> dict[str, Any]:
    os.environ["LMNR_PROJECT_API_KEY"] = "test-key"

    import threading
    from concurrent.futures import ThreadPoolExecutor

    from litellm.types.utils import (
        Choices,
        Message as LiteLLMMessage,
        ModelResponse,
        Usage,
    )
    from lmnr import Laminar
    from lmnr.opentelemetry_lib.tracing import TracerWrapper
    from lmnr.opentelemetry_lib.tracing.processor import LaminarSpanProcessor
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )

    from openhands.sdk.llm.utils.metrics import Metrics
    from openhands.sdk.llm.utils.telemetry import Telemetry

    Laminar.initialize(
        project_api_key="test-key",
        base_url="http://localhost",
        http_port=1,
        grpc_port=1,
        disable_batch=True,
        instruments=set(),
    )
    exporter = InMemorySpanExporter()
    span_processor = TracerWrapper.instance._span_processor
    assert isinstance(span_processor, LaminarSpanProcessor)
    span_processor.instance = SimpleSpanProcessor(exporter)

    # One shared Telemetry, as the agent loop and auto-title share one LLM.
    telemetry = Telemetry(model_name="gpt-4o", metrics=Metrics())

    def make_response(content: str, prompt: int, completion: int) -> ModelResponse:
        return ModelResponse(
            id=f"resp-{content}",
            choices=[
                Choices(
                    index=0,
                    message=LiteLLMMessage(role="assistant", content=content),
                    finish_reason="stop",
                )
            ],
            created=1234567890,
            model="gpt-4o",
            object="chat.completion",
            usage=Usage(
                prompt_tokens=prompt,
                completion_tokens=completion,
                total_tokens=prompt + completion,
            ),
        )

    resp_agent = make_response("AGENT", 100, 10)
    resp_title = make_response("TITLE", 200, 20)

    # Both on_request calls must complete before either on_response runs.
    barrier = threading.Barrier(2, timeout=30)

    def call(resp: ModelResponse) -> None:
        telemetry.on_request({"messages": [{"role": "user", "content": "hi"}]})
        barrier.wait()
        telemetry.on_response(resp)

    with Laminar.start_as_current_span("conversation") as root:
        root_trace_id = root.get_span_context().trace_id
        root_span_id = root.get_span_context().span_id
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(call, resp_title)
            call(resp_agent)  # main thread
            future.result()
        # After the concurrent calls a new span must still nest under the root.
        with Laminar.start_as_current_span("after-probe"):
            pass

    Laminar.flush()

    spans = exporter.get_finished_spans()
    llm_spans = [s for s in spans if s.name == "llm.gpt-4o"]
    # Read parent/trace from the exported ReadableSpan (the live LaminarSpan
    # wrapper does not expose ``.parent``).
    after = next((s for s in spans if s.name == "after-probe"), None)
    after_parent_id = after.parent.span_id if after and after.parent else None
    after_trace_id = after.context.trace_id if after and after.context else None
    return {
        "llm_span_count": len(llm_spans),
        "token_pairs": [
            [
                s.attributes.get("gen_ai.usage.input_tokens"),
                s.attributes.get("gen_ai.usage.output_tokens"),
            ]
            for s in llm_spans
        ],
        "outputs_nonempty": [
            bool(s.attributes.get("gen_ai.output.messages")) for s in llm_spans
        ],
        "on_root_trace": [s.context.trace_id == root_trace_id for s in llm_spans],
        "after_probe_parent_is_root": after_parent_id == root_span_id,
        "after_probe_on_root_trace": after_trace_id == root_trace_id,
    }


def test_concurrent_calls_keep_their_own_spans() -> None:
    result = subprocess.run(
        [sys.executable, __file__],
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert result.returncode == 0, result.stderr[-4000:]
    probe = json.loads(result.stdout.splitlines()[-1])

    # Exactly one span per call, each carrying its OWN usage and output.
    assert probe["llm_span_count"] == 2
    assert {tuple(p) for p in probe["token_pairs"]} == {(100, 10), (200, 20)}
    assert all(probe["outputs_nonempty"])
    # Both spans stay on the conversation trace (no orphan root).
    assert all(probe["on_root_trace"])
    # Context survives the concurrent calls: a later span still nests under root.
    assert probe["after_probe_parent_is_root"]
    assert probe["after_probe_on_root_trace"]


if __name__ == "__main__":
    print(json.dumps(_probe_concurrent_telemetry()))
