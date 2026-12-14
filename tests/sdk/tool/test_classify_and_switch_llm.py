import json
import types
from pathlib import Path

import pytest

from openhands.sdk import LLM, LocalConversation, OpenHandsAgentSettings
from openhands.sdk.agent import Agent
from openhands.sdk.llm import Message, RouterLLM, TextContent, llm_profile_store
from openhands.sdk.llm.llm_profile_store import LLMProfileStore
from openhands.sdk.llm.meta_profile_store import MetaProfile, MetaProfileStore
from openhands.sdk.testing import TestLLM
from openhands.sdk.tool.builtins import (
    ClassifyAndSwitchLLMAction,
    ClassifyAndSwitchLLMExecutor,
    ClassifyAndSwitchLLMObservation,
    ClassifyAndSwitchLLMTool,
)
from openhands.sdk.tool.builtins.classify_and_switch_llm import (
    _recent_messages_text,
    build_classifier_messages,
    build_classifier_prompt,
    build_router_classifier_messages,
    parse_class_index,
    parse_direct_model,
    parse_router_route,
    render_direct_prompt,
)


META = {
    "classifier_model": "classifier",
    "classes": [
        {"description": "UI / images", "model": "fast"},
        {"description": "tests", "model": "slow"},
    ],
}

DIRECT_META = {
    "classifier_model": "classifier",
    "prompt_template": (
        "Pick one model.\n\n"
        "{{ model_table }}\n\n"
        "Task:\n{{ instance_text }}\n\n"
        'Return ONLY JSON: {"model": "<exact model name>", "reason": "<short>"}'
    ),
    "model_table": "- GPT-5.4\n- MiniMax-M3",
}


def _make_llm(model: str, usage_id: str) -> LLM:
    return TestLLM.from_messages([], model=model, usage_id=usage_id)


@pytest.fixture()
def meta_store(tmp_path: Path) -> MetaProfileStore:
    meta_dir = tmp_path / "meta-profiles"
    meta_dir.mkdir()
    (meta_dir / "balanced.json").write_text(json.dumps(META), encoding="utf-8")
    return MetaProfileStore(base_dir=meta_dir)


@pytest.fixture()
def profile_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LLMProfileStore:
    profile_dir = tmp_path / "profiles"
    profile_dir.mkdir()
    monkeypatch.setattr(llm_profile_store, "_DEFAULT_PROFILE_DIR", profile_dir)
    store = LLMProfileStore(base_dir=profile_dir)
    store.save("fast", _make_llm("fast-model", "fast"))
    store.save("slow", _make_llm("slow-model", "slow"))
    store.save("gpt-5.4", _make_llm("gpt-model", "gpt"))
    store.save("minimax-m3", _make_llm("slow-model", "minimax"))
    store.save("default", _make_llm("default-profile-model", "default-profile"))
    return store


def _make_conversation() -> LocalConversation:
    return LocalConversation(
        agent=Agent(llm=_make_llm("default-model", "default"), tools=[]),
        workspace=Path.cwd(),
    )


def _make_router_conversation() -> LocalConversation:
    router = RouterLLM(
        llms_for_routing={
            "fast": _make_llm("fast-model", "fast"),
            "slow": _make_llm("slow-model", "slow"),
        }
    )
    return LocalConversation(
        agent=Agent(llm=router, tools=[]),
        workspace=Path.cwd(),
    )


def _patch_classifier(
    conversation: LocalConversation,
    monkeypatch: pytest.MonkeyPatch,
    reply: str,
) -> None:
    """Make the classifier profile resolve to a scripted TestLLM."""
    real_load = conversation._profile_store.load

    def fake_load(name: str, *, cipher=None):
        if name == "classifier":
            return TestLLM.from_messages(
                [Message(role="assistant", content=[TextContent(text=reply)])],
                usage_id="classifier",
            )
        return real_load(name, cipher=cipher)

    monkeypatch.setattr(conversation._profile_store, "load", fake_load)


# ── pure helpers ──────────────────────────────────────────────────────────


def test_build_classifier_prompt_lists_categories() -> None:
    from openhands.sdk.llm.meta_profile_store import MetaProfile

    prompt = build_classifier_prompt(MetaProfile.model_validate(META))
    assert prompt.startswith("You are a model-routing classifier.")
    assert "1. UI / images" in prompt
    assert "2. tests" in prompt
    assert "respond with 0" in prompt.lower()


