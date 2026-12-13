import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import SecretStr

from openhands.sdk import LLM, LocalConversation
from openhands.sdk.agent import Agent
from openhands.sdk.agent.acp_agent import ACPAgent
from openhands.sdk.context.condenser import LLMSummarizingCondenser
from openhands.sdk.context.view import View
from openhands.sdk.conversation.persistence_const import BASE_STATE
from openhands.sdk.conversation.state import (
    ConversationExecutionStatus,
    ConversationState,
)
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.event.llm_convertible import MessageEvent
from openhands.sdk.llm import Message, MessageToolCall, TextContent, llm_profile_store
from openhands.sdk.llm.llm_profile_store import LLMProfileStore
from openhands.sdk.llm.router import MultimodalRouter, RouterLLM
from openhands.sdk.testing import TestLLM
from openhands.sdk.utils.cipher import Cipher
from tests.conftest import create_mock_litellm_response


def _make_llm(model: str, usage_id: str) -> LLM:
    return TestLLM.from_messages([], model=model, usage_id=usage_id)


def _message_event(content: str) -> MessageEvent:
    return MessageEvent(
        llm_message=Message(role="user", content=[TextContent(text=content)]),
        source="user",
    )


@pytest.fixture()
def profile_store(tmp_path, monkeypatch):
    """
    Create a temp profile store with 'fast' and
    'slow' profiles saved via _make_llm.
    """

    profile_dir = tmp_path / "profiles"
    profile_dir.mkdir()
    monkeypatch.setattr(llm_profile_store, "_DEFAULT_PROFILE_DIR", profile_dir)

    store = LLMProfileStore(base_dir=profile_dir)
    store.save("fast", _make_llm("fast-model", "fast"))
    store.save("slow", _make_llm("slow-model", "slow"))
    return store


def _make_conversation(profile_store_dir: Path | None = None) -> LocalConversation:
    return LocalConversation(
        agent=Agent(
            llm=_make_llm("default-model", "test-llm"),
            tools=[],
        ),
        workspace=Path.cwd(),
        profile_store_dir=profile_store_dir,
    )


def test_switch_acp_model_rejects_non_acp_agent():
    """switch_acp_model is only valid for ACP conversations."""
    conv = _make_conversation()  # plain Agent, not ACPAgent
    with pytest.raises(ValueError, match="only supported for ACP"):
        conv.switch_acp_model("haiku")


def _make_acp_conversation(tmp_path) -> tuple[LocalConversation, ACPAgent]:
    """A persisted ACP conversation with a faked-out live session.

    The fake ``_conn`` / ``_executor`` let ``set_acp_model`` issue its
    protocol call without launching a real ACP subprocess.
    """
    agent = ACPAgent(acp_command=["echo", "test"], acp_model="model-a")
    agent._conn = MagicMock()
    agent._conn.set_session_model = AsyncMock()
    agent._session_id = "sess-1"
    agent._agent_name = "codex-acp"
    executor = MagicMock()
    executor.run_async = MagicMock(side_effect=lambda coro, **_: asyncio.run(coro))
    agent._executor = executor
    conv = LocalConversation(
        agent=agent,
        workspace=tmp_path,
        persistence_dir=str(tmp_path / "persist"),
    )
    return conv, agent


def _make_pre_session_acp_conversation(tmp_path) -> tuple[LocalConversation, ACPAgent]:
    """An ACP conversation created but not yet ``run()``.

    No ``_conn`` / ``_session_id`` / ``_executor`` is wired, so there is no live
    session — ``switch_acp_model`` must defer rather than issue a protocol call.
    """
    agent = ACPAgent(acp_command=["echo", "test"], acp_model="model-a")
    agent._agent_name = "codex-acp"
    conv = LocalConversation(
        agent=agent,
        workspace=tmp_path,
        persistence_dir=str(tmp_path / "persist"),
    )
    return conv, agent


def test_switch_llm_rejects_acp_agent(tmp_path):
    """switch_llm is refused on an ACP conversation (#4158).

    The ACP subprocess owns its model, so swapping OpenHands' LLM would only
    overwrite the ``acp-managed`` placeholder without changing what runs.
    """
    conv, _ = _make_pre_session_acp_conversation(tmp_path)
    base_before = conv.state._fs.read(BASE_STATE)

    with pytest.raises(ValueError, match="switch_acp_model"):
        conv.switch_llm(_make_llm("other-model", "other"))

    assert conv.agent.llm.usage_id == "acp-managed"
    assert conv.state.agent.llm.usage_id == "acp-managed"
    assert conv.state._fs.read(BASE_STATE) == base_before


def test_switch_profile_rejects_acp_agent(tmp_path, profile_store):
    """switch_profile is refused on an ACP conversation, as switch_llm is."""
    conv, _ = _make_pre_session_acp_conversation(tmp_path)

    with pytest.raises(ValueError, match="switch_acp_model"):
        conv.switch_profile("fast")

    assert conv.agent.llm.usage_id == "acp-managed"
    assert conv.state.agent.llm.usage_id == "acp-managed"


def test_switch_acp_model_before_session_defers_and_persists(tmp_path):
    """A pre-``run()`` switch persists the new model without raising.

    Regression for #3763: ``switch_acp_model`` used to call ``set_acp_model``
    first, which raised ``RuntimeError`` before the first ``run()``, so the
    persist block never ran and the new model was silently lost — the first
    session kept the construction-time ``acp_model``. With no live session the
    live call must be skipped and the value persisted, so session creation on
    the first ``run()`` honors the switched model.
    """
    conv, agent = _make_pre_session_acp_conversation(tmp_path)
    assert not agent.has_live_acp_session

    conv.switch_acp_model("model-b")

    # The authoritative model moved even though no live session was touched.
    switched = conv.agent
    assert isinstance(switched, ACPAgent)
    assert switched.acp_model == "model-b"
    assert not switched.has_live_acp_session
    assert isinstance(conv.state.agent, ACPAgent)
    assert conv.state.agent.acp_model == "model-b"
    # Cold-read hint updated for the chip/picker before any session exists.
    assert conv.state.agent_state["acp_current_model_id"] == "model-b"

    # Survives a restart before the first run: base_state.json carries the
    # switched model, and model_post_init re-derives the sentinel LLM from it,
    # so the first session starts on model-b (acceptance criterion #3).
    base_text = conv.state._fs.read(BASE_STATE)
    reloaded = ConversationState.model_validate(json.loads(base_text))
    assert isinstance(reloaded.agent, ACPAgent)
    assert reloaded.agent.acp_model == "model-b"
    assert reloaded.agent.llm.model == "model-b"


