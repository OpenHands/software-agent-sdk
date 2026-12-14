"""Tests for RouterLLM serialization round-trip in LLMSummarizingCondenser.

Regression tests for the bug where a RouterLLM instance stored in the
condenser's ``llm`` field was serialized as a base ``LLM`` (because the field
was annotated ``llm: LLM`` with ``extra="ignore"``), dropping all
router-specific fields. After deserialization the field became a plain
``LLM(model="router")`` which litellm rejects with:

    LLM Provider NOT provided. You passed model=router

The fix changes the annotation to ``SerializeAsAny[LLM]`` and adds a
``model_validator(mode="before")`` that reconstructs the correct RouterLLM
subclass via ``RouterLLM.model_validate_router()``.
"""

import json

import pytest

from openhands.sdk.context.condenser.llm_summarizing_condenser import (
    LLMSummarizingCondenser,
)
from openhands.sdk.llm import LLM
from openhands.sdk.llm.router.base import RouterLLM
from openhands.sdk.llm.router.state import ModelRouterSelection


def _make_router(mode: str = "manual", manual_route: str = "orch") -> RouterLLM:
    a = LLM(
        model="qwen3.6:35b-a3b",
        base_url="http://127.0.0.1:11434/v1",
        api_key="sk-a",
    )
    b = LLM(
        model="qwen3.8:27b",
        base_url="http://127.0.0.1:11434/v1",
        api_key="sk-b",
    )
    return RouterLLM(
        llms_for_routing={"orch": a, "math": b},
        selection=ModelRouterSelection(
            mode=mode,
            manual_route_name=manual_route if mode == "manual" else None,
        ),
    )


def _make_plain_llm() -> LLM:
    return LLM(model="gpt-5.6", api_key="sk-x")


class TestRouterLLMRoundTrip:
    """RouterLLM must survive dump → validate without losing fields."""

    def test_router_roundtrip(self):
        router = _make_router()
        cond = LLMSummarizingCondenser(llm=router, max_size=80, keep_first=4)

        assert type(cond.llm).__name__ == "RouterLLM"

        dump = cond.model_dump()
        llm_dump = dump["llm"]
        assert "llms_for_routing" in llm_dump
        assert "router_name" in llm_dump
        assert "selection" in llm_dump
        assert len(llm_dump["llms_for_routing"]) == 2

        cond2 = LLMSummarizingCondenser.model_validate(dump)
        assert type(cond2.llm).__name__ == "RouterLLM"
        assert sorted(cond2.llm.llms_for_routing.keys()) == ["math", "orch"]
        assert cond2.llm.selection.mode == "manual"
        assert cond2.llm.selection.manual_route_name == "orch"

    def test_router_auto_mode(self):
        router = _make_router(mode="auto")
        cond = LLMSummarizingCondenser(llm=router, max_size=80, keep_first=4)

        dump = cond.model_dump()
        cond2 = LLMSummarizingCondenser.model_validate(dump)
        assert type(cond2.llm).__name__ == "RouterLLM"
        assert cond2.llm.selection.mode == "auto"
        assert cond2.llm.selection.manual_route_name is None

    def test_router_nested_llms_preserved(self):
        router = _make_router()
        cond = LLMSummarizingCondenser(llm=router, max_size=80, keep_first=4)

        dump = cond.model_dump()
        for route_name, llm_data in dump["llm"]["llms_for_routing"].items():
            assert "model" in llm_data, f"Nested LLM '{route_name}' missing model"
            assert "api_key" in llm_data, f"Nested LLM '{route_name}' missing api_key"
            assert "base_url" in llm_data, f"Nested LLM '{route_name}' missing base_url"

        cond2 = LLMSummarizingCondenser.model_validate(dump)
        for route_name, llm_obj in cond2.llm.llms_for_routing.items():
            assert isinstance(llm_obj, LLM)
            assert llm_obj.model in ("qwen3.6:35b-a3b", "qwen3.8:27b")
            assert llm_obj.api_key.get_secret_value() in ("sk-a", "sk-b")

    def test_router_last_selected_route(self):
        router = _make_router()
        router = router.model_copy(update={"last_selected_route_name": "math"})
        cond = LLMSummarizingCondenser(llm=router, max_size=80, keep_first=4)

        dump = cond.model_dump()
        assert dump["llm"]["last_selected_route_name"] == "math"

        cond2 = LLMSummarizingCondenser.model_validate(dump)
        assert cond2.llm.last_selected_route_name == "math"

    def test_json_roundtrip(self):
        """Full JSON round-trip (simulating conversation snapshot persistence)."""
        router = _make_router()
        cond = LLMSummarizingCondenser(llm=router, max_size=80, keep_first=4)

        json_str = cond.model_dump_json()
        parsed = json.loads(json_str)
        assert "llms_for_routing" in parsed["llm"]

        cond2 = LLMSummarizingCondenser.model_validate_json(json_str)
        assert type(cond2.llm).__name__ == "RouterLLM"
        assert sorted(cond2.llm.llms_for_routing.keys()) == ["math", "orch"]
        assert cond2.llm.selection.mode == "manual"

    def test_double_roundtrip_stability(self):
        """Two consecutive round-trips must be stable (no data loss)."""
        router = _make_router()
        cond = LLMSummarizingCondenser(llm=router, max_size=80, keep_first=4)

        dump1 = cond.model_dump()
        cond2 = LLMSummarizingCondenser.model_validate(dump1)

        dump2 = cond2.model_dump()
        cond3 = LLMSummarizingCondenser.model_validate(dump2)

        assert type(cond3.llm).__name__ == "RouterLLM"
        assert sorted(cond3.llm.llms_for_routing.keys()) == ["math", "orch"]
        assert cond3.llm.selection.mode == "manual"
        assert cond3.llm.selection.manual_route_name == "orch"
        assert dump1 == dump2, "Dumps differ between round-trips (instability)"


class TestPlainLLMNoRegression:
    """Plain LLM must still round-trip correctly (no regression)."""

    def test_plain_llm_roundtrip(self):
        llm = _make_plain_llm()
        cond = LLMSummarizingCondenser(llm=llm, max_size=80, keep_first=4)

        dump = cond.model_dump()
        assert "llms_for_routing" not in dump["llm"]

        cond2 = LLMSummarizingCondenser.model_validate(dump)
        assert type(cond2.llm).__name__ == "LLM"
        assert cond2.llm.model == "gpt-5.6"


class TestStreamingDisableWithRouter:
    """The _disable_streaming_for_summary validator must work with RouterLLM."""

    def test_streaming_disable_with_router(self):
        router = _make_router()
        router = router.model_copy(update={"stream": True})
        assert router.stream is True

        cond = LLMSummarizingCondenser(llm=router, max_size=80, keep_first=4)
        assert cond.llm.stream is False
        assert type(cond.llm).__name__ == "RouterLLM"
        assert sorted(cond.llm.llms_for_routing.keys()) == ["math", "orch"]
        assert cond.llm.selection.mode == "manual"