@pytest.mark.parametrize(
    "reply,expected",
    [
        ("1", 1),
        ("2", 2),
        ("0", 0),
        ("9", 0),  # out of range -> no match
        ("none", 0),  # no integer -> no match
        ("Category 2 fits best", 2),
    ],
)
def test_parse_class_index(reply: str, expected: int) -> None:
    assert parse_class_index(reply, num_classes=2) == expected


def test_render_direct_prompt_replaces_supported_placeholders() -> None:
    from openhands.sdk.llm.meta_profile_store import MetaProfile

    prompt = render_direct_prompt(
        MetaProfile.model_validate(DIRECT_META),
        "user: add parser tests",
    )

    # The rendered body no longer includes the system prefix; it lives in the
    # system message assembled by build_classifier_messages.
    assert "You are a model-routing classifier." not in prompt
    assert "{{" not in prompt
    assert "- GPT-5.4" in prompt
    assert "user: add parser tests" in prompt


def test_build_classifier_messages_class_mode_has_system_and_user() -> None:
    from openhands.sdk.llm.meta_profile_store import MetaProfile

    messages = build_classifier_messages(MetaProfile.model_validate(META), "user: hi")

    assert [m.role for m in messages] == ["system", "user"]
    system_text = "".join(
        c.text for c in messages[0].content if isinstance(c, TextContent)
    )
    user_text = "".join(
        c.text for c in messages[1].content if isinstance(c, TextContent)
    )
    assert system_text.startswith("You are a model-routing classifier.")
    assert "1. UI / images" in system_text
    assert "user: hi" in user_text
    assert "Category number:" in user_text


def test_build_classifier_messages_direct_mode_has_system_and_user() -> None:
    from openhands.sdk.llm.meta_profile_store import MetaProfile

    messages = build_classifier_messages(
        MetaProfile.model_validate(DIRECT_META), "user: add parser tests"
    )

    # Direct-routing must not send a system-only request: some providers
    # (e.g. MiniMax) reject "chat content is empty" when there is no user turn.
    assert [m.role for m in messages] == ["system", "user"]
    system_text = "".join(
        c.text for c in messages[0].content if isinstance(c, TextContent)
    )
    user_text = "".join(
        c.text for c in messages[1].content if isinstance(c, TextContent)
    )
    assert system_text == "You are a model-routing classifier."
    assert "user: add parser tests" in user_text
    assert "- GPT-5.4" in user_text
    assert user_text  # non-empty


def test_build_router_classifier_messages_uses_router_routes() -> None:
    from openhands.sdk.llm.meta_profile_store import MetaProfile

    router = RouterLLM(
        llms_for_routing={
            "fast": _make_llm("fast-model", "fast"),
            "slow": _make_llm("slow-model", "slow"),
        }
    )
    messages = build_router_classifier_messages(
        MetaProfile.model_validate(META), "user: add parser tests", router
    )

    assert [m.role for m in messages] == ["system", "user"]
    user_text = "".join(
        c.text for c in messages[1].content if isinstance(c, TextContent)
    )
    assert "Routes:" in user_text
    assert "- fast" in user_text
    assert "model: fast-model" in user_text
    assert "UI / images" in user_text
    assert '"route": "<exact route name>"' in user_text


def test_build_router_classifier_messages_overrides_direct_model_table() -> None:
    from openhands.sdk.llm.meta_profile_store import MetaProfile

    router = RouterLLM(llms_for_routing={"slow": _make_llm("slow-model", "slow")})
    messages = build_router_classifier_messages(
        MetaProfile.model_validate(DIRECT_META), "user: add parser tests", router
    )

    user_text = "".join(
        c.text for c in messages[1].content if isinstance(c, TextContent)
    )
    assert "- slow" in user_text
    assert "slow-model" in user_text
    assert "GPT-5.4" not in user_text


@pytest.mark.parametrize(
    "reply,expected",
    [
        ('{"model": "GPT-5.4", "reason": "qa"}', "GPT-5.4"),
        ('```json\n{"model": "MiniMax-M3", "reason": "tests"}\n```', "MiniMax-M3"),
        ('{"route": "MiniMax-M3", "reason": "tests"}', "MiniMax-M3"),
        ("I choose GPT-5.4 for this task", "GPT-5.4"),
        ('{"model": "unknown"}', None),
    ],
)
def test_parse_direct_model(reply: str, expected: str | None) -> None:
    assert parse_direct_model(reply, ["GPT-5.4", "MiniMax-M3"]) == expected