@pytest.mark.parametrize("model", ["", "   "])
def test_switch_acp_model_before_session_rejects_blank_model(tmp_path, model):
    """A blank model is refused before the first ``run()`` too, as it is live.

    The pre-session path used to skip ``set_acp_model`` (which owns the
    non-empty check) and persist the value unchecked, so ``acp_model`` became
    ``"   "``.
    """
    conv, agent = _make_pre_session_acp_conversation(tmp_path)

    with pytest.raises(ValueError, match="non-empty"):
        conv.switch_acp_model(model)

    assert conv.agent is agent
    assert isinstance(conv.state.agent, ACPAgent)
    assert conv.state.agent.acp_model == "model-a"
    assert conv.state.agent_state.get("acp_current_model_id") != model


def test_switch_acp_model_persists_authoritative_model(tmp_path):
    """A runtime switch persists as the authoritative ``acp_model``.

    Regression for the review finding that re-assigning the same (mutated)
    agent object was an autosave no-op, and that the frozen ``acp_model``
    field — which ``model_post_init`` / ``_start_acp_server`` read on
    reload/resume — stayed at its construction-time value.
    """
    conv, agent = _make_acp_conversation(tmp_path)
    live_conn = agent._conn

    conv.switch_acp_model("model-b")

    # In-memory: agent + state agree on the new model, and the live connection
    # survived the model_copy so the conversation can keep running.
    switched = conv.agent
    assert isinstance(switched, ACPAgent)
    assert switched.acp_model == "model-b"
    assert isinstance(conv.state.agent, ACPAgent)
    assert conv.state.agent.acp_model == "model-b"
    assert switched.llm.model == "model-b"
    assert switched._conn is live_conn
    assert switched._session_id == "sess-1"

    # On disk: base_state.json actually changed (not an autosave no-op), and the
    # persisted agent reconstructs with the switched model as authoritative.
    base_text = conv.state._fs.read(BASE_STATE)
    reloaded = ConversationState.model_validate(json.loads(base_text))
    assert isinstance(reloaded.agent, ACPAgent)
    assert reloaded.agent.acp_model == "model-b"
    # model_post_init derives the sentinel LLM model from the persisted acp_model.
    assert reloaded.agent.llm.model == "model-b"


def test_switch_acp_model_refreshes_surfaced_current_model_id(tmp_path):
    """After a live switch, the model state surfaced on ``ConversationInfo``
    must reflect the new model, not the stale session-start value.

    Regression for the software-agent-sdk#3347 + #3390 integration: the chip /
    inline picker reads ``ACPAgent.current_model_id`` (and the persisted
    ``acp_current_model_id`` hint on cold reads). Without refreshing both on a
    runtime switch, the chip goes stale exactly when it matters most.
    """
    conv, agent = _make_acp_conversation(tmp_path)
    agent._current_model_id = "model-a"  # what _init captured at session start
    # Deliberately do NOT pre-seed ``acp_current_model_id`` in agent_state:
    # an older/custom server may not have reported a model at init, yet a
    # successful switch is authoritative and must still persist the hint.
    assert "acp_current_model_id" not in conv.state.agent_state

    conv.switch_acp_model("model-b")

    switched = conv.agent
    assert isinstance(switched, ACPAgent)
    # Live PrivateAttr (carried onto the persisted agent by the model_copy).
    assert switched.current_model_id == "model-b"
    # Persisted hint written unconditionally for cold reads before re-init.
    assert conv.state.agent_state["acp_current_model_id"] == "model-b"


def test_switch_acp_effort_before_session_persists(tmp_path):
    conv, _ = _make_pre_session_acp_conversation(tmp_path)

    conv.switch_acp_effort("high")

    reloaded = ConversationState.model_validate(
        json.loads(conv.state._fs.read(BASE_STATE))
    )
    assert isinstance(reloaded.agent, ACPAgent)
    assert reloaded.agent.acp_effort == "high"
    assert conv.state.agent_state["acp_current_effort"] == "high"


def test_switch_acp_effort_live_applies_and_persists(tmp_path):
    conv, agent = _make_acp_conversation(tmp_path)
    agent._model_via_config_option = True
    conn = agent._conn
    assert conn is not None
    conn.set_config_option = AsyncMock(
        return_value={
            "config_options": [
                {
                    "id": "reasoning_effort",
                    "type": "select",
                    "category": "thought_level",
                    "current_value": "low",
                    "options": [{"value": "low"}, {"value": "high"}],
                }
            ]
        }
    )

    conv.switch_acp_effort("low")

    conn.set_config_option.assert_awaited_once_with(
        config_id="reasoning_effort", value="low", session_id="sess-1"
    )
    switched = conv.agent
    assert isinstance(switched, ACPAgent)
    assert switched.acp_effort == "low"
    assert switched.current_effort == "low"
    assert switched._conn is conn
    assert conv.state.agent_state["acp_current_effort"] == "low"


def test_switch_acp_effort_rejected_keeps_persisted_state(tmp_path):
    conv, agent = _make_acp_conversation(tmp_path)

    with pytest.raises(ValueError, match="non-empty"):
        conv.switch_acp_effort(" ")
    with pytest.raises(ValueError, match="no session config options"):
        conv.switch_acp_effort("high")

    assert conv.agent is agent
    assert agent.acp_effort is None
    assert "acp_current_effort" not in conv.state.agent_state


def test_switch_acp_effort_rejects_non_acp_agent():
    with pytest.raises(ValueError, match="only supported for ACP"):
        _make_conversation().switch_acp_effort("high")


