"""Unit tests for model-aware agent harness defaults (`ModelAgentDefaults`)."""

from __future__ import annotations

import pytest

from openhands.sdk import LLM, Agent, Tool
from openhands.sdk.agent.model_defaults import (
    CONCISE_FLAT_FILE_PROMPT,
    get_agent_defaults,
    get_agent_defaults_for_llm,
)
from openhands.sdk.context.prompts.presets import PromptPreset, create_registry
from openhands.sdk.context.prompts.section import PromptContext
from openhands.sdk.launch.finalize import LaunchRuntime, _settings_for_runtime
from openhands.sdk.settings.model import OpenHandsAgentSettings
from openhands.sdk.tool.defaults import launch_tool_specs, resolve_tool_specs


@pytest.mark.parametrize(
    "model",
    [
        "claude-sonnet-4-5",
        "anthropic/claude-opus-4-5",
        "gpt-4o",
        "gpt-4o-mini",
        "custom/my-unknown-model",
        None,
    ],
)
def test_unprofiled_and_standard_models_use_global_defaults(
    model: str | None,
) -> None:
    defaults = get_agent_defaults(model)
    assert defaults.file_tools == ("file_editor",)
    assert defaults.prompt_preset is PromptPreset.DEFAULT
    assert defaults.system_prompt_filename == "system_prompt.j2"
    assert defaults.include_action_summary is True
    assert defaults.include_security_risk_prediction is True
    assert defaults.include_task_tracker is True
    assert all(src == "default" for src in defaults.sources.values())


@pytest.mark.parametrize(
    "model",
    [
        "deepseek/deepseek-v3.2",
        "litellm_proxy/deepseek-v4.1-flash",
        "openhands/qwen3.6-plus",
        "openai/prod/kimi-k2.5",
        "openrouter/minimax-m2",
        "glm-5",
        "inkling-2-mini",
        "ripple-65b-preview",
    ],
)
def test_flat_file_model_families_resolve_lean_defaults(model: str) -> None:
    defaults = get_agent_defaults(model)
    assert defaults.file_tools == ("file_tool_set",)
    assert defaults.prompt_preset is PromptPreset.CONCISE_FLAT_FILE
    assert defaults.system_prompt_filename == CONCISE_FLAT_FILE_PROMPT
    assert defaults.include_action_summary is False
    assert defaults.include_task_tracker is False
    assert defaults.include_security_risk_prediction is True
    assert defaults.sources["file_tools"] == "sdk"
    assert defaults.sources["prompt_preset"] == "sdk"
    assert defaults.sources["include_action_summary"] == "sdk"
    assert defaults.sources["include_task_tracker"] == "sdk"
    assert defaults.sources["include_security_risk_prediction"] == "default"


def test_canonical_model_name_resolves_proxy_alias() -> None:
    defaults = get_agent_defaults(
        "openai/custom-alias",
        canonical_name="deepseek-v4.1-flash",
    )
    assert defaults.file_tools == ("file_tool_set",)
    assert defaults.prompt_preset is PromptPreset.CONCISE_FLAT_FILE
    assert defaults.sources["file_tools"] == "sdk"


def test_four_layer_precedence_caller_over_endpoint_over_sdk_over_default() -> None:
    # Endpoint metadata overrides SDK defaults for a matched family.
    endpoint_info = {
        "_capability_source": "endpoint",
        "agent_defaults": {
            "file_tools": ["file_editor"],
            "prompt_preset": "default",
            "include_action_summary": True,
            "include_security_risk_prediction": False,
        },
    }
    from_endpoint = get_agent_defaults(
        "deepseek/deepseek-v3",
        model_info=endpoint_info,
    )
    assert from_endpoint.file_tools == ("file_editor",)
    assert from_endpoint.prompt_preset is PromptPreset.DEFAULT
    assert from_endpoint.include_action_summary is True
    assert from_endpoint.include_security_risk_prediction is False
    assert from_endpoint.include_task_tracker is False  # inherited from sdk
    assert from_endpoint.sources["file_tools"] == "endpoint"
    assert from_endpoint.sources["include_task_tracker"] == "sdk"

    # Caller overrides beat endpoint metadata.
    from_caller = get_agent_defaults(
        "deepseek/deepseek-v3",
        model_info=endpoint_info,
        overrides={
            "file_tools": ("file_tool_set",),
            "include_task_tracker": True,
        },
    )
    assert from_caller.file_tools == ("file_tool_set",)
    assert from_caller.include_task_tracker is True
    assert from_caller.sources["file_tools"] == "caller"
    assert from_caller.sources["include_task_tracker"] == "caller"
    assert from_caller.sources["prompt_preset"] == "endpoint"