def test_parse_direct_model_matches_saved_profile_names_case_insensitively() -> None:
    assert parse_direct_model('{"model": "GPT-5.4"}', ["gpt-5.4"]) == "gpt-5.4"
    assert parse_direct_model('{"model": "MiniMax-M3"}', ["minimax-m3"]) == (
        "minimax-m3"
    )


def test_parse_router_route_accepts_unique_underlying_model() -> None:
    router = RouterLLM(
        llms_for_routing={
            "gpt-5.5-copy": _make_llm("openhands/gpt-5.5", "gpt-copy"),
            "gpt-sol": _make_llm("openhands/gpt-sol", "gpt-sol"),
        }
    )

    assert (
        parse_router_route('{"route": "openhands/gpt-5.5"}', router) == "gpt-5.5-copy"
    )
    assert parse_router_route("I choose openhands/gpt-sol", router) == "gpt-sol"


def test_parse_router_route_rejects_ambiguous_underlying_model() -> None:
    router = RouterLLM(
        llms_for_routing={
            "primary": _make_llm("openhands/gpt-5.5", "primary"),
            "secondary": _make_llm("openhands/gpt-5.5", "secondary"),
        }
    )

    assert parse_router_route('{"route": "openhands/gpt-5.5"}', router) is None


def test_recent_messages_text_takes_last_n() -> None:
    from openhands.sdk.event.llm_convertible.message import MessageEvent

    events = [
        MessageEvent(
            source="user",
            llm_message=Message(role="user", content=[TextContent(text=f"m{i}")]),
        )
        for i in range(8)
    ]
    walked: list[MessageEvent] = []

    def walk_back():
        for event in reversed(events):
            walked.append(event)
            yield event

    conv = types.SimpleNamespace(state=types.SimpleNamespace(walk_back=walk_back))

    text = _recent_messages_text(conv, limit=3)  # type: ignore[arg-type]
    assert text == "user: m5\nuser: m6\nuser: m7"
    # Only the tail is read, never the whole history.
    assert len(walked) <= 4


# ── create() ──────────────────────────────────────────────────────────────


def test_create_falls_back_to_first_when_no_active_profile(
    meta_store: MetaProfileStore,
) -> None:
    # "balanced" is the only profile, so it is the first one resolved.
    # Resolution is deferred to invocation time, so check the resolver directly.
    tool = ClassifyAndSwitchLLMTool.create(meta_profile_store=meta_store)[0]
    assert isinstance(tool.executor, ClassifyAndSwitchLLMExecutor)
    assert tool.executor._resolve_meta_profile().classifier_model == "classifier"


def test_create_picks_alphabetically_first_meta_profile(
    meta_store: MetaProfileStore,
) -> None:
    # Add a second profile whose name sorts before "balanced".
    other = dict(META)
    other["classifier_model"] = "other-classifier"
    (Path(meta_store.base_dir) / "aaa.json").write_text(
        json.dumps(other), encoding="utf-8"
    )
    assert meta_store.list()[0] == "aaa"
    tool = ClassifyAndSwitchLLMTool.create(meta_profile_store=meta_store)[0]
    assert isinstance(tool.executor, ClassifyAndSwitchLLMExecutor)
    assert tool.executor._resolve_meta_profile().classifier_model == "other-classifier"


def test_create_does_not_touch_disk_when_no_meta_profiles_exist(
    tmp_path: Path,
) -> None:
    # Deferred resolution: create() must not read the store, so an empty (or
    # missing) meta-profile dir cannot break agent/conversation startup.
    empty_store = MetaProfileStore(base_dir=tmp_path / "empty")
    tools = ClassifyAndSwitchLLMTool.create(meta_profile_store=empty_store)
    assert len(tools) == 1
    assert isinstance(tools[0].executor, ClassifyAndSwitchLLMExecutor)


def test_create_does_not_load_missing_active_meta_profile(
    meta_store: MetaProfileStore,
) -> None:
    # A dangling active_meta_profile must not raise at create() time.
    tool = ClassifyAndSwitchLLMTool.create(
        active_meta_profile="does-not-exist", meta_profile_store=meta_store
    )[0]
    assert isinstance(tool.executor, ClassifyAndSwitchLLMExecutor)