def test_switch_acp_model_disarms_discarded_agent_finalizer(tmp_path):
    """The pre-switch agent must not tear down the shared live session.

    Regression: ``switch_acp_model`` swaps in a shallow ``model_copy`` that
    shares ``_conn`` / ``_executor`` / ``_process`` with the old agent. Without
    disarming it first, ``ACPAgent.__del__`` -> ``close()`` on the discarded
    agent closes the connection, kills the subprocess and shuts down the
    executor — out from under the copy, breaking the next turn.
    """
    conv, old_agent = _make_acp_conversation(tmp_path)
    live_conn = old_agent._conn
    live_executor = old_agent._executor
    lifecycle = MagicMock()
    lifecycle.path = tmp_path / "auth.json"
    lifecycle.may_have_changed = True
    old_agent._file_credential_lifecycles["CODEX_AUTH_JSON"] = lifecycle
    credential_lock = old_agent._file_credential_lock
    client = MagicMock()
    old_agent._client = client
    old_agent._bind_file_credential_masking()
    old_agent._register_atexit_cleanup()
    old_cleanup = old_agent._atexit_callback

    conv.switch_acp_model("model-b")

    # The copy took over the live runtime...
    switched = conv.agent
    assert isinstance(switched, ACPAgent)
    assert switched._conn is live_conn
    assert switched._executor is live_executor
    assert switched._file_credential_lifecycles == {"CODEX_AUTH_JSON": lifecycle}
    assert switched._file_credential_lock is credential_lock
    assert old_agent._atexit_callback is None
    assert switched._atexit_callback is not None
    assert switched._atexit_callback is not old_cleanup

    # ...and the discarded agent's finalizer was disarmed (marked closed)
    # WITHOUT clearing its runtime references — an in-flight ask_agent()/fork
    # still holding the old agent keeps a valid connection.
    assert old_agent._closed is True
    assert old_agent._conn is live_conn
    assert old_agent._executor is live_executor
    assert old_agent._file_credential_lifecycles == {}
    lifecycle.track_current.reset_mock()
    client.before_mask()
    lifecycle.track_current.assert_called_once_with()

    # Simulating GC (__del__ -> close()) on the disarmed old agent is a no-op:
    # the copy's shared connection/executor are left intact.
    live_executor.run_async.reset_mock()
    old_agent.close()
    live_executor.run_async.assert_not_called()
    live_executor.close.assert_not_called()
    switched.release_runtime()
    assert switched._atexit_callback is None


def test_switch_profile(profile_store):
    """switch_profile switches the agent's LLM."""
    conv = _make_conversation()
    conv.switch_profile("fast")
    assert conv.agent.llm.model == "fast-model"
    conv.switch_profile("slow")
    assert conv.agent.llm.model == "slow-model"


def test_switch_profile_uses_custom_profile_store(tmp_path: Path) -> None:
    profile_dir = tmp_path / "profiles"
    store = LLMProfileStore(profile_dir)
    store.save("fast", _make_llm("fast-model", "fast"))

    conv = _make_conversation(profile_store_dir=profile_dir)
    conv.switch_profile("fast")

    assert conv.agent.llm.model == "fast-model"


def test_switch_profile_updates_state(profile_store):
    """switch_profile updates conversation state agent."""
    conv = _make_conversation()
    conv.switch_profile("fast")
    assert conv.state.agent.llm.model == "fast-model"


def test_switch_between_profiles(profile_store):
    """Switch fast -> slow -> fast, verify model changes each time."""
    conv = _make_conversation()

    conv.switch_profile("fast")
    assert conv.agent.llm.model == "fast-model"

    conv.switch_profile("slow")
    assert conv.agent.llm.model == "slow-model"

    conv.switch_profile("fast")
    assert conv.agent.llm.model == "fast-model"


def test_switch_reuses_registry_entry(profile_store):
    """Switching back to a profile reuses the same registry LLM object."""
    conv = _make_conversation()

    conv.switch_profile("fast")
    llm_first = conv.llm_registry.get("profile:fast")

    conv.switch_profile("slow")
    conv.switch_profile("fast")
    llm_second = conv.llm_registry.get("profile:fast")

    assert llm_first is llm_second


def test_switch_nonexistent_raises(profile_store):
    """Switching to a nonexistent profile raises FileNotFoundError."""
    conv = _make_conversation()
    with pytest.raises(FileNotFoundError):
        conv.switch_profile("nonexistent")
    assert conv.agent.llm.model == "default-model"
    assert conv.state.agent.llm.model == "default-model"


def test_switch_profile_preserves_prompt_cache_key(profile_store):
    """Regression test for #2918: switching keeps conversation cache identity."""
    conv = _make_conversation()
    expected = str(conv.id)
    assert conv.get_llm_call_context().prompt_cache_key == expected

    conv.switch_profile("fast")
    assert conv.get_llm_call_context().prompt_cache_key == expected

    conv.switch_profile("slow")
    assert conv.get_llm_call_context().prompt_cache_key == expected

    # Switching back to a cached registry entry must not change the context.
    conv.switch_profile("fast")
    assert conv.get_llm_call_context().prompt_cache_key == expected


def test_switch_then_send_message(profile_store):
    """switch_profile followed by send_message doesn't crash on registry collision."""
    conv = _make_conversation()
    conv.switch_profile("fast")
    # send_message triggers _ensure_agent_ready which re-registers agent LLMs;
    # the switched LLM must not cause a duplicate registration error.
    conv.send_message("hello")


@pytest.fixture()
def empty_profile_store(tmp_path, monkeypatch):
    """Empty profile dir — simulates the agent-server sandbox where the
    app-server has never uploaded profile JSON. This is the real failure
    mode #3017 is fixing.
    """
    profile_dir = tmp_path / "profiles"
    profile_dir.mkdir()
    monkeypatch.setattr(llm_profile_store, "_DEFAULT_PROFILE_DIR", profile_dir)
    return profile_dir


def test_switch_llm_swaps_when_store_empty(empty_profile_store):
    """Real app-server case (#3017): profile is unknown to the sandbox FS,
    the app-server supplies the LLM directly, and the swap succeeds.
    """
    conv = _make_conversation()
    inline = _make_llm("inline-model", "caller-supplied-id")

    conv.switch_llm(inline)

    assert conv.agent.llm.model == "inline-model"
    # State must agree — agent_server reads agent.llm via _state.
    assert conv.state.agent.llm.model == "inline-model"
    # Caller's usage_id is preserved as the registry key.
    assert conv.agent.llm.usage_id == "caller-supplied-id"
    assert conv.llm_registry.get("caller-supplied-id").model == "inline-model"
    # Cache identity belongs to the conversation, not the selected LLM.
    assert conv.get_llm_call_context().prompt_cache_key == str(conv.id)


