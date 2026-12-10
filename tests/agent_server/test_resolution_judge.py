"""Tests for how the server runs the resolution judge on its profile."""

from types import SimpleNamespace

import pytest
from pydantic import SecretStr

from openhands.agent_server import resolution_judge
from openhands.agent_server.persistence import (
    FileSettingsStore,
    ModelRoles,
    PersistedSettings,
)
from openhands.sdk.conversation.resolution import (
    RESOLUTION_JUDGE_PROFILE_NAME,
    LLMDecisionModel,
    ResolutionState,
    ResolutionVerdict,
)
from openhands.sdk.llm import LLM
from openhands.sdk.llm.decision import DecisionModel
from openhands.sdk.llm.llm_profile_store import LLMProfileStore


def _stores(tmp_path, roles: ModelRoles | None = None):
    settings = FileSettingsStore(tmp_path / "settings")
    if roles is not None:
        settings.save(
            PersistedSettings(
                experimental_features={"intelligent_ui": True}, model_roles=roles
            )
        )
    return SimpleNamespace(
        llm_profiles=LLMProfileStore(tmp_path / "profiles"),
        settings=settings,
        cipher=None,
    )


@pytest.mark.asyncio
async def test_the_judge_runs_on_a_limited_copy_of_its_saved_profile(
    monkeypatch, tmp_path
):
    seen: list[DecisionModel] = []

    async def fake_judge(model, state):
        seen.append(model)
        return ResolutionVerdict(probability=1.0, owed="nothing")

    monkeypatch.setattr(resolution_judge, "judge_resolution", fake_judge)
    stores = _stores(tmp_path)
    llm = LLM(
        model="openai/gpt-4o",
        api_key=SecretStr("k"),
        usage_id="agent",
        timeout=600,
        num_retries=8,
    )

    judge = resolution_judge.make_resolution_judge(lambda: llm, lambda: stores)  # type: ignore[arg-type]
    await judge(ResolutionState(reply="Done."))

    model = seen[0]
    assert isinstance(model, LLMDecisionModel)
    assert model.llm.timeout == 60
    assert model.llm.num_retries == 0
    assert model.llm.model == "openai/gpt-4o"
    assert (llm.timeout, llm.num_retries) == (600, 8)
    # The profile was created from the conversation's LLM, for the user to
    # find with their other profiles.
    assert stores.llm_profiles.load(RESOLUTION_JUDGE_PROFILE_NAME).model == (
        "openai/gpt-4o"
    )


@pytest.mark.asyncio
async def test_the_judge_does_nothing_without_a_conversation_llm(tmp_path):
    stores = _stores(tmp_path)
    judge = resolution_judge.make_resolution_judge(lambda: None, lambda: stores)  # type: ignore[arg-type]

    assert await judge(ResolutionState(reply="Done.")) is None
    assert stores.llm_profiles.list() == []


def _llm(model: str) -> LLM:
    return LLM(model=model, api_key=SecretStr("k"), usage_id="agent")


@pytest.mark.asyncio
async def test_the_decisions_role_picks_the_judge_profile(monkeypatch, tmp_path):
    seen: list[DecisionModel] = []

    async def fake_judge(model, state):
        seen.append(model)
        return ResolutionVerdict(probability=1.0, owed="nothing")

    monkeypatch.setattr(resolution_judge, "judge_resolution", fake_judge)
    stores = _stores(tmp_path, ModelRoles(decisions="jev"))
    stores.llm_profiles.save("jev", _llm("typesafe/jev-latest"), include_secrets=True)

    judge = resolution_judge.make_resolution_judge(
        lambda: _llm("openai/gpt-4o"),
        lambda: stores,  # type: ignore[arg-type]
    )
    await judge(ResolutionState(reply="Done."))

    assert isinstance(seen[0], LLMDecisionModel)
    assert seen[0].llm.model == "typesafe/jev-latest"
    # Nothing was copied from the conversation's model.
    assert RESOLUTION_JUDGE_PROFILE_NAME not in stores.llm_profiles.list()


@pytest.mark.asyncio
async def test_a_deleted_decisions_profile_fails_the_judgment(tmp_path):
    stores = _stores(tmp_path, ModelRoles(decisions="gone"))
    judge = resolution_judge.make_resolution_judge(
        lambda: _llm("openai/gpt-4o"),
        lambda: stores,  # type: ignore[arg-type]
    )

    # The board shows a failed judgment as Needs you; nothing is created.
    with pytest.raises(FileNotFoundError):
        await judge(ResolutionState(reply="Done."))
    assert stores.llm_profiles.list() == []