def test_create_rejects_unknown_params(meta_store: MetaProfileStore) -> None:
    with pytest.raises(ValueError):
        ClassifyAndSwitchLLMTool.create(
            active_meta_profile="balanced",
            meta_profile_store=meta_store,
            bogus=1,
        )


def test_create_loads_meta_profile(meta_store: MetaProfileStore) -> None:
    tool = ClassifyAndSwitchLLMTool.create(
        active_meta_profile="balanced", meta_profile_store=meta_store
    )[0]
    assert tool.name == "route_task_to_model"
    assert isinstance(tool.executor, ClassifyAndSwitchLLMExecutor)
    assert tool.executor._resolve_meta_profile().classifier_model == "classifier"


def test_create_prefers_inline_meta_profile_over_filesystem(tmp_path: Path) -> None:
    empty_store = MetaProfileStore(base_dir=tmp_path / "empty")
    tool = ClassifyAndSwitchLLMTool.create(
        active_meta_profile="cloud-router",
        meta_profile=DIRECT_META,
        meta_profile_store=empty_store,
    )[0]

    assert isinstance(tool.executor, ClassifyAndSwitchLLMExecutor)
    assert tool.executor._resolve_meta_profile() == MetaProfile.model_validate(
        DIRECT_META
    )


def test_resolve_prefers_store_over_stale_inline_blob(tmp_path: Path) -> None:
    """The store is authoritative when an active name is set.

    Regression for the inline-blob divergence: activation bakes an inline
    ``meta_profile`` blob, but a subsequent ``PATCH /api/settings`` that only
    changes the active name must not keep routing with the stale blob. With a
    name set, the executor loads the meta-profile from the store by name; the
    inline blob is only a fallback when the store cannot resolve the name
    (e.g. cloud runtimes with no store on disk).
    """
    meta_dir = tmp_path / "meta-profiles"
    meta_dir.mkdir()
    profile_a = dict(META)
    profile_a["classifier_model"] = "classifier-a"
    profile_b = dict(META)
    profile_b["classifier_model"] = "classifier-b"
    (meta_dir / "a.json").write_text(json.dumps(profile_a), encoding="utf-8")
    (meta_dir / "b.json").write_text(json.dumps(profile_b), encoding="utf-8")
    store = MetaProfileStore(base_dir=meta_dir)

    # Simulate activation of "a": name set AND inline blob baked (profile a).
    tool = ClassifyAndSwitchLLMTool.create(
        active_meta_profile="a",
        meta_profile=MetaProfile.model_validate(profile_a),
        meta_profile_store=store,
    )[0]
    assert isinstance(tool.executor, ClassifyAndSwitchLLMExecutor)
    assert tool.executor._resolve_meta_profile().classifier_model == "classifier-a"

    # Now only the active name changes to "b" (PATCH /api/settings), but the
    # inline blob is still profile a's (stale). The store must win.
    stale = ClassifyAndSwitchLLMTool.create(
        active_meta_profile="b",
        meta_profile=MetaProfile.model_validate(profile_a),
        meta_profile_store=store,
    )[0]
    assert isinstance(stale.executor, ClassifyAndSwitchLLMExecutor)
    assert stale.executor._resolve_meta_profile().classifier_model == "classifier-b"

    # And overwriting the active file is reflected (no stale inline blob wins).
    profile_a_updated = dict(profile_a)
    profile_a_updated["classifier_model"] = "classifier-a-prime"
    (meta_dir / "a.json").write_text(json.dumps(profile_a_updated), encoding="utf-8")
    overwritten = ClassifyAndSwitchLLMTool.create(
        active_meta_profile="a",
        meta_profile=MetaProfile.model_validate(profile_a),
        meta_profile_store=store,
    )[0]
    assert isinstance(overwritten.executor, ClassifyAndSwitchLLMExecutor)
    assert (
        overwritten.executor._resolve_meta_profile().classifier_model
        == "classifier-a-prime"
    )


def test_create_uses_oh_persistence_dir_meta_profiles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    meta_dir = tmp_path / "meta-profiles"
    meta_dir.mkdir()
    (meta_dir / "balanced.json").write_text(json.dumps(META), encoding="utf-8")
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path))

    tool = ClassifyAndSwitchLLMTool.create(active_meta_profile="balanced")[0]

    assert isinstance(tool.executor, ClassifyAndSwitchLLMExecutor)
    assert tool.executor._resolve_meta_profile().classifier_model == "classifier"