def test_switch_llm_refreshes_llm_condenser_credentials(
    empty_profile_store, tmp_path, monkeypatch
):
    """A mid-session LLM switch must also refresh the default condenser LLM.

    The condenser owns a separate copy of the agent LLM. If the agent LLM is
    switched but that copy is left behind, normal turns can keep working while
    the next condensation request still calls the old no-credential model.
    """
    initial_llm = LLM(model="litellm_proxy/old-model", usage_id="default")
    initial_condenser_llm = initial_llm.model_copy(update={"usage_id": "condenser"})
    initial_condenser_llm.reset_metrics()
    condenser = LLMSummarizingCondenser(
        llm=initial_condenser_llm,
        max_size=100,
        keep_first=2,
    )
    conv = LocalConversation(
        agent=Agent(llm=initial_llm, condenser=condenser, tools=[]),
        workspace=tmp_path,
    )
    conv._ensure_agent_ready()

    switched_llm = LLM(
        model="litellm_proxy/new-model",
        api_key=SecretStr("new-test-key"),
        usage_id="profile:new",
    )

    conv.switch_llm(switched_llm)

    assert conv.agent.llm.model == "litellm_proxy/new-model"
    assert isinstance(conv.agent.condenser, LLMSummarizingCondenser)
    assert isinstance(conv.state.agent.condenser, LLMSummarizingCondenser)

    condenser_llm = conv.agent.condenser.llm
    state_condenser_llm = conv.state.agent.condenser.llm
    assert condenser_llm is not initial_condenser_llm
    assert condenser_llm.model == "litellm_proxy/new-model"
    assert condenser_llm.usage_id == "condenser"
    assert isinstance(condenser_llm.api_key, SecretStr)
    assert condenser_llm.api_key.get_secret_value() == "new-test-key"
    assert state_condenser_llm.model == condenser_llm.model
    assert state_condenser_llm.api_key == condenser_llm.api_key
    assert condenser_llm.metrics is not conv.agent.llm.metrics
    assert condenser_llm.telemetry.metrics is condenser_llm.metrics

    async def _fake_acompletion(**kwargs):
        return create_mock_litellm_response(
            content="condensed summary",
            model=kwargs["model"],
        )

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_acompletion", _fake_acompletion)

    response = asyncio.run(
        condenser_llm.acompletion(
            [Message(role="user", content=[TextContent(text="summarize")])]
        )
    )

    content = response.message.content[0]
    assert isinstance(content, TextContent)
    assert content.text == "condensed summary"


def test_switch_llm_condenser_can_generate_condensation(
    empty_profile_store, tmp_path, monkeypatch
):
    initial_llm = LLM(model="litellm_proxy/old-model", usage_id="default")
    condenser = LLMSummarizingCondenser(
        llm=initial_llm.model_copy(update={"usage_id": "condenser"}),
        max_size=6,
        keep_first=1,
    )
    conv = LocalConversation(
        agent=Agent(llm=initial_llm, condenser=condenser, tools=[]),
        workspace=tmp_path,
    )
    conv._ensure_agent_ready()

    switched_llm = LLM(
        model="litellm_proxy/new-model",
        api_key=SecretStr("new-test-key"),
        usage_id="profile:new",
    )
    conv.switch_llm(switched_llm)

    def _fake_completion(**kwargs):
        return create_mock_litellm_response(
            content="condensed summary",
            model=kwargs["model"],
        )

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", _fake_completion)

    assert isinstance(conv.agent.condenser, LLMSummarizingCondenser)
    condensation = conv.agent.condenser.get_condensation(
        View.from_events([_message_event(f"event {i}") for i in range(12)]),
        agent_llm=conv.agent.llm,
    )

    assert condensation.summary == "condensed summary"
    assert len(condensation.forgotten_event_ids) > 0


def test_switch_llm_preserves_independent_condenser_profile(
    empty_profile_store, tmp_path
):
    initial_llm = LLM(
        model="litellm_proxy/agent-old",
        api_key=SecretStr("agent-old-key"),
        usage_id="default",
    )
    independent_condenser_llm = LLM(
        model="litellm_proxy/condenser-profile",
        api_key=SecretStr("condenser-key"),
        usage_id="condenser",
    )
    condenser = LLMSummarizingCondenser(
        llm=independent_condenser_llm,
        max_size=100,
        keep_first=2,
    )
    conv = LocalConversation(
        agent=Agent(llm=initial_llm, condenser=condenser, tools=[]),
        workspace=tmp_path,
    )
    conv._ensure_agent_ready()

    conv.switch_llm(
        LLM(
            model="litellm_proxy/agent-new",
            api_key=SecretStr("agent-new-key"),
            usage_id="profile:new",
        )
    )

    assert isinstance(conv.agent.condenser, LLMSummarizingCondenser)
    condenser_llm = conv.agent.condenser.llm
    assert condenser_llm.model == "litellm_proxy/condenser-profile"
    assert isinstance(condenser_llm.api_key, SecretStr)
    assert condenser_llm.api_key.get_secret_value() == "condenser-key"


def test_switch_llm_then_send_message(empty_profile_store):
    """send_message triggers _ensure_agent_ready, which re-registers agent
    LLMs in the registry. switch_llm adds an entry under the caller's
    usage_id; this must not collide with the agent's own LLM
    re-registration on the next send_message().
    """
    conv = _make_conversation()
    conv.switch_llm(_make_llm("inline-model", "x"))
    conv.send_message("hello")


def test_switch_between_two_llms(empty_profile_store):
    """Consecutive switch_llm calls under distinct usage_ids each register
    their own slot and end up as the agent's LLM.
    """
    conv = _make_conversation()

    conv.switch_llm(_make_llm("model-a", "x"))
    assert conv.agent.llm.model == "model-a"

    conv.switch_llm(_make_llm("model-b", "y"))
    assert conv.agent.llm.model == "model-b"


def test_switch_llm_does_not_consult_store(empty_profile_store, monkeypatch):
    """switch_llm must not hit LLMProfileStore.load — the caller is
    authoritative. Guards against a regression where the inline path
    silently falls through to disk IO.
    """
    calls: list[str] = []

    def _spy_load(self, name):
        calls.append(name)
        raise FileNotFoundError(name)

    monkeypatch.setattr(LLMProfileStore, "load", _spy_load)

    conv = _make_conversation()
    conv.switch_llm(_make_llm("inline-model", "x"))

    assert calls == [], f"profile store was consulted: {calls}"


