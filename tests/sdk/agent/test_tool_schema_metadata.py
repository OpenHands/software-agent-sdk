"""Unit tests for opt-out tool schema metadata (`security_risk` and `summary`)."""

from collections.abc import Sequence
from typing import Any

from pydantic import Field

from openhands.sdk.agent import Agent
from openhands.sdk.llm import LLM
from openhands.sdk.tool import (
    Action,
    Observation,
    ToolAnnotations,
    ToolDefinition,
    ToolExecutor,
)
from openhands.sdk.tool.client_tool import ClientTool, ClientToolSpec


class _SampleAction(Action):
    target: str = Field(description="Target value")


class _SampleObservation(Observation):
    pass


class _SampleExecutor(ToolExecutor[_SampleAction, _SampleObservation]):
    def __call__(self, action: _SampleAction, conversation=None) -> _SampleObservation:
        return _SampleObservation.from_text(action.target)


class _SampleTool(ToolDefinition[_SampleAction, _SampleObservation]):
    @classmethod
    def create(cls, conv_state=None, **params) -> Sequence["_SampleTool"]:
        return [
            cls(
                description="Sample mutating tool",
                action_type=_SampleAction,
                observation_type=_SampleObservation,
                annotations=ToolAnnotations(readOnlyHint=False),
                executor=_SampleExecutor(),
            )
        ]


def _openai_props(tool_param: Any) -> dict[str, Any]:
    params = tool_param["function"].get("parameters")
    assert isinstance(params, dict)
    props = params.get("properties")
    assert isinstance(props, dict)
    return props


def _responses_props(tool_param: Any) -> dict[str, Any]:
    params = tool_param.get("parameters")
    assert isinstance(params, dict)
    props = params.get("properties")
    assert isinstance(props, dict)
    return props


def test_tool_definition_can_omit_summary_and_security_risk() -> None:
    tool = _SampleTool.create()[0]

    default_props = _openai_props(
        tool.to_openai_tool(add_security_risk_prediction=True)
    )
    assert "summary" in default_props
    assert "security_risk" in default_props

    lean_openai_props = _openai_props(
        tool.to_openai_tool(add_security_risk_prediction=False, add_summary=False)
    )
    assert list(lean_openai_props.keys()) == ["target"]
    assert "summary" not in lean_openai_props
    assert "security_risk" not in lean_openai_props

    lean_responses_props = _responses_props(
        tool.to_responses_tool(add_security_risk_prediction=False, add_summary=False)
    )
    assert list(lean_responses_props.keys()) == ["target"]
    assert "summary" not in lean_responses_props
    assert "security_risk" not in lean_responses_props


def test_client_tool_respects_add_summary_flag() -> None:
    ct = ClientTool.from_spec(
        ClientToolSpec(
            name="custom_lookup_meta_test",
            description="Look up a key",
            parameters={
                "type": "object",
                "properties": {"key": {"type": "string"}},
                "required": ["key"],
            },
        )
    )
    with_summary = _openai_props(ct.to_openai_tool(add_summary=True))
    assert "summary" in with_summary

    without_summary = _openai_props(ct.to_openai_tool(add_summary=False))
    assert "summary" not in without_summary
    assert list(without_summary.keys()) == ["key"]


def test_agent_schema_flags_and_llm_security_analyzer_default() -> None:
    llm = LLM(model="test-model", usage_id="test")

    default_agent = Agent(llm=llm, tools=[])
    assert default_agent.include_security_risk_prediction is True
    assert default_agent.include_action_summary is True
    assert default_agent.system_prompt_kwargs.get("llm_security_analyzer") is True

    lean_agent = Agent(
        llm=llm,
        tools=[],
        include_security_risk_prediction=False,
        include_action_summary=False,
    )
    assert lean_agent.include_security_risk_prediction is False
    assert lean_agent.include_action_summary is False
    assert lean_agent.system_prompt_kwargs.get("llm_security_analyzer") is False


def test_llm_finalize_params_respects_add_summary_false() -> None:
    llm = LLM(model="gpt-4o", api_key="test-key", usage_id="test")
    tool = _SampleTool.create()[0]

    _, cc_tools, _, _, _ = llm._finalize_completion_params(
        formatted_messages=[{"role": "user", "content": "hi"}],
        tools=[tool],
        add_security_risk_prediction=False,
        kwargs={},
        add_summary=False,
    )
    assert cc_tools is not None
    assert list(_openai_props(cc_tools[0]).keys()) == ["target"]

    _, _, resp_tools, _, _ = llm._finalize_responses_params(
        instructions=None,
        input_items=[{"role": "user", "content": "hi"}],
        tools=[tool],
        include=None,
        store=None,
        add_security_risk_prediction=False,
        kwargs={},
        add_summary=False,
    )
    assert resp_tools is not None
    assert list(_responses_props(resp_tools[0]).keys()) == ["target"]


def test_non_native_fc_omits_summary_example_when_add_summary_false() -> None:
    llm = LLM(
        model="gpt-4o",
        api_key="test-key",
        usage_id="test-non-native",
        native_tool_calling=False,
    )
    tool = _SampleTool.create()[0]

    msgs_without_summary, _, use_mock, _, _ = llm._finalize_completion_params(
        formatted_messages=[
            {"role": "system", "content": "You are helpful."},
            {"role": "user", "content": "hi"},
        ],
        tools=[tool],
        add_security_risk_prediction=True,
        kwargs={},
        add_summary=False,
    )
    assert use_mock is True
    sys_content = str(msgs_without_summary[0]["content"])
    assert "<parameter=security_risk>" in sys_content
    assert "<parameter=summary>" not in sys_content

    msgs_with_summary, _, _, _, _ = llm._finalize_completion_params(
        formatted_messages=[
            {"role": "system", "content": "You are helpful."},
            {"role": "user", "content": "hi"},
        ],
        tools=[tool],
        add_security_risk_prediction=True,
        kwargs={},
        add_summary=True,
    )
    sys_with_summary = str(msgs_with_summary[0]["content"])
    assert "<parameter=security_risk>" in sys_with_summary
    assert "<parameter=summary>" in sys_with_summary