# ── executor ──────────────────────────────────────────────────────────────


def _register_tool(
    conversation: LocalConversation, meta_store: MetaProfileStore
) -> None:
    tool = ClassifyAndSwitchLLMTool.create(
        active_meta_profile="balanced", meta_profile_store=meta_store
    )[0]
    conversation._ensure_agent_ready()
    conversation.agent.add_runtime_tools([tool])


def test_executor_switches_to_matched_class(
    profile_store, meta_store, monkeypatch
) -> None:
    conversation = _make_conversation()
    _register_tool(conversation, meta_store)
    _patch_classifier(conversation, monkeypatch, reply="1")

    obs = conversation.execute_tool("route_task_to_model", ClassifyAndSwitchLLMAction())

    assert isinstance(obs, ClassifyAndSwitchLLMObservation)
    assert not obs.is_error
    assert obs.model == "fast"
    assert obs.chosen_class == "UI / images"
    assert conversation.agent.llm.model == "fast-model"


def test_executor_router_llm_switches_to_selected_route(
    profile_store, meta_store, monkeypatch
) -> None:
    conversation = _make_router_conversation()
    _register_tool(conversation, meta_store)
    _patch_classifier(conversation, monkeypatch, reply='{"route": "slow"}')

    obs = conversation.execute_tool("route_task_to_model", ClassifyAndSwitchLLMAction())

    assert isinstance(obs, ClassifyAndSwitchLLMObservation)
    assert not obs.is_error
    assert obs.model == "slow"
    assert obs.chosen_class == "route: slow"
    assert obs.active_model == "slow-model"
    assert isinstance(conversation.agent.llm, RouterLLM)
    assert conversation.agent.llm.selection.mode == "manual"
    assert conversation.agent.llm.selection.manual_route_name == "slow"
    assert conversation.agent.llm.active_llm is not None
    assert conversation.agent.llm.active_llm.model == "slow-model"


def test_executor_router_llm_switches_when_classifier_returns_model_id(
    profile_store, meta_store, monkeypatch
) -> None:
    conversation = _make_router_conversation()
    _register_tool(conversation, meta_store)
    _patch_classifier(conversation, monkeypatch, reply='{"route": "slow-model"}')

    obs = conversation.execute_tool("route_task_to_model", ClassifyAndSwitchLLMAction())

    assert isinstance(obs, ClassifyAndSwitchLLMObservation)
    assert not obs.is_error
    assert obs.model == "slow"
    assert obs.chosen_class == "route: slow"
    assert obs.active_model == "slow-model"
    assert isinstance(conversation.agent.llm, RouterLLM)
    assert conversation.agent.llm.selection.manual_route_name == "slow"
    assert conversation.agent.llm.active_llm is not None
    assert conversation.agent.llm.active_llm.model == "slow-model"


def test_executor_router_llm_keeps_router_when_classifier_uses_plain_route_name(
    profile_store, meta_store, monkeypatch
) -> None:
    conversation = _make_router_conversation()
    _register_tool(conversation, meta_store)
    _patch_classifier(conversation, monkeypatch, reply="fast")

    obs = conversation.execute_tool("route_task_to_model", ClassifyAndSwitchLLMAction())

    assert isinstance(obs, ClassifyAndSwitchLLMObservation)
    assert not obs.is_error
    assert obs.model == "fast"
    assert isinstance(conversation.agent.llm, RouterLLM)
    assert conversation.agent.llm.selection.manual_route_name == "fast"


def test_executor_router_llm_errors_when_route_is_unknown(
    profile_store, meta_store, monkeypatch
) -> None:
    conversation = _make_router_conversation()
    _register_tool(conversation, meta_store)
    _patch_classifier(conversation, monkeypatch, reply='{"route": "missing"}')

    obs = conversation.execute_tool("route_task_to_model", ClassifyAndSwitchLLMAction())

    assert isinstance(obs, ClassifyAndSwitchLLMObservation)
    assert obs.is_error
    assert obs.model is None
    assert isinstance(conversation.agent.llm, RouterLLM)
    assert conversation.agent.llm.selection.mode == "auto"
    assert "RouterLLM route" in obs.text


