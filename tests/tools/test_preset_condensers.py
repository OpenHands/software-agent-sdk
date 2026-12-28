"""Preset condensers share the summarizing condenser's default window."""

import pytest

from openhands.sdk.llm.llm import LLM
from openhands.tools.preset.default import get_default_condenser
from openhands.tools.preset.gemini import get_gemini_condenser
from openhands.tools.preset.gpt5 import get_gpt5_condenser
from openhands.tools.preset.planning import get_planning_condenser


@pytest.mark.parametrize(
    "build",
    [get_default_condenser, get_gpt5_condenser, get_gemini_condenser],
    ids=["default", "gpt5", "gemini"],
)
def test_presets_use_shared_default_window(build):
    condenser = build(LLM(model="test-model", usage_id="test-llm"))

    assert (condenser.max_size, condenser.keep_first) == (240, 2)


def test_planning_preset_keeps_its_own_window():
    condenser = get_planning_condenser(LLM(model="test-model", usage_id="test-llm"))

    assert (condenser.max_size, condenser.keep_first) == (100, 6)