def test_switch_profile_decrypts_with_cipher(tmp_path, monkeypatch):
    """A profile saved with cipher-encrypted secrets must decrypt on switch
    so the agent's LLM ends up with the plaintext API key, not a Fernet
    token (regression for #3164).
    """
    profile_dir = tmp_path / "profiles"
    profile_dir.mkdir()
    monkeypatch.setattr(llm_profile_store, "_DEFAULT_PROFILE_DIR", profile_dir)

    cipher = Cipher("test-key-for-switch-profile")
    store = LLMProfileStore(base_dir=profile_dir)
    store.save(
        "encrypted",
        LLM(
            model="gpt-4o",
            usage_id="encrypted",
            api_key=SecretStr("plaintext-secret"),
        ),
        include_secrets=True,
        cipher=cipher,
    )

    conv = LocalConversation(
        agent=Agent(
            llm=_make_llm("default-model", "test-llm"),
            tools=[],
        ),
        workspace=Path.cwd(),
        cipher=cipher,
    )

    conv.switch_profile("encrypted")

    api_key = conv.agent.llm.api_key
    assert isinstance(api_key, SecretStr)
    assert api_key.get_secret_value() == "plaintext-secret"


def test_switch_profile_delegates_to_switch_llm(profile_store, monkeypatch):
    """switch_profile loads from disk and delegates to switch_llm; the LLM
    handed off carries the canonical ``profile:{name}`` usage_id.
    """
    conv = _make_conversation()
    seen: list[LLM] = []
    real_switch_llm = conv.switch_llm

    def _spy(llm):
        seen.append(llm)
        real_switch_llm(llm)

    monkeypatch.setattr(conv, "switch_llm", _spy)

    conv.switch_profile("fast")

    assert len(seen) == 1
    assert seen[0].usage_id == "profile:fast"
    assert seen[0].model == "fast-model"


def test_duplicate_usage_ids_in_registration_loop_are_silently_deduped(tmp_path):
    """Regression: if agent LLM and condenser LLM both carry the same
    usage_id (as happens when a conversation is deserialised from a
    base_state.json written before #3368), _ensure_agent_ready() must
    NOT raise ValueError.  The first-write-wins contract means only
    the agent LLM entry is registered; the condenser duplicate is
    silently skipped.
    """
    # Simulate the broken persisted state: condenser inherits the agent LLM's usage_id
    agent_llm = LLM(
        model="gpt-4o-mini", api_key=SecretStr("test-key"), usage_id="default"
    )
    condenser_llm = agent_llm.model_copy()  # inherits usage_id="default"
    condenser = LLMSummarizingCondenser(llm=condenser_llm, max_size=100, keep_first=2)
    agent = Agent(llm=agent_llm, condenser=condenser, tools=[])

    conv = LocalConversation(agent=agent, workspace=tmp_path)

    # Must not raise ValueError("Usage ID 'default' already exists in registry")
    conv._ensure_agent_ready()

    # First-write-wins: only one entry under the shared usage_id
    assert conv.llm_registry.list_usage_ids().count("default") == 1


def test_switch_llm_tool_during_arun_does_not_deadlock(profile_store, tmp_path):
    """Regression for #3485: a ``switch_llm`` tool call during ``arun()`` must
    not deadlock the conversation runtime.

    ``arun()`` holds the ConversationState lock across the (async) agent step
    while tools execute on worker threads. ``switch_llm()`` used to re-acquire
    that lock from the tool worker thread, which deadlocked against the run
    loop that already held it and was blocked awaiting the tool — no
    observation was ever emitted and the conversation hung in ``running``.

    The agent emits the switch and a finish in a single step, so the switch
    happens mid-step (the deadlock site) and the run can complete.
    """
    llm = TestLLM.from_messages(
        [
            Message(
                role="assistant",
                content=[TextContent(text="")],
                tool_calls=[
                    MessageToolCall(
                        id="switch_1",
                        name="switch_llm",
                        arguments='{"profile_name": "fast", "reason": "test"}',
                        origin="completion",
                    ),
                    MessageToolCall(
                        id="finish_1",
                        name="finish",
                        arguments='{"message": "done"}',
                        origin="completion",
                    ),
                ],
            ),
        ],
        model="default-model",
        usage_id="test-llm",
    )

    # Resolve the tools from BUILT_IN_TOOL_CLASSES (no global registry writes).
    agent = Agent(llm=llm, include_default_tools=["FinishTool", "SwitchLLMTool"])
    conv = LocalConversation(agent=agent, workspace=tmp_path, visualizer=None)
    conv.send_message("please switch")

    # Bounded so a regression surfaces as a fast test failure rather than a
    # hung suite. On the fixed path arun() completes near-instantly.
    asyncio.run(asyncio.wait_for(conv.arun(), timeout=10))

    assert conv.state.execution_status == ConversationExecutionStatus.FINISHED
    # The switch took effect: the agent now carries the 'fast' profile's model.
    assert conv.agent.llm.model == "fast-model"


def test_switch_llm_to_subscription_profile_keeps_condenser(
    monkeypatch, empty_profile_store
):
    import openhands.sdk.conversation.impl.local_conversation as local_conversation

    condenser = LLMSummarizingCondenser(
        llm=_make_llm("condenser-model", "condenser"),
        max_size=100,
        keep_first=5,
    )
    conv = LocalConversation(
        agent=Agent(
            llm=_make_llm("default-model", "test-llm"),
            tools=[],
            condenser=condenser,
        ),
        workspace=Path.cwd(),
    )
    assert conv.agent.condenser is condenser

    def fake_create_subscription_llm_from_config(llm: LLM) -> LLM:
        runtime = llm.model_copy()
        if llm.auth_type == "subscription":
            runtime.is_subscription = True
        return runtime

    monkeypatch.setattr(
        local_conversation,
        "create_subscription_llm_from_config",
        fake_create_subscription_llm_from_config,
    )

    conv.switch_llm(
        LLM(
            model="gpt-5.4",
            usage_id="profile:codex",
            auth_type="subscription",
            subscription_vendor="openai",
        )
    )

    assert conv.agent.llm.is_subscription
    # Condenser must NOT be disabled for subscription LLMs — the condenser's
    # own LLM config differs from the agent's, so it is preserved as-is.
    assert conv.agent.condenser is condenser
    assert conv.state.agent.condenser is condenser

    conv.switch_llm(_make_llm("regular-model", "regular"))

    assert conv.agent.llm.model == "regular-model"
    assert conv.agent.condenser is condenser
    assert conv.state.agent.condenser is condenser