def test_executor_uses_inline_cloud_llms_without_profile_store(tmp_path) -> None:
    conversation = _make_conversation()
    conversation._profile_store = LLMProfileStore(base_dir=tmp_path / "empty-profiles")
    classifier = TestLLM.from_messages(
        [Message(role="assistant", content=[TextContent(text="1")])],
        model="classifier-model",
        usage_id="classifier",
    )
    tool = ClassifyAndSwitchLLMTool.create(
        active_meta_profile="cloud-router",
        meta_profile=META,
        meta_profile_llms={
            "classifier": classifier,
            "fast": _make_llm("cloud-fast-model", "fast"),
            "slow": _make_llm("cloud-slow-model", "slow"),
        },
        meta_profile_store=MetaProfileStore(base_dir=tmp_path / "empty-meta"),
    )[0]
    conversation._ensure_agent_ready()
    conversation.agent.add_runtime_tools([tool])

    obs = conversation.execute_tool("route_task_to_model", ClassifyAndSwitchLLMAction())

    assert isinstance(obs, ClassifyAndSwitchLLMObservation)
    assert not obs.is_error
    assert obs.model == "fast"
    assert conversation.agent.llm.model == "cloud-fast-model"


def test_classifier_call_is_accounted_in_conversation_stats(
    profile_store, meta_store, monkeypatch
) -> None:
    """The classifier completion must spend through the conversation registry.

    Regression for the budget-bypass bug: the classifier LLM has to be
    registered in ``conversation.llm_registry`` (under a stable usage id) so its
    tokens/cost land in ``conversation_stats`` and count against
    ``max_budget_per_run`` — an unregistered LLM would spend off the books.
    """
    conversation = _make_conversation()
    _register_tool(conversation, meta_store)
    _patch_classifier(conversation, monkeypatch, reply="1")

    usage_id = "classifier:classifier"
    assert usage_id not in conversation.conversation_stats.usage_to_metrics

    obs = conversation.execute_tool("route_task_to_model", ClassifyAndSwitchLLMAction())

    assert isinstance(obs, ClassifyAndSwitchLLMObservation)
    assert not obs.is_error
    # The classifier LLM is now both registered and tracked by the stats, so
    # its spend is included in the combined (budget-enforced) metrics.
    assert usage_id in conversation.llm_registry.list_usage_ids()
    assert usage_id in conversation.conversation_stats.usage_to_metrics


def test_classifier_call_receives_conversation_call_context(
    profile_store, meta_store, monkeypatch
) -> None:
    """The classifier completion must carry the conversation's call context.

    Regression: the classifier LLM is not reachable from ``Agent.step()``, so
    nothing else threads context into its completion. Without an explicit
    ``call_context`` the call would send no ``x-litellm-session-id`` header and
    would not participate in the conversation's prompt cache.
    """
    conversation = _make_conversation()
    _register_tool(conversation, meta_store)

    seen: list[object] = []

    real_load = conversation._profile_store.load

    class RecordingClassifier(TestLLM):
        __test__ = False

        def completion(self, messages, *args, **kwargs):
            seen.append(kwargs.get("call_context"))
            return super().completion(messages, *args, **kwargs)

    def fake_load(name: str, *, cipher=None):
        if name != "classifier":
            return real_load(name, cipher=cipher)
        return RecordingClassifier.from_messages(
            [Message(role="assistant", content=[TextContent(text="1")])],
            usage_id="classifier",
        )

    monkeypatch.setattr(conversation._profile_store, "load", fake_load)

    obs = conversation.execute_tool("route_task_to_model", ClassifyAndSwitchLLMAction())

    assert isinstance(obs, ClassifyAndSwitchLLMObservation)
    assert not obs.is_error
    expected = conversation.get_llm_call_context()
    assert seen == [expected]
    assert expected.session_id == str(conversation._state.id)


def test_repeated_routing_reuses_one_classifier_usage_bucket(
    profile_store, meta_store, monkeypatch
) -> None:
    """A second routing call must reuse the cached classifier, not re-register."""
    conversation = _make_conversation()
    _register_tool(conversation, meta_store)
    _patch_classifier(conversation, monkeypatch, reply="1")

    conversation.execute_tool("route_task_to_model", ClassifyAndSwitchLLMAction())
    conversation.execute_tool("route_task_to_model", ClassifyAndSwitchLLMAction())

    usage_ids = conversation.llm_registry.list_usage_ids()
    assert usage_ids.count("classifier:classifier") == 1