def test_litellm_catalog_metadata_does_not_override_sdk_defaults() -> None:
    litellm_info = {
        "_capability_source": "litellm",
        "agent_defaults": {"file_tools": ["file_editor"]},
    }
    defaults = get_agent_defaults("deepseek-v3", model_info=litellm_info)
    assert defaults.file_tools == ("file_tool_set",)
    assert defaults.sources["file_tools"] == "sdk"


def test_malformed_endpoint_agent_defaults_fall_back_safely() -> None:
    bad_info = {
        "_capability_source": "endpoint",
        "agent_defaults": {
            "file_tools": [],
            "prompt_preset": "nonexistent_preset",
            "include_action_summary": "yes",
        },
    }
    defaults = get_agent_defaults("claude-sonnet-4-5", model_info=bad_info)
    assert defaults.file_tools == ("file_editor",)
    assert defaults.prompt_preset is PromptPreset.DEFAULT
    assert defaults.include_action_summary is True
    assert defaults.sources["file_tools"] == "default"


def test_settings_create_agent_and_launch_parity_for_model_defaults() -> None:
    deepseek_llm = LLM(model="deepseek/deepseek-v3.2", usage_id="test")
    settings = OpenHandsAgentSettings(llm=deepseek_llm)

    # create_agent resolves flat-file toolset + concise prompt + lean action summary.
    # Built-ins like switch_llm are routed into include_default_tools.
    agent = settings.create_agent()
    assert [t.name for t in agent.tools] == ["terminal", "file_tool_set"]
    assert "SwitchLLMTool" in agent.include_default_tools
    assert agent.system_prompt_filename == CONCISE_FLAT_FILE_PROMPT
    assert agent.include_action_summary is False
    assert "Prefer dedicated tools" in agent.static_system_message

    # Launch runtime pinning resolves the exact same tool set (minus browser).
    runtime_settings = _settings_for_runtime(
        settings, LaunchRuntime(browser_available=False)
    )
    assert isinstance(runtime_settings, OpenHandsAgentSettings)
    assert runtime_settings.tools is not None
    assert [t.name for t in runtime_settings.tools] == [
        "terminal",
        "file_tool_set",
        "switch_llm",
    ]


def test_explicit_tools_are_preserved_and_avoid_mismatched_concise_prompt() -> None:
    deepseek_llm = LLM(model="deepseek/deepseek-v3.2", usage_id="test")
    explicit_tools = [Tool(name="terminal"), Tool(name="file_editor")]
    settings = OpenHandsAgentSettings(llm=deepseek_llm, tools=explicit_tools)

    agent = settings.create_agent()
    assert [t.name for t in agent.tools] == ["terminal", "file_editor"]
    # Explicit file_editor must not receive the flat-file-only prompt.
    assert agent.system_prompt_filename == "system_prompt.j2"

    # resolve_tool_specs / launch_tool_specs never overwrite explicit tools.
    defaults = get_agent_defaults_for_llm(deepseek_llm)
    assert [
        t.name for t in resolve_tool_specs(explicit_tools, model_defaults=defaults)
    ] == ["terminal", "file_editor"]
    assert [
        t.name
        for t in launch_tool_specs(
            explicit_tools, browser_available=False, model_defaults=defaults
        )
    ] == ["terminal", "file_editor"]


def test_concise_flat_file_prompt_registry_renders_working_dir() -> None:
    registry = create_registry(PromptPreset.CONCISE_FLAT_FILE)
    blocks = registry.build(PromptContext(working_dir="/workspace/repo"))
    assert "Working directory: /workspace/repo" in blocks.static
    assert "Prefer dedicated tools" in blocks.static

    agent = Agent(
        llm=LLM(model="test-model", usage_id="test"),
        tools=[],
        system_prompt_filename=CONCISE_FLAT_FILE_PROMPT,
        system_prompt_kwargs={"working_dir": "/workspace/custom"},
    )
    assert "Working directory: /workspace/custom" in agent.static_system_message
    assert "Prefer dedicated tools" in agent.static_system_message