def test_switch_llm_replaces_registered_usage_id_after_init(empty_profile_store):
    """#5636: once the agent initialized, ``default`` is registered. Posting a
    different config under that usage_id must install it, not keep the old LLM,
    and the usage's accrued metrics must carry over to the new LLM.
    """
    # Plain LLMs: agent init registers only base-class LLMs, not TestLLM.
    original = LLM(model="original-model", api_key=SecretStr("k"))
    conv = LocalConversation(
        agent=Agent(llm=original, tools=[]),
        workspace=Path.cwd(),
    )
    conv.send_message("hi")  # initializes the agent and registers "default"
    conv.llm_registry.get("default").metrics.add_cost(0.5)

    # usage_id omitted: it defaults to "default", the registered slot.
    conv.switch_llm(LLM(model="switched-model", api_key=SecretStr("k")))

    assert conv.agent.llm.model == "switched-model"
    assert conv.state.agent.llm.model == "switched-model"
    assert conv.llm_registry.get("default") is conv.agent.llm
    stats_metrics = conv.state.stats.usage_to_metrics["default"]
    assert stats_metrics.accumulated_cost == 0.5
    assert conv.agent.llm.metrics is stats_metrics


def test_switch_llm_identical_config_reuses_registered_llm(empty_profile_store):
    """Re-posting the registered config under the same usage_id keeps the
    registered LLM object (and its metrics) instead of replacing it.
    """
    conv = _make_conversation()
    conv.switch_llm(_make_llm("model-a", "x"))
    registered = conv.llm_registry.get("x")

    conv.switch_llm(_make_llm("model-b", "y"))
    conv.switch_llm(_make_llm("model-a", "x"))

    assert conv.agent.llm is registered
    assert conv.llm_registry.get("x") is registered


def _make_router() -> MultimodalRouter:
    return MultimodalRouter(
        llms_for_routing={
            MultimodalRouter.PRIMARY_MODEL_KEY: _make_llm("primary-model", "primary"),
            MultimodalRouter.SECONDARY_MODEL_KEY: _make_llm(
                "secondary-model", "secondary"
            ),
        }
    )


def test_switch_routed_llm_updates_agent_and_state(tmp_path):
    router = _make_router()
    conv = LocalConversation(agent=Agent(llm=router, tools=[]), workspace=tmp_path)

    conv.switch_routed_llm(MultimodalRouter.PRIMARY_MODEL_KEY)

    assert isinstance(conv.agent.llm, MultimodalRouter)
    assert conv.agent.llm.selection.mode == "manual"
    assert (
        conv.agent.llm.selection.manual_route_name == MultimodalRouter.PRIMARY_MODEL_KEY
    )
    assert conv.state.agent.llm is conv.agent.llm


def test_resume_auto_llm_routing_updates_agent_and_state(tmp_path):
    router = _make_router().with_manual_route(MultimodalRouter.PRIMARY_MODEL_KEY)
    conv = LocalConversation(agent=Agent(llm=router, tools=[]), workspace=tmp_path)

    conv.resume_auto_llm_routing()

    assert isinstance(conv.agent.llm, MultimodalRouter)
    assert conv.agent.llm.selection.mode == "auto"
    assert conv.agent.llm.selection.manual_route_name is None
    assert conv.state.agent.llm is conv.agent.llm


def test_switch_routed_llm_survives_state_roundtrip(tmp_path):
    router = _make_router()
    conv = LocalConversation(agent=Agent(llm=router, tools=[]), workspace=tmp_path)
    conv.switch_routed_llm(MultimodalRouter.SECONDARY_MODEL_KEY)

    reloaded = ConversationState.model_validate(
        json.loads(conv.state.model_dump_json())
    )

    assert isinstance(reloaded.agent.llm, MultimodalRouter)
    assert reloaded.agent.llm.selection.mode == "manual"
    assert (
        reloaded.agent.llm.selection.manual_route_name
        == MultimodalRouter.SECONDARY_MODEL_KEY
    )
    assert set(reloaded.agent.llm.available_routes()) == {"primary", "secondary"}


def test_switch_routed_llm_rejects_non_router(tmp_path):
    conv = LocalConversation(
        agent=Agent(llm=_make_llm("plain-model", "plain"), tools=[]),
        workspace=tmp_path,
    )

    with pytest.raises(ValueError, match="not a RouterLLM"):
        conv.switch_routed_llm("anything")


def test_add_model_router_route_wraps_plain_llm(tmp_path):
    profile_store_dir = tmp_path / "profiles"
    LLMProfileStore(profile_store_dir).save("reviewer", LLM(model="reviewer-model"))
    conv = LocalConversation(
        agent=Agent(llm=_make_llm("plain-model", "default"), tools=[]),
        workspace=tmp_path,
        profile_store_dir=profile_store_dir,
    )

    status = conv.add_model_router_route("reviewer")

    assert isinstance(conv.agent.llm, RouterLLM)
    assert status.enabled is True
    assert status.selection is not None
    assert status.selection.mode == "auto"
    assert [route.name for route in status.routes] == ["default", "reviewer"]
    assert conv.agent.llm.llms_for_routing["reviewer"].usage_id == "profile:reviewer"
    assert (
        conv.llm_registry.get("profile:reviewer")
        is conv.agent.llm.llms_for_routing["reviewer"]
    )
    assert conv.state.agent.llm is conv.agent.llm


def test_add_model_router_route_extends_existing_router(tmp_path):
    profile_store_dir = tmp_path / "profiles"
    LLMProfileStore(profile_store_dir).save(
        "reviewer-profile", LLM(model="reviewer-model")
    )
    conv = LocalConversation(
        agent=Agent(llm=_make_router(), tools=[]),
        workspace=tmp_path,
        profile_store_dir=profile_store_dir,
    )

    status = conv.add_model_router_route("reviewer-profile", route_name="reviewer")
    conv.switch_routed_llm("reviewer")

    assert isinstance(conv.agent.llm, MultimodalRouter)
    assert {route.name for route in status.routes} == {
        "primary",
        "secondary",
        "reviewer",
    }
    assert conv.agent.llm.selection.mode == "manual"
    assert conv.agent.llm.selection.manual_route_name == "reviewer"
    assert conv.agent.llm.llms_for_routing["reviewer"].model == "reviewer-model"


def test_add_model_router_route_rejects_duplicate_name(tmp_path):
    profile_store_dir = tmp_path / "profiles"
    LLMProfileStore(profile_store_dir).save("other", LLM(model="other-model"))
    conv = LocalConversation(
        agent=Agent(llm=_make_router(), tools=[]),
        workspace=tmp_path,
        profile_store_dir=profile_store_dir,
    )

    with pytest.raises(ValueError, match="already exists"):
        conv.add_model_router_route("other", route_name="primary")