def test_executor_errors_when_no_class_matches(
    profile_store, meta_store, monkeypatch
) -> None:
    # Classifier returns 0 (no matching category): the tool must fail loudly
    # instead of silently routing to a default model. The conversation's LLM
    # is left untouched.
    conversation = _make_conversation()
    _register_tool(conversation, meta_store)
    _patch_classifier(conversation, monkeypatch, reply="0")

    obs = conversation.execute_tool("route_task_to_model", ClassifyAndSwitchLLMAction())

    assert isinstance(obs, ClassifyAndSwitchLLMObservation)
    assert obs.is_error
    assert obs.model is None
    assert obs.chosen_class is None
    assert conversation.agent.llm.model == "default-model"


def test_executor_direct_prompt_switches_to_selected_model(
    profile_store, tmp_path, monkeypatch
) -> None:
    meta_dir = tmp_path / "direct-meta-profiles"
    meta_dir.mkdir()
    (meta_dir / "pareto.json").write_text(json.dumps(DIRECT_META), encoding="utf-8")
    direct_store = MetaProfileStore(base_dir=meta_dir)
    conversation = _make_conversation()
    tool = ClassifyAndSwitchLLMTool.create(
        active_meta_profile="pareto", meta_profile_store=direct_store
    )[0]
    conversation._ensure_agent_ready()
    conversation.agent.add_runtime_tools([tool])
    _patch_classifier(conversation, monkeypatch, reply='{"model": "MiniMax-M3"}')

    obs = conversation.execute_tool("route_task_to_model", ClassifyAndSwitchLLMAction())

    assert isinstance(obs, ClassifyAndSwitchLLMObservation)
    assert not obs.is_error
    assert obs.model == "minimax-m3"
    assert obs.chosen_class == "model: minimax-m3"
    assert conversation.agent.llm.model == "slow-model"


def test_executor_direct_prompt_errors_when_model_is_unknown(
    profile_store, tmp_path, monkeypatch
) -> None:
    # Classifier reply doesn't resolve to a saved profile: the tool must fail
    # loudly instead of silently routing to a default model.
    meta_dir = tmp_path / "direct-meta-profiles"
    meta_dir.mkdir()
    (meta_dir / "pareto.json").write_text(json.dumps(DIRECT_META), encoding="utf-8")
    direct_store = MetaProfileStore(base_dir=meta_dir)
    conversation = _make_conversation()
    tool = ClassifyAndSwitchLLMTool.create(
        active_meta_profile="pareto", meta_profile_store=direct_store
    )[0]
    conversation._ensure_agent_ready()
    conversation.agent.add_runtime_tools([tool])
    _patch_classifier(conversation, monkeypatch, reply='{"model": "unknown"}')

    obs = conversation.execute_tool("route_task_to_model", ClassifyAndSwitchLLMAction())

    assert isinstance(obs, ClassifyAndSwitchLLMObservation)
    assert obs.is_error
    assert obs.model is None
    assert obs.chosen_class is None
    assert conversation.agent.llm.model == "default-model"


def test_executor_errors_when_classifier_profile_missing(
    profile_store, meta_store
) -> None:
    conversation = _make_conversation()
    _register_tool(conversation, meta_store)
    # No "classifier" profile saved and no patch -> load fails.

    obs = conversation.execute_tool("route_task_to_model", ClassifyAndSwitchLLMAction())

    assert obs.is_error
    assert "classifier" in obs.text
    assert conversation.agent.llm.model == "default-model"


def test_executor_errors_when_target_profile_missing(
    profile_store, meta_store, monkeypatch
) -> None:
    conversation = _make_conversation()
    _register_tool(conversation, meta_store)
    # classifier picks class 2 -> "slow", but remove it from the store.
    (Path(profile_store.base_dir) / "slow.json").unlink()
    _patch_classifier(conversation, monkeypatch, reply="2")

    obs = conversation.execute_tool("route_task_to_model", ClassifyAndSwitchLLMAction())

    assert isinstance(obs, ClassifyAndSwitchLLMObservation)
    assert obs.is_error
    assert obs.model == "slow"
    assert "not found" in obs.text