def test_add_model_router_route_rejects_missing_profile(tmp_path):
    conv = LocalConversation(
        agent=Agent(llm=_make_router(), tools=[]),
        workspace=tmp_path,
        profile_store_dir=tmp_path / "profiles",
    )

    with pytest.raises(FileNotFoundError, match="missing"):
        conv.add_model_router_route("missing")


def test_added_model_router_route_survives_profile_change(tmp_path):
    profile_store_dir = tmp_path / "profiles"
    profile_store = LLMProfileStore(profile_store_dir)
    profile_store.save("reviewer", LLM(model="reviewer-model-v1"))
    conv = LocalConversation(
        agent=Agent(llm=_make_llm("plain-model", "default"), tools=[]),
        workspace=tmp_path,
        profile_store_dir=profile_store_dir,
    )
    conv.add_model_router_route("reviewer")

    profile_store.save("reviewer", LLM(model="reviewer-model-v2"))
    reloaded = ConversationState.model_validate(
        json.loads(conv.state.model_dump_json())
    )

    assert isinstance(reloaded.agent.llm, RouterLLM)
    assert reloaded.agent.llm.llms_for_routing["reviewer"].model == (
        "reviewer-model-v1"
    )


def test_switch_llm_before_first_message_records_stats_and_matches_post_switch(
    tmp_path, monkeypatch
):
    """#5639: switch_llm before first message registers stats like post-switch."""

    def _fake_completion(**kwargs):
        return create_mock_litellm_response(
            content="ok",
            model=kwargs["model"],
            prompt_tokens=120,
            completion_tokens=30,
        )

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", _fake_completion)

    # Pre-first-message switch
    pre_conv = LocalConversation(
        agent=Agent(
            llm=LLM(model="gpt-4o", api_key=SecretStr("k"), usage_id="default"),
            tools=[],
        ),
        workspace=tmp_path,
        visualizer=None,
    )
    pre_conv.switch_llm(LLM(model="gpt-4o", api_key=SecretStr("k"), usage_id="early"))
    assert "early" in pre_conv.conversation_stats.usage_to_metrics
    metrics_before_init = pre_conv.conversation_stats.usage_to_metrics["early"]

    pre_conv.send_message("hi")
    pre_conv.run()

    pre_metrics = pre_conv.conversation_stats.usage_to_metrics["early"]
    assert pre_metrics is metrics_before_init
    assert pre_metrics.accumulated_token_usage is not None
    assert pre_metrics.accumulated_token_usage.prompt_tokens == 120
    assert pre_metrics.accumulated_cost > 0
    assert pre_conv.conversation_stats.get_combined_metrics().accumulated_cost == (
        pytest.approx(pre_metrics.accumulated_cost)
    )

    # Post-first-message switch ordering parity for the switched usage_id
    post_conv = LocalConversation(
        agent=Agent(
            llm=LLM(model="gpt-4o", api_key=SecretStr("k"), usage_id="default"),
            tools=[],
        ),
        workspace=tmp_path,
        visualizer=None,
    )
    post_conv.send_message("first")
    post_conv.run()
    post_conv.switch_llm(LLM(model="gpt-4o", api_key=SecretStr("k"), usage_id="early"))
    post_conv.send_message("second")
    post_conv.run()

    post_metrics = post_conv.conversation_stats.usage_to_metrics["early"]
    assert post_metrics.accumulated_token_usage is not None
    assert post_metrics.accumulated_token_usage.prompt_tokens == (
        pre_metrics.accumulated_token_usage.prompt_tokens
    )
    assert post_metrics.accumulated_cost == pytest.approx(pre_metrics.accumulated_cost)


def test_switch_profile_before_first_message_records_stats(tmp_path, monkeypatch):
    """#5639: switch_profile before first message records usage under profile:<name>."""
    profile_dir = tmp_path / "profiles"
    LLMProfileStore(profile_dir).save(
        "fast", LLM(model="gpt-4o", api_key=SecretStr("k"))
    )

    def _fake_completion(**kwargs):
        return create_mock_litellm_response(
            content="ok",
            model=kwargs["model"],
            prompt_tokens=80,
            completion_tokens=20,
        )

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", _fake_completion)

    conv = LocalConversation(
        agent=Agent(
            llm=LLM(model="gpt-4o", api_key=SecretStr("k"), usage_id="default"),
            tools=[],
        ),
        workspace=tmp_path,
        profile_store_dir=profile_dir,
        visualizer=None,
    )
    conv.switch_profile("fast")
    conv.send_message("hi")
    conv.run()

    assert "profile:fast" in conv.conversation_stats.usage_to_metrics
    metrics = conv.conversation_stats.usage_to_metrics["profile:fast"]
    assert metrics.accumulated_token_usage is not None
    assert metrics.accumulated_token_usage.prompt_tokens == 80
    assert metrics.accumulated_cost > 0
    assert conv.conversation_stats.get_combined_metrics().accumulated_cost == (
        pytest.approx(metrics.accumulated_cost)
    )


def test_add_model_router_route_before_first_message_records_stats(
    tmp_path, monkeypatch
):
    """#5639: model-router route added and pinned before first message records stats."""
    profile_dir = tmp_path / "profiles"
    LLMProfileStore(profile_dir).save(
        "reviewer", LLM(model="gpt-4o", api_key=SecretStr("k"))
    )

    def _fake_completion(**kwargs):
        return create_mock_litellm_response(
            content="ok",
            model=kwargs["model"],
            prompt_tokens=64,
            completion_tokens=16,
        )

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", _fake_completion)

    conv = LocalConversation(
        agent=Agent(
            llm=LLM(model="gpt-4o", api_key=SecretStr("k"), usage_id="default"),
            tools=[],
        ),
        workspace=tmp_path,
        profile_store_dir=profile_dir,
        visualizer=None,
    )
    conv.add_model_router_route("reviewer")
    conv.switch_routed_llm("reviewer")
    conv.send_message("hi")
    conv.run()

    assert "profile:reviewer" in conv.conversation_stats.usage_to_metrics
    metrics = conv.conversation_stats.usage_to_metrics["profile:reviewer"]
    assert metrics.accumulated_token_usage is not None
    assert metrics.accumulated_token_usage.prompt_tokens == 64
    assert metrics.accumulated_cost > 0
    assert conv.conversation_stats.get_combined_metrics().accumulated_cost == (
        pytest.approx(metrics.accumulated_cost)
    )