def test_executor_errors_when_no_meta_profile_available(
    profile_store, tmp_path
) -> None:
    # Empty store + no active profile: invocation (not startup) reports the error.
    empty_store = MetaProfileStore(base_dir=tmp_path / "empty")
    conversation = _make_conversation()
    tool = ClassifyAndSwitchLLMTool.create(meta_profile_store=empty_store)[0]
    conversation._ensure_agent_ready()
    conversation.agent.add_runtime_tools([tool])

    obs = conversation.execute_tool("route_task_to_model", ClassifyAndSwitchLLMAction())

    assert obs.is_error
    assert "no meta-profile" in obs.text.lower()
    assert conversation.agent.llm.model == "default-model"


def test_executor_errors_when_active_meta_profile_missing(
    profile_store, meta_store
) -> None:
    # Dangling active_meta_profile: invocation reports the error, no crash.
    conversation = _make_conversation()
    tool = ClassifyAndSwitchLLMTool.create(
        active_meta_profile="does-not-exist", meta_profile_store=meta_store
    )[0]
    conversation._ensure_agent_ready()
    conversation.agent.add_runtime_tools([tool])

    obs = conversation.execute_tool("route_task_to_model", ClassifyAndSwitchLLMAction())

    assert obs.is_error
    assert "resolve" in obs.text.lower()


def test_missing_active_meta_profile_does_not_break_startup(
    meta_store, monkeypatch
) -> None:
    # The whole point of deferring the load: a missing active meta-profile must
    # not break _ensure_agent_ready() / conversation startup.
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(meta_store.base_dir.parent))
    agent = OpenHandsAgentSettings(
        llm=_make_llm("default-model", "default"),
        tools=[],
        enable_classify_and_switch_llm_tool=True,
        active_meta_profile="does-not-exist",
    ).create_agent()
    conversation = LocalConversation(agent=agent, workspace=Path.cwd())

    # Must not raise even though the active meta-profile file does not exist.
    conversation._ensure_agent_ready()

    assert any(t.name == "ClassifyAndSwitchLLMTool" for t in agent.tools)


# ── create_agent wiring ─────────────────────────────────────────────────────


def test_create_agent_adds_tool_when_enabled(meta_store, monkeypatch) -> None:
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(meta_store.base_dir.parent))
    agent = OpenHandsAgentSettings(
        llm=_make_llm("default-model", "default"),
        enable_classify_and_switch_llm_tool=True,
        active_meta_profile="balanced",
    ).create_agent()

    assert any(t.name == "ClassifyAndSwitchLLMTool" for t in agent.tools)


def test_create_agent_passes_inline_meta_profile_without_filesystem(tmp_path) -> None:
    agent = OpenHandsAgentSettings(
        llm=_make_llm("default-model", "default"),
        enable_classify_and_switch_llm_tool=True,
        active_meta_profile="cloud-router",
        meta_profile=MetaProfile.model_validate(DIRECT_META),
    ).create_agent()

    tool = next(t for t in agent.tools if t.name == "ClassifyAndSwitchLLMTool")
    assert MetaProfile.model_validate(tool.params["meta_profile"]) == (
        MetaProfile.model_validate(DIRECT_META)
    )


def test_create_agent_passes_inline_cloud_llms() -> None:
    inline_llm = _make_llm("cloud-model", "cloud")
    agent = OpenHandsAgentSettings(
        llm=_make_llm("default-model", "default"),
        enable_classify_and_switch_llm_tool=True,
        active_meta_profile="cloud-router",
        meta_profile=MetaProfile.model_validate(DIRECT_META),
        meta_profile_llms={"classifier": inline_llm},
    ).create_agent()

    tool = next(t for t in agent.tools if t.name == "ClassifyAndSwitchLLMTool")
    assert tool.params["meta_profile_llms"]["classifier"] == inline_llm


def test_create_agent_adds_tool_when_enabled_without_active_profile(
    meta_store, monkeypatch
) -> None:
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(meta_store.base_dir.parent))
    # No active_meta_profile: the tool is still wired and resolves the first one.
    agent = OpenHandsAgentSettings(
        llm=_make_llm("default-model", "default"),
        enable_classify_and_switch_llm_tool=True,
    ).create_agent()

    assert any(t.name == "ClassifyAndSwitchLLMTool" for t in agent.tools)


def test_create_agent_omits_tool_when_disabled() -> None:
    agent = OpenHandsAgentSettings(
        llm=_make_llm("default-model", "default"),
    ).create_agent()

    assert not any(t.name == "ClassifyAndSwitchLLMTool" for t in agent.tools)