def test_direct_llm_registry_add_before_first_message_records_stats(tmp_path):
    """#5639: direct llm_registry.add before first message wires into stats."""
    conv = LocalConversation(
        agent=Agent(
            llm=LLM(model="gpt-4o", api_key=SecretStr("k"), usage_id="default"),
            tools=[],
        ),
        workspace=tmp_path,
        visualizer=None,
    )
    secondary = LLM(model="gpt-4o", api_key=SecretStr("k"), usage_id="secondary")
    conv.llm_registry.add(secondary)
    secondary.metrics.add_cost(0.14)

    assert "secondary" in conv.conversation_stats.usage_to_metrics
    assert conv.conversation_stats.get_combined_metrics().accumulated_cost == (
        pytest.approx(0.14)
    )

    conv.send_message("hi")
    assert conv.conversation_stats.usage_to_metrics["secondary"] is secondary.metrics
    assert conv.conversation_stats.get_combined_metrics().accumulated_cost == (
        pytest.approx(0.14)
    )


def test_switch_llm_before_first_message_enforces_max_budget_per_run(
    tmp_path, monkeypatch
):
    """#5639: spend on a pre-first-message switched LLM counts toward budget cap."""
    events_received: list = []

    def _fake_completion(**kwargs):
        from litellm.types.utils import (
            ChatCompletionMessageToolCall,
            Choices,
            Function,
            Message as LiteLLMMessage,
            ModelResponse,
            Usage,
        )

        # Return an unknown tool call so the loop proceeds to the budget check
        # instead of terminating as FINISHED on a text-only response.
        tool_call = ChatCompletionMessageToolCall(
            id="call_1",
            type="function",
            function=Function(name="nonexistent_tool", arguments="{}"),
        )
        return ModelResponse(
            id="resp-budget",
            choices=[
                Choices(
                    finish_reason="tool_calls",
                    index=0,
                    message=LiteLLMMessage(
                        role="assistant",
                        content=None,
                        tool_calls=[tool_call],
                    ),
                )
            ],
            created=1234567890,
            model=kwargs["model"],
            object="chat.completion",
            usage=Usage(prompt_tokens=1000, completion_tokens=500, total_tokens=1500),
        )

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", _fake_completion)

    conv = LocalConversation(
        agent=Agent(
            llm=LLM(model="gpt-4o", api_key=SecretStr("k"), usage_id="default"),
            tools=[],
        ),
        workspace=tmp_path,
        visualizer=None,
        max_iteration_per_run=5,
        max_budget_per_run=0.0001,
        callbacks=[events_received.append],
    )
    conv.switch_llm(LLM(model="gpt-4o", api_key=SecretStr("k"), usage_id="early"))
    conv.send_message("hi")
    conv.run()

    assert conv._budget_exceeded_detail() is not None
    assert conv.state.execution_status == ConversationExecutionStatus.ERROR
    budget_errors = [
        e
        for e in events_received
        if isinstance(e, ConversationErrorEvent) and e.code == "MaxBudgetReached"
    ]
    assert len(budget_errors) == 1
    assert "maximum budget limit" in budget_errors[0].detail


def test_switch_llm_same_usage_id_before_first_message_preserves_metrics(tmp_path):
    """#5639: replacing the same usage_id before first message keeps metrics intact."""
    conv = LocalConversation(
        agent=Agent(
            llm=LLM(model="gpt-4o", api_key=SecretStr("k"), usage_id="default"),
            tools=[],
        ),
        workspace=tmp_path,
        visualizer=None,
    )
    conv.switch_llm(LLM(model="gpt-4o", api_key=SecretStr("k"), usage_id="early"))
    metrics = conv.conversation_stats.usage_to_metrics["early"]
    metrics.add_cost(0.3)

    conv.switch_llm(LLM(model="gpt-4o-mini", api_key=SecretStr("k"), usage_id="early"))
    assert conv.conversation_stats.usage_to_metrics["early"] is metrics
    assert conv.agent.llm.metrics is metrics
    assert metrics.accumulated_cost == pytest.approx(0.3)

    conv.send_message("hi")
    assert conv.conversation_stats.usage_to_metrics["early"] is metrics
    assert metrics.accumulated_cost == pytest.approx(0.3)


def test_fork_with_copied_metrics_records_pre_first_message_switch(tmp_path):
    """#5639: fork(reset_metrics=False) wires copied stats to the fork's registry."""
    persist_dir = str(tmp_path / "persist")
    src = LocalConversation(
        agent=Agent(
            llm=LLM(model="gpt-4o", api_key=SecretStr("k"), usage_id="default"),
            tools=[],
        ),
        workspace=tmp_path,
        persistence_dir=persist_dir,
        visualizer=None,
    )
    src.send_message("seed")
    src.llm_registry.get("default").metrics.add_cost(1.0)
    with src.state:
        src.state.tags = {"seeded": "1"}  # trigger autosave of updated stats
    src_id = src.id
    src.close()

    # Resume so src._state.stats._restored_usage_ids contains "default".
    resumed = LocalConversation(
        agent=None,
        workspace=tmp_path,
        persistence_dir=persist_dir,
        conversation_id=src_id,
        visualizer=None,
    )
    resumed.send_message("resumed")
    assert "default" in resumed.state.stats._restored_usage_ids

    fork_conv = resumed.fork(reset_metrics=False)
    try:
        # 1. Pre-first-message switch to a new usage_id lands in fork stats only.
        fork_conv.switch_llm(
            LLM(model="gpt-4o", api_key=SecretStr("k"), usage_id="fork-early")
        )
        fork_conv.llm_registry.get("fork-early").metrics.add_cost(0.25)

        assert "fork-early" in fork_conv.conversation_stats.usage_to_metrics
        assert "fork-early" not in resumed.conversation_stats.usage_to_metrics
        assert fork_conv.conversation_stats.get_combined_metrics().accumulated_cost == (
            pytest.approx(1.25)
        )
        assert resumed.conversation_stats.get_combined_metrics().accumulated_cost == (
            pytest.approx(1.0)
        )

        # 2. Existing copied usage_id also rebinds cleanly after clearing
        # _restored_usage_ids on the forked stats copy.
        fork_conv.switch_llm(
            LLM(model="gpt-4o-mini", api_key=SecretStr("k"), usage_id="default")
        )
        fork_conv.llm_registry.get("default").metrics.add_cost(0.5)
        assert fork_conv.conversation_stats.usage_to_metrics[
            "default"
        ].accumulated_cost == pytest.approx(1.5)
        assert resumed.conversation_stats.usage_to_metrics[
            "default"
        ].accumulated_cost == pytest.approx(1.0)
    finally:
        fork_conv.close()
        resumed.close()
