"""Tests for agent_profiles_router endpoints.

Mirrors the ``test_profiles_router`` (LLM) suite, plus the AgentProfile-specific
contracts: a separate ``active_agent_profile_id`` pointer, pointer-only
activation by id (no ``agent_settings`` write), and the lazy migration seed.
"""

import concurrent.futures
import json
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from openhands.agent_server import agent_profiles_router as router_module
from openhands.agent_server.api import create_app
from openhands.agent_server.config import Config
from openhands.agent_server.profiles_router import MAX_PROFILES
from openhands.sdk.errors import LockTimeout
from openhands.sdk.llm import LLM
from openhands.sdk.llm.llm_profile_store import LLMProfileStore
from openhands.sdk.profiles import (
    ACPAgentProfile,
    AgentProfileStore,
    OpenHandsAgentProfile,
)


@pytest.fixture
def temp_settings_dir(tmp_path, monkeypatch):
    """The server's persistence directory; ``settings.json`` lives in it."""
    settings_dir = tmp_path / "settings"
    settings_dir.mkdir()
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(settings_dir))
    return settings_dir


@pytest.fixture
def temp_agent_profiles_dir(temp_settings_dir):
    """Where the server's stores keep agent profiles."""
    agent_dir = temp_settings_dir / "agent-profiles"
    agent_dir.mkdir()
    return agent_dir


@pytest.fixture
def client(temp_agent_profiles_dir, temp_settings_dir):
    """Test client with isolated agent-profile/settings dirs, no cipher."""
    config = Config(static_files_path=None, session_api_keys=[], secret_key=None)
    return TestClient(create_app(config))


@pytest.fixture
def store(temp_agent_profiles_dir):
    return AgentProfileStore(base_dir=temp_agent_profiles_dir)


@pytest.fixture
def default_llm_profile_store(temp_settings_dir):
    """The LLM profile store of the ``client`` fixture's server, given
    ``OH_PERSISTENCE_DIR`` — see ``ServerStores.llm_profiles``
    (``<dir>/profiles``)."""
    return LLMProfileStore(base_dir=temp_settings_dir / "profiles")


# ── Lazy migration seed ─────────────────────────────────────────────────────


def test_first_list_seeds_default_profile(client):
    """First GET on an empty store seeds exactly one default profile."""
    response = client.get("/api/agent-profiles")

    assert response.status_code == 200
    body = response.json()
    assert len(body["profiles"]) == 1
    seeded = body["profiles"][0]
    assert seeded["name"] == "default"
    assert seeded["agent_kind"] == "openhands"
    assert seeded["llm_profile_ref"] == "default"
    assert seeded["mcp_server_refs"] is None
    # The active pointer is set to the seeded profile's id.
    assert body["active_agent_profile_id"] == seeded["id"]

    # And it is persisted into settings.
    settings = client.get("/api/settings").json()
    assert settings["active_agent_profile_id"] == seeded["id"]


def test_seed_is_idempotent(client):
    """A second GET does not seed again."""
    first = client.get("/api/agent-profiles").json()
    second = client.get("/api/agent-profiles").json()

    assert len(second["profiles"]) == 1
    assert second["active_agent_profile_id"] == first["active_agent_profile_id"]


def test_seed_references_active_llm_profile(client, default_llm_profile_store):
    """The seed references the active LLM profile when one is set."""
    default_llm_profile_store.save("my-llm", LLM(model="gpt-4o-mini"))
    client.patch("/api/settings", json={"active_profile": "my-llm"})

    body = client.get("/api/agent-profiles").json()
    assert body["profiles"][0]["llm_profile_ref"] == "my-llm"


def test_seed_acp_when_settings_acp(client):
    """ACP agent_settings seed an ACP profile (no llm_profile_ref)."""
    client.patch(
        "/api/settings",
        json={"agent_settings_diff": {"agent_kind": "acp", "acp_server": "codex"}},
    )

    body = client.get("/api/agent-profiles").json()
    seeded = body["profiles"][0]
    assert seeded["agent_kind"] == "acp"
    assert seeded["llm_profile_ref"] is None

    detail = client.get("/api/agent-profiles/default").json()
    assert detail["profile"]["acp_server"] == "codex"


def test_seed_backfills_default_llm_profile_when_real_config(
    client, default_llm_profile_store
):
    """No active LLM profile but a *real* live LLM config: seed backfills a
    resolvable 'default' LLM profile.

    Regression test for #3933 — previously ``llm_profile_ref`` fell back to the
    literal 'default' without anything ever creating that LLM profile, so the
    seeded (and active) agent profile 404'd at conversation launch. The backfill
    fires only when the live ``agent_settings.llm`` is real, pre-existing config
    (here: a custom ``base_url``) — the legacy/cloud migration case — not for a
    fresh account's bare SDK defaults (see the ghost-profile test below, #4031).
    """
    # Give the live LLM real config so the backfill is warranted.
    client.patch(
        "/api/settings",
        json={"agent_settings_diff": {"llm": {"base_url": "https://proxy.example/v1"}}},
    )

    body = client.get("/api/agent-profiles").json()
    seeded = body["profiles"][0]
    assert seeded["llm_profile_ref"] == "default"
    assert "default.json" in default_llm_profile_store.list()

    materialized = client.post("/api/agent-profiles/default/materialize").json()
    assert materialized["valid"] is True
    assert materialized["llm_profile_resolved"] is True


def test_seed_skips_ghost_llm_profile_for_bare_defaults(
    client, default_llm_profile_store
):
    """A fresh, never-configured account must NOT get a keyless 'default' LLM
    profile persisted (#4031).

    On bare SDK defaults (``model="gpt-5.5"``, no api_key) the backfill is
    skipped: no ``default.json`` is written, so the LLM profiles list stays
    empty rather than showing an unexplained, non-functional 'ghost' profile.
    The agent profile's ``llm_profile_ref`` is left as a *soft* 'default' ref —
    which materialize reports as dangling (never raises) and which resolves for
    real the moment the user saves an actual LLM profile.
    """
    body = client.get("/api/agent-profiles").json()
    seeded = body["profiles"][0]
    # The agent profile is still seeded, with a soft (unresolved) ref.
    assert seeded["llm_profile_ref"] == "default"
    # ...but no ghost LLM profile is left behind.
    assert "default.json" not in default_llm_profile_store.list()
    assert default_llm_profile_store.list() == []

    # The soft ref surfaces as dangling at materialize time, not a 500.
    materialized = client.post("/api/agent-profiles/default/materialize").json()
    assert materialized["valid"] is False
    assert materialized["llm_profile_resolved"] is False
    assert "LLM profile 'default' not found" in materialized["errors"]
    # Only the launch's 422 detail names the ref in this field (#5871).
    assert "dangling_llm_profile_ref" not in materialized


def test_seed_does_not_clobber_existing_default_llm_profile(
    client, default_llm_profile_store
):
    """A pre-existing 'default' LLM profile is left untouched by the seed."""
    default_llm_profile_store.save("default", LLM(model="existing/model"))

    client.get("/api/agent-profiles")

    reloaded = default_llm_profile_store.load("default")
    assert reloaded.model == "existing/model"


def test_seed_does_not_clobber_differently_cased_default_llm_profile(
    client, default_llm_profile_store
):
    """A pre-existing differently-cased 'Default' LLM profile is never
    overwritten.

    Regression test: the existence check must resolve names the same way
    ``save()`` does (via the store's own path resolution), not via a
    case-sensitive ``list()`` membership check — on a case-insensitive
    filesystem (macOS/Windows) 'default' and 'Default' are the same path, so
    the naive check would miss the collision and ``save()`` would silently
    clobber the existing profile.
    """
    default_llm_profile_store.save("Default", LLM(model="existing/model"))

    client.get("/api/agent-profiles")

    reloaded = default_llm_profile_store.load("Default")
    assert reloaded.model == "existing/model"


def test_seed_llm_profile_limit_reached_does_not_500(client, default_llm_profile_store):
    """Hitting the LLM profile cap during backfill warns and continues
    instead of 500ing.

    Regression test: the backfill must catch the LLM store's own
    ``ProfileLimitExceeded`` (``openhands.sdk.llm.llm_profile_store``), not
    the identically-named exception from the agent-profile store
    (``openhands.sdk.profiles``) — catching the wrong class let the real one
    propagate as an unhandled 500.
    """
    for i in range(MAX_PROFILES):
        default_llm_profile_store.save(f"other-{i}", LLM(model="x"))

    response = client.get("/api/agent-profiles")

    assert response.status_code == 200
    seeded = response.json()["profiles"][0]
    assert seeded["llm_profile_ref"] == "default"
    assert "default.json" not in default_llm_profile_store.list()


def test_seed_backfills_when_active_profile_is_empty_string(
    client, default_llm_profile_store, temp_settings_dir
):
    """An empty-string (not ``None``) ``active_profile`` still triggers the
    backfill.

    Regression test: the trigger condition must be a falsy check, matching
    ``build_seed_profile``'s own ``active_llm_profile or SEED_PROFILE_NAME``
    fallback — an ``is None`` check would skip the backfill for ``""`` while
    ``build_seed_profile`` still falls back to the unresolvable literal
    ``"default"`` ref, reproducing the exact #3933 dangling ref. The HTTP
    PATCH payload's pattern validator blocks a client from setting `""`, but
    the stored ``PersistedSettings`` field has no such constraint, so a
    hand-edited or legacy settings.json can still contain it.

    The live LLM carries a custom ``base_url`` so it counts as real config and
    the backfill actually persists a profile (#4031 gates it on real config).
    """
    (temp_settings_dir / "settings.json").write_text(
        json.dumps(
            {
                "schema_version": 2,
                "agent_settings": {
                    "agent_kind": "openhands",
                    "llm": {"model": "gpt-5.5", "base_url": "https://proxy.example/v1"},
                },
                "conversation_settings": {},
                "active_profile": "",
                "active_agent_profile_id": None,
                "misc_settings": {},
            }
        )
    )

    body = client.get("/api/agent-profiles").json()
    assert body["profiles"][0]["llm_profile_ref"] == "default"
    assert "default.json" in default_llm_profile_store.list()

    materialized = client.post("/api/agent-profiles/default/materialize").json()
    assert materialized["valid"] is True


def test_seed_acp_does_not_backfill_llm_profile(client, default_llm_profile_store):
    """An ACP seed has no ``llm_profile_ref``, so no LLM profile is created."""
    client.patch(
        "/api/settings",
        json={"agent_settings_diff": {"agent_kind": "acp", "acp_server": "codex"}},
    )

    client.get("/api/agent-profiles")

    assert default_llm_profile_store.list() == []


@pytest.mark.parametrize(
    "llm, expected",
    [
        # Bare SDK defaults on a never-configured account -> not real config.
        (LLM(model="gpt-5.5"), False),
        (LLM(model="gpt-5.5", base_url=""), False),
        (LLM(model="gpt-5.5", base_url="   "), False),
        # A real API key.
        (LLM(model="gpt-5.5", api_key=SecretStr("sk-real")), True),
        # A blank API key does not count.
        (LLM(model="gpt-5.5", api_key=SecretStr("  ")), False),
        # A custom endpoint (proxy / self-hosted) counts.
        (LLM(model="gpt-5.5", base_url="https://proxy.example/v1"), True),
        # Subscription auth counts even without an api_key.
        (LLM(model="gpt-5.5", auth_type="subscription"), True),
    ],
)
def test_llm_has_real_config(llm, expected):
    """``_llm_has_real_config`` gates the seed so only real, pre-existing
    configuration is mirrored into a persisted 'default' LLM profile (#4031)."""
    assert router_module._llm_has_real_config(llm) is expected


def _ids(body: dict) -> dict[str, str]:
    return {p["name"]: p["id"] for p in body["profiles"]}


def test_without_an_active_profile_a_seeded_default_is_activated(client, store):
    store.save(OpenHandsAgentProfile(name="mine", llm_profile_ref="x"))

    body = client.get("/api/agent-profiles").json()

    assert set(_ids(body)) == {"mine", "default"}
    assert body["active_agent_profile_id"] == _ids(body)["default"]


def test_an_existing_default_is_activated_rather_than_reseeded(client, store):
    store.save(OpenHandsAgentProfile(name="default", llm_profile_ref="kept"))
    store.save(OpenHandsAgentProfile(name="mine", llm_profile_ref="x"))

    body = client.get("/api/agent-profiles").json()

    assert set(_ids(body)) == {"mine", "default"}
    assert body["active_agent_profile_id"] == _ids(body)["default"]
    assert store.load("default").llm_profile_ref == "kept"


def test_a_full_store_without_default_activates_an_existing_profile(
    client, store, monkeypatch
):
    monkeypatch.setattr(router_module, "MAX_AGENT_PROFILES", 2)
    store.save(OpenHandsAgentProfile(name="beta", llm_profile_ref="x"))
    store.save(OpenHandsAgentProfile(name="alpha", llm_profile_ref="x"))

    response = client.get("/api/agent-profiles")

    assert response.status_code == 200
    body = response.json()
    assert set(_ids(body)) == {"alpha", "beta"}
    assert body["active_agent_profile_id"] == _ids(body)["alpha"]


def test_a_corrupt_default_is_kept_and_another_profile_activated(
    client, store, temp_agent_profiles_dir
):
    corrupt = temp_agent_profiles_dir / "default.json"
    corrupt.write_text("{ not valid json")
    store.save(OpenHandsAgentProfile(name="mine", llm_profile_ref="x"))

    response = client.get("/api/agent-profiles")

    assert response.status_code == 200
    body = response.json()
    assert body["active_agent_profile_id"] == _ids(body)["mine"]
    assert corrupt.read_text() == "{ not valid json"


def test_a_corrupt_default_alone_leaves_no_profile_active(
    client, temp_agent_profiles_dir
):
    (temp_agent_profiles_dir / "default.json").write_text("{ not valid json")

    response = client.get("/api/agent-profiles")

    assert response.status_code == 200
    assert response.json() == {"profiles": [], "active_agent_profile_id": None}


def test_a_dangling_pointer_moves_to_a_seeded_default(client, store):
    # PATCH /api/settings refuses unknown ids (#5847), so activate a real
    # profile and then remove its file out of band.
    profile = OpenHandsAgentProfile(name="gone", llm_profile_ref="x")
    store.save(profile)
    stale = str(profile.id)
    assert client.post(f"/api/agent-profiles/{stale}/activate").status_code == 200
    (store.base_dir / "gone.json").unlink()

    body = client.get("/api/agent-profiles").json()

    assert set(_ids(body)) == {"default"}
    assert body["active_agent_profile_id"] == _ids(body)["default"]


def test_concurrent_first_list_seeds_once(client, store):
    """Concurrent first GETs seed exactly one profile; the pointer is consistent.

    The seed holds the store lock across check + save + pointer write, so the
    losing requests see a non-empty store and the active pointer always matches
    the single persisted profile id (never a dangling/overwritten id).
    """
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        codes = list(
            ex.map(lambda _: client.get("/api/agent-profiles").status_code, range(8))
        )

    assert all(code == 200 for code in codes)
    summaries = store.list_summaries()
    assert len(summaries) == 1  # seeded exactly once
    pointer = client.get("/api/settings").json()["active_agent_profile_id"]
    assert pointer == summaries[0]["id"]  # pointer resolves to the real profile


# ── CRUD ─────────────────────────────────────────────────────────────────────


def test_save_creates_new(client, store):
    response = client.post(
        "/api/agent-profiles/new-profile",
        json={"llm_profile_ref": "base-llm"},
    )

    assert response.status_code == 201
    assert "saved" in response.json()["message"].lower()
    loaded = store.load("new-profile")
    assert loaded.llm_profile_ref == "base-llm"


def test_save_overwrites_existing(client, store):
    store.save(OpenHandsAgentProfile(name="existing", llm_profile_ref="old"))

    response = client.post(
        "/api/agent-profiles/existing",
        json={"llm_profile_ref": "new"},
    )

    assert response.status_code == 201
    assert store.load("existing").llm_profile_ref == "new"


def test_overwrite_preserves_id_and_pointer(client, store):
    """Overwriting a profile keeps its id stable (and bumps revision).

    A create-style body that omits ``id``/``revision`` must not mint a fresh
    UUID — that would dangle the active pointer keyed on the old id.
    """
    store.save(OpenHandsAgentProfile(name="p", llm_profile_ref="base"))
    pid = client.get("/api/agent-profiles/p").json()["profile"]["id"]
    client.post(f"/api/agent-profiles/{pid}/activate")
    assert client.get("/api/settings").json()["active_agent_profile_id"] == pid

    response = client.post("/api/agent-profiles/p", json={"llm_profile_ref": "changed"})
    assert response.status_code == 201

    detail = client.get("/api/agent-profiles/p").json()["profile"]
    assert detail["id"] == pid  # stable id preserved
    assert detail["revision"] == 1  # monotonically bumped
    assert detail["llm_profile_ref"] == "changed"
    # The active pointer still resolves to the (same-id) profile.
    assert client.get("/api/settings").json()["active_agent_profile_id"] == pid


def test_save_under_case_variant_does_not_replace_profile(
    client, store, temp_agent_profiles_dir
):
    (temp_agent_profiles_dir / "probe.json").touch()
    case_insensitive = (temp_agent_profiles_dir / "PROBE.json").exists()
    (temp_agent_profiles_dir / "probe.json").unlink()
    if not case_insensitive:
        pytest.skip("needs a case-insensitive filesystem")
    store.save(OpenHandsAgentProfile(name="foo", llm_profile_ref="original"))
    before = client.get("/api/agent-profiles/foo").json()["profile"]

    response = client.post("/api/agent-profiles/Foo", json={"llm_profile_ref": "x"})

    assert response.status_code == 409
    assert client.get("/api/agent-profiles/foo").json()["profile"] == before


def test_create_mints_fresh_id_ignoring_client_id(client):
    """Creating a new name never reuses a client-supplied id (ids stay unique).

    Duplicate ids would make the id-keyed active pointer ambiguous — deleting
    one profile could clear the active selection while a namesake id lives on.
    """
    client.post("/api/agent-profiles/a", json={"llm_profile_ref": "x"})
    a_id = client.get("/api/agent-profiles/a").json()["profile"]["id"]

    # Try to create 'b' reusing a's id; the server must mint a fresh one.
    client.post("/api/agent-profiles/b", json={"llm_profile_ref": "y", "id": a_id})
    b_id = client.get("/api/agent-profiles/b").json()["profile"]["id"]
    assert b_id != a_id

    # Activate b, delete a: the pointer must survive (ids are distinct).
    client.post(f"/api/agent-profiles/{b_id}/activate")
    client.delete("/api/agent-profiles/a")
    assert client.get("/api/settings").json()["active_agent_profile_id"] == b_id


def test_concurrent_create_same_name_converges_on_one_id(client, store):
    """Concurrent creates of the same new name yield one profile with one id.

    The save path holds the store lock across read + id-mint + write, so the
    second writer sees the namesake and preserves its id instead of clobbering
    it with a fresh one (which would dangle an active pointer).
    """
    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
        codes = list(
            ex.map(
                lambda _: (
                    client.post(
                        "/api/agent-profiles/dup", json={"llm_profile_ref": "x"}
                    ).status_code
                ),
                range(8),
            )
        )

    assert all(code == 201 for code in codes)
    summaries = store.list_summaries()
    assert len(summaries) == 1
    assert len({s["id"] for s in summaries}) == 1


def test_save_path_name_is_authoritative(client, store):
    """The path name overrides any ``name`` in the body."""
    response = client.post(
        "/api/agent-profiles/path-name",
        json={"name": "body-name", "llm_profile_ref": "x"},
    )

    assert response.status_code == 201
    assert store.load("path-name").name == "path-name"
    with pytest.raises(FileNotFoundError):
        store.load("body-name")


def test_save_acp_profile(client, store):
    response = client.post(
        "/api/agent-profiles/acp-one",
        json={"agent_kind": "acp", "acp_server": "codex", "acp_model": "gpt-5.5"},
    )

    assert response.status_code == 201
    loaded = store.load("acp-one")
    assert loaded.agent_kind == "acp"
    assert loaded.acp_server == "codex"


def test_save_missing_required_ref_returns_422(client):
    """A missing required field is rejected and the field location is surfaced.

    ``detail`` mirrors FastAPI's request-validation shape: a list of error
    objects (here trimmed to loc/type to avoid leaking secret-bearing input).
    """
    response = client.post("/api/agent-profiles/bad", json={})
    assert response.status_code == 422
    detail = response.json()["detail"]
    # The discriminated union tags the location with the variant ("openhands").
    assert any("llm_profile_ref" in err["loc"] for err in detail)


def test_save_schemaless_body_with_stray_skills_key_rejected(client):
    """Reject a removed ``skills`` field from an unversioned request."""
    response = client.post(
        "/api/agent-profiles/legacy",
        json={
            "llm_profile_ref": "base",
            "skills": [{"name": "old", "content": "x"}],
        },
    )
    assert response.status_code == 422


def test_save_current_schema_version_rejects_stray_skills_key(client):
    """A body that claims the current schema version with a stray ``skills`` key
    is a genuine extra='forbid' violation (422)."""
    from openhands.sdk.profiles.agent_profile import AGENT_PROFILE_SCHEMA_VERSION

    response = client.post(
        "/api/agent-profiles/bad",
        json={
            "schema_version": AGENT_PROFILE_SCHEMA_VERSION,
            "llm_profile_ref": "base",
            "skills": [{"name": "old", "content": "x"}],
        },
    )
    assert response.status_code == 422


def test_save_extra_field_returns_422(client):
    """extra='forbid' rejects unknown fields."""
    response = client.post(
        "/api/agent-profiles/bad",
        json={"llm_profile_ref": "x", "bogus": 1},
    )
    assert response.status_code == 422


def test_save_invalid_name_returns_422(client):
    response = client.post(
        "/api/agent-profiles/.hidden",
        json={"llm_profile_ref": "x"},
    )
    assert response.status_code in (400, 404, 422)


def test_get_returns_profile(client, store):
    store.save(OpenHandsAgentProfile(name="p", llm_profile_ref="base"))

    response = client.get("/api/agent-profiles/p")

    assert response.status_code == 200
    body = response.json()
    assert body["name"] == "p"
    assert body["profile"]["llm_profile_ref"] == "base"
    assert body["profile"]["agent_kind"] == "openhands"


def test_get_not_found(client):
    response = client.get("/api/agent-profiles/nonexistent")
    assert response.status_code == 404
    assert "not found" in response.json()["detail"].lower()


def test_get_ignores_expose_secrets_header(client, store):
    """A profile is secret-free at rest (#4017); GET has no ``X-Expose-Secrets``
    behavior — unlike the LLM ``/api/profiles`` router, the header is simply
    ignored rather than changing the response."""
    store.save(OpenHandsAgentProfile(name="p", llm_profile_ref="base"))

    plain = client.get("/api/agent-profiles/p").json()
    encrypted = client.get(
        "/api/agent-profiles/p", headers={"X-Expose-Secrets": "encrypted"}
    ).json()
    assert plain == encrypted


def test_get_corrupted_returns_400(client, temp_agent_profiles_dir):
    (temp_agent_profiles_dir / "broken.json").write_text("{ not valid json")
    response = client.get("/api/agent-profiles/broken")
    assert response.status_code == 400


def test_delete_removes_existing(client, store):
    store.save(OpenHandsAgentProfile(name="to-delete", llm_profile_ref="x"))

    response = client.delete("/api/agent-profiles/to-delete")

    assert response.status_code == 200
    with pytest.raises(FileNotFoundError):
        store.load("to-delete")


def test_delete_idempotent(client):
    response = client.delete("/api/agent-profiles/nonexistent")
    assert response.status_code == 200


def test_json_suffix_name_keeps_identity_and_delete_moves_pointer(client, store):
    """A ``.json``-suffixed name is the bare name (#5873).

    The store strips ``.json`` from the file name, so ``x.json`` and ``x`` are
    the same profile: an overwrite keeps the id and bumps the revision, and
    deleting it while active moves the pointer off it (to ``default``).
    """
    assert (
        client.post(
            "/api/agent-profiles/suffixed.json", json={"llm_profile_ref": "a"}
        ).status_code
        == 201
    )
    first = client.get("/api/agent-profiles/suffixed.json").json()["profile"]
    assert first["name"] == "suffixed"
    assert first["revision"] == 0
    client.post(f"/api/agent-profiles/{first['id']}/activate")

    client.post("/api/agent-profiles/suffixed.json", json={"llm_profile_ref": "b"})
    second = client.get("/api/agent-profiles/suffixed").json()["profile"]
    assert second["id"] == first["id"]
    assert second["revision"] == 1
    assert second["llm_profile_ref"] == "b"
    assert [
        p["name"] for p in client.get("/api/agent-profiles").json()["profiles"]
    ] == ["suffixed"]

    assert client.delete("/api/agent-profiles/suffixed.json").status_code == 200
    default_id = client.get("/api/agent-profiles/default").json()["profile"]["id"]
    assert client.get("/api/settings").json()["active_agent_profile_id"] == default_id


def test_deleting_the_active_profile_activates_default(client, store):
    store.save(OpenHandsAgentProfile(name="active-one", llm_profile_ref="x"))
    profile_id = client.get("/api/agent-profiles/active-one").json()["profile"]["id"]
    client.post(f"/api/agent-profiles/{profile_id}/activate")
    assert client.get("/api/settings").json()["active_agent_profile_id"] == profile_id

    client.delete("/api/agent-profiles/active-one")

    default_id = client.get("/api/agent-profiles/default").json()["profile"]["id"]
    assert client.get("/api/settings").json()["active_agent_profile_id"] == default_id


def test_deleting_an_active_default_reseeds_it(client):
    seeded = client.get("/api/agent-profiles").json()
    old_id = seeded["active_agent_profile_id"]

    client.delete("/api/agent-profiles/default")

    body = client.get("/api/agent-profiles").json()
    assert set(_ids(body)) == {"default"}
    assert body["active_agent_profile_id"] == _ids(body)["default"] != old_id


def test_delete_active_acp_profile_resets_agent_settings(client, store):
    """Reproduces bug #5205: agent_settings.agent_kind stays 'acp' after deletion.

    This test demonstrates the bug where agent_settings contains stale ACP configuration
    after deleting the active ACP profile, then verifies the fix resets it properly.
    """
    # Save and activate an ACP profile
    store.save(
        ACPAgentProfile(name="codex-test", acp_server="codex", acp_model="gpt-5.5")
    )
    profile_id = client.get("/api/agent-profiles/codex-test").json()["profile"]["id"]
    client.post(f"/api/agent-profiles/{profile_id}/activate")

    # Verify the profile is active
    settings = client.get("/api/settings").json()
    assert settings["active_agent_profile_id"] == profile_id

    # Manually set agent_settings to ACP state to reproduce the bug scenario
    # In production, this state can occur from various paths (conversation creation,
    # manual PATCH /api/settings, etc.)
    response = client.patch(
        "/api/settings",
        json={
            "agent_settings_diff": {
                "agent_kind": "acp",
                "acp_server": "codex",
                "acp_model": "gpt-5.5",
            }
        },
    )
    assert response.status_code == 200

    # Verify agent_settings now has ACP configuration (bug state setup)
    settings_with_acp = client.get("/api/settings").json()
    assert settings_with_acp["agent_settings"]["agent_kind"] == "acp"
    assert settings_with_acp["agent_settings"]["acp_server"] == "codex"
    assert settings_with_acp["agent_settings"]["acp_model"] == "gpt-5.5"

    # Delete the ACP profile
    # BUG (before fix): agent_settings would remain unchanged with agent_kind="acp"
    # FIX (after): agent_settings is reset to default OpenHands
    response = client.delete("/api/agent-profiles/codex-test")
    assert response.status_code == 200

    # Verify the fix: agent_settings is reset to default (agent_kind="openhands")
    settings_after = client.get("/api/settings").json()
    assert settings_after["active_agent_profile_id"] not in (None, profile_id)
    assert settings_after["agent_settings"]["agent_kind"] == "openhands"
    # Verify ACP-specific fields are cleared
    assert settings_after["agent_settings"].get("acp_server") is None
    assert settings_after["agent_settings"].get("acp_model") is None


def test_delete_active_openhands_profile_does_not_reset_agent_settings(client, store):
    """Deleting an active OpenHands profile only clears pointer, not agent_settings."""
    # Save and activate an OpenHands profile
    store.save(OpenHandsAgentProfile(name="custom-oh", llm_profile_ref="x"))
    profile_id = client.get("/api/agent-profiles/custom-oh").json()["profile"]["id"]
    client.post(f"/api/agent-profiles/{profile_id}/activate")

    # Non-default state a blanket reset would destroy. ``agent_kind`` alone
    # cannot detect one, since a full reset also yields "openhands".
    assert (
        client.post(
            "/api/settings/mcp/github",
            json={"transport": "http", "url": "https://github.example/mcp"},
        ).status_code
        == 201
    )
    agent_settings_before = client.get("/api/settings").json()["agent_settings"]
    assert agent_settings_before["mcp_config"].keys() == {"github"}

    # Delete the OpenHands profile
    client.delete("/api/agent-profiles/custom-oh")

    # Verify pointer is cleared but agent_settings unchanged (still openhands)
    settings_after = client.get("/api/settings").json()
    assert settings_after["active_agent_profile_id"] not in (None, profile_id)
    assert settings_after["agent_settings"] == agent_settings_before


def test_delete_active_acp_profile_keeps_openhands_settings_intact(client, store):
    """An ACP profile is a pointer; it does not own ``agent_settings``.

    ``activate_agent_profile`` never writes ``agent_settings``, so deleting an
    ACP profile must not touch a healthy OpenHands configuration.
    """
    client.post(
        "/api/profiles/my-profile",
        json={
            "llm": {
                "model": "anthropic/claude-sonnet-4",
                "api_key": "sk-secret",
                "usage_id": "my-profile",
            },
            "include_secrets": True,
        },
    )
    client.post("/api/profiles/my-profile/activate")
    client.post(
        "/api/settings/mcp/github",
        json={"transport": "http", "url": "https://github.example/mcp"},
    )

    store.save(
        ACPAgentProfile(name="codex-test", acp_server="codex", acp_model="gpt-5.5")
    )
    profile_id = client.get("/api/agent-profiles/codex-test").json()["profile"]["id"]
    client.post(f"/api/agent-profiles/{profile_id}/activate")

    before = client.get("/api/settings").json()
    assert client.delete("/api/agent-profiles/codex-test").status_code == 200
    after = client.get("/api/settings").json()

    assert after["agent_settings"] == before["agent_settings"]
    assert after["agent_settings"]["llm"]["model"] == "anthropic/claude-sonnet-4"
    assert after["agent_settings"]["mcp_config"].keys() == {"github"}
    assert after["active_profile"] == "my-profile"


def test_delete_active_acp_profile_keeps_mcp_registry(client, store):
    """The reset clears ACP state but not the server-wide MCP registry.

    ``mcp_config`` is what every other profile resolves its ``mcp_server_refs``
    against, so dropping it would leave unrelated profiles dangling.
    """
    store.save(
        ACPAgentProfile(name="codex-test", acp_server="codex", acp_model="gpt-5.5")
    )
    profile_id = client.get("/api/agent-profiles/codex-test").json()["profile"]["id"]
    client.post(f"/api/agent-profiles/{profile_id}/activate")
    client.patch(
        "/api/settings",
        json={"agent_settings_diff": {"agent_kind": "acp", "acp_server": "codex"}},
    )
    assert (
        client.post(
            "/api/settings/mcp/github",
            json={"transport": "http", "url": "https://github.example/mcp"},
        ).status_code
        == 201
    )

    assert client.delete("/api/agent-profiles/codex-test").status_code == 200

    agent_settings = client.get("/api/settings").json()["agent_settings"]
    assert agent_settings["agent_kind"] == "openhands"
    assert agent_settings.get("acp_server") is None
    assert agent_settings["mcp_config"].keys() == {"github"}


def test_delete_active_acp_profile_keeps_server_wide_settings(client, store):
    store.save(ACPAgentProfile(name="codex-test", acp_server="codex"))
    profile_id = client.get("/api/agent-profiles/codex-test").json()["profile"]["id"]
    client.post(f"/api/agent-profiles/{profile_id}/activate")
    seeded = client.patch(
        "/api/settings",
        json={
            "agent_settings_diff": {
                "agent_kind": "acp",
                "acp_server": "codex",
                "agent_context": {"load_memory": True},
                "verification": {"critic_api_key": "critic-key"},
            }
        },
    )
    assert seeded.status_code == 200

    assert client.delete("/api/agent-profiles/codex-test").status_code == 200

    settings = client.get(
        "/api/settings", headers={"X-Expose-Secrets": "plaintext"}
    ).json()["agent_settings"]
    assert settings["agent_kind"] == "openhands"
    assert settings["agent_context"]["load_memory"] is True
    assert settings["verification"]["critic_api_key"] == "critic-key"


def test_openhands_profile_keeps_server_wide_settings_while_settings_are_acp(
    client, store
):
    seeded = client.patch(
        "/api/settings",
        json={
            "agent_settings_diff": {
                "agent_context": {"load_memory": True},
                "verification": {"critic_api_key": "critic-key"},
            }
        },
    )
    assert seeded.status_code == 200
    switched = client.patch(
        "/api/settings",
        json={"agent_settings_diff": {"agent_kind": "acp", "acp_server": "codex"}},
    )
    assert switched.status_code == 200
    client.post(
        "/api/profiles/qa-llm",
        json={"llm": {"model": "openai/qa", "api_key": "llm-key"}},
    )
    store.save(OpenHandsAgentProfile(name="qa-oh", llm_profile_ref="qa-llm"))

    resolved = client.post("/api/agent-profiles/qa-oh/materialize").json()[
        "resolved_settings"
    ]

    assert resolved["verification"]["critic_api_key"] == "**********"
    assert resolved["agent_context"]["load_memory"] is True


def test_delete_active_openhands_profile_clears_stale_acp_settings(client, store):
    """The reset keys off ``agent_settings``, not the deleted profile's kind."""
    store.save(OpenHandsAgentProfile(name="custom-oh", llm_profile_ref="x"))
    profile_id = client.get("/api/agent-profiles/custom-oh").json()["profile"]["id"]
    client.post(f"/api/agent-profiles/{profile_id}/activate")
    client.patch(
        "/api/settings",
        json={
            "agent_settings_diff": {
                "agent_kind": "acp",
                "acp_server": "codex",
                "acp_model": "gpt-5.5",
            }
        },
    )
    assert client.get("/api/settings").json()["agent_settings"]["agent_kind"] == "acp"

    assert client.delete("/api/agent-profiles/custom-oh").status_code == 200

    assert (
        client.get("/api/settings").json()["agent_settings"]["agent_kind"]
        == "openhands"
    )


def test_rename_success(client, store):
    store.save(OpenHandsAgentProfile(name="old-name", llm_profile_ref="x"))

    response = client.post(
        "/api/agent-profiles/old-name/rename",
        json={"new_name": "new-name"},
    )

    assert response.status_code == 200
    assert "renamed" in response.json()["message"].lower()
    with pytest.raises(FileNotFoundError):
        store.load("old-name")
    assert store.load("new-name").llm_profile_ref == "x"


def test_rename_not_found(client):
    response = client.post(
        "/api/agent-profiles/ghost/rename",
        json={"new_name": "new-name"},
    )
    assert response.status_code == 404


def test_rename_conflict(client, store):
    store.save(OpenHandsAgentProfile(name="source", llm_profile_ref="a"))
    store.save(OpenHandsAgentProfile(name="target", llm_profile_ref="b"))

    response = client.post(
        "/api/agent-profiles/source/rename",
        json={"new_name": "target"},
    )
    assert response.status_code == 409
    assert "already exists" in response.json()["detail"].lower()


def test_rename_invalid_new_name_returns_422(client, store):
    store.save(OpenHandsAgentProfile(name="valid", llm_profile_ref="x"))
    response = client.post(
        "/api/agent-profiles/valid/rename",
        json={"new_name": "../etc/passwd"},
    )
    assert response.status_code == 422


def test_rename_preserves_active_pointer(client, store):
    """The id-keyed active pointer survives a rename (id is stable)."""
    store.save(OpenHandsAgentProfile(name="before", llm_profile_ref="x"))
    profile_id = client.get("/api/agent-profiles/before").json()["profile"]["id"]
    client.post(f"/api/agent-profiles/{profile_id}/activate")

    client.post("/api/agent-profiles/before/rename", json={"new_name": "after"})

    # Same id, still active.
    assert client.get("/api/settings").json()["active_agent_profile_id"] == profile_id
    assert client.get("/api/agent-profiles/after").json()["profile"]["id"] == profile_id


# ── Activate (pointer only, by id) ──────────────────────────────────────────


def test_activate_sets_pointer_without_mutating_agent_settings(client, store):
    store.save(OpenHandsAgentProfile(name="p", llm_profile_ref="x"))
    # Persist settings once first so the snapshot is already round-tripped
    # (the default un-persisted vs persisted form differs harmlessly).
    client.patch(
        "/api/settings",
        json={"agent_settings_diff": {"llm": {"model": "gpt-4o"}}},
    )
    before = client.get("/api/settings").json()["agent_settings"]
    profile_id = client.get("/api/agent-profiles/p").json()["profile"]["id"]

    response = client.post(f"/api/agent-profiles/{profile_id}/activate")

    assert response.status_code == 200
    assert response.json()["agent_settings_applied"] is False
    after = client.get("/api/settings").json()
    assert after["active_agent_profile_id"] == profile_id
    # agent_settings is untouched — the creation-time-only contract.
    assert after["agent_settings"] == before


def test_activate_unknown_id_returns_404(client, store):
    store.save(OpenHandsAgentProfile(name="p", llm_profile_ref="x"))
    unknown = "00000000-dead-beef-0000-000000000000"
    response = client.post(f"/api/agent-profiles/{unknown}/activate")
    assert response.status_code == 404


def test_activate_settings_corruption_returns_500(client, store, monkeypatch):
    """A corrupted/mis-keyed settings file is a server-side failure (500)."""
    from openhands.agent_server.persistence.store import FileSettingsStore

    store.save(OpenHandsAgentProfile(name="p", llm_profile_ref="x"))
    profile_id = client.get("/api/agent-profiles/p").json()["profile"]["id"]

    def boom(self, *args, **kwargs):
        raise RuntimeError("settings file corrupted")

    monkeypatch.setattr(FileSettingsStore, "update", boom)
    response = client.post(f"/api/agent-profiles/{profile_id}/activate")
    assert response.status_code == 500


# ── Seed fidelity (migration preserves the user's launch config) ────────────


def test_seed_preserves_openhands_fields(client):
    """The OpenHands seed carries the overlapping launch fields, not just refs."""
    client.patch(
        "/api/settings",
        json={
            "agent_settings_diff": {
                "tools": [{"name": "terminal"}, {"name": "task_tool_set"}],
                "tool_concurrency_limit": 3,
                "agent_context": {"system_message_suffix": "be terse"},
                "verification": {
                    "critic_enabled": True,
                    "critic_model_name": "x-critic",
                },
            }
        },
    )
    client.get("/api/agent-profiles")  # triggers the seed

    prof = client.get("/api/agent-profiles/default").json()["profile"]
    assert [tool["name"] for tool in prof["tools"]] == ["terminal", "task_tool_set"]
    assert "enable_sub_agents" not in prof
    assert "enable_switch_llm_tool" not in prof
    assert prof["tool_concurrency_limit"] == 3
    assert prof["system_message_suffix"] == "be terse"
    # The seed disables nothing — the default profile launches with all
    # discovered skills (deny-list model).
    assert prof["disabled_skills"] == []
    assert prof["verification"]["critic_enabled"] is True
    assert prof["verification"]["critic_model_name"] == "x-critic"
    # The profile verification is secret-free — no critic_api_key projected.
    assert "critic_api_key" not in prof["verification"]


def test_seed_disables_nothing_even_with_inline_global_skills(client):
    """The seed never freezes the global's skills by name — it sets an empty
    deny-list, so the migrated default profile launches with all discovered
    skills. Freezing by name was the #4017 launch-break (an inline global skill
    absent from the launch catalog would dangle)."""
    client.patch(
        "/api/settings",
        json={
            "agent_settings_diff": {
                "agent_context": {
                    "skills": [
                        {"name": "alpha", "content": "x"},
                        {"name": "beta", "content": "y"},
                    ]
                }
            }
        },
    )
    client.get("/api/agent-profiles")  # triggers the seed

    prof = client.get("/api/agent-profiles/default").json()["profile"]
    assert prof["disabled_skills"] == []


def test_seed_preserves_acp_fields(client):
    """The ACP seed carries acp_server/model/args, not just the kind."""
    client.patch(
        "/api/settings",
        json={
            "agent_settings_diff": {
                "agent_kind": "acp",
                "acp_server": "codex",
                "acp_model": "gpt-5.5",
                "acp_args": ["--foo", "--bar"],
            }
        },
    )
    client.get("/api/agent-profiles")  # triggers the seed

    prof = client.get("/api/agent-profiles/default").json()["profile"]
    assert prof["agent_kind"] == "acp"
    assert prof["acp_server"] == "codex"
    assert prof["acp_model"] == "gpt-5.5"
    assert prof["acp_args"] == ["--foo", "--bar"]
    # ACP profiles carry no skill-selection field at all.
    assert "skill_refs" not in prof
    assert "disabled_skills" not in prof


# ── Store errors → HTTP ─────────────────────────────────────────────────────


def test_list_timeout_returns_503(client, monkeypatch):
    def boom(self, timeout=0):
        raise LockTimeout("Profile store is busy. Please retry.", message="locked")

    monkeypatch.setattr(AgentProfileStore, "lock", boom)
    response = client.get("/api/agent-profiles")
    assert response.status_code == 503


def test_save_timeout_returns_503(client, monkeypatch):
    def boom(self, profile, *, max_profiles=None):
        raise LockTimeout("Profile store is busy. Please retry.", message="locked")

    monkeypatch.setattr(AgentProfileStore, "save", boom)
    response = client.post("/api/agent-profiles/x", json={"llm_profile_ref": "y"})
    assert response.status_code == 503


def test_save_at_limit_returns_409(client, store, monkeypatch):
    monkeypatch.setattr(router_module, "MAX_AGENT_PROFILES", 1)
    store.save(OpenHandsAgentProfile(name="first", llm_profile_ref="x"))

    response = client.post("/api/agent-profiles/second", json={"llm_profile_ref": "y"})
    assert response.status_code == 409
    assert "limit" in response.json()["detail"].lower()


# ── Materialize (resolve dry-run) ────────────────────────────────────────────


@pytest.fixture
def temp_llm_profiles_dir(temp_settings_dir):
    """Where the server's stores keep LLM profiles."""
    llm_dir = temp_settings_dir / "profiles"
    llm_dir.mkdir(exist_ok=True)
    return llm_dir


@pytest.fixture
def client_with_llm_store(
    temp_agent_profiles_dir, temp_settings_dir, temp_llm_profiles_dir
):
    """Test client with isolated agent-profile/settings/llm-profile dirs, no cipher."""
    config = Config(static_files_path=None, session_api_keys=[], secret_key=None)
    return TestClient(create_app(config))


@pytest.fixture
def llm_store(temp_llm_profiles_dir):
    return LLMProfileStore(base_dir=temp_llm_profiles_dir)


def test_materialize_valid_openhands_profile(client_with_llm_store, store, llm_store):
    """Valid OpenHands profile with a resolved LLM returns 200 + valid=True."""
    llm_store.save("base-llm", LLM(model="gpt-4o"), include_secrets=True)
    store.save(OpenHandsAgentProfile(name="p", llm_profile_ref="base-llm"))

    response = client_with_llm_store.post("/api/agent-profiles/p/materialize")

    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is True
    assert body["agent_kind"] == "openhands"
    assert body["llm_profile_ref"] == "base-llm"
    assert body["llm_profile_resolved"] is True
    assert body["errors"] == []
    assert body["resolved_settings"] is not None
    assert body["dangling_mcp_server_refs"] == []


def test_materialize_rejects_an_unwrapped_draft(client_with_llm_store, store):
    store.save(OpenHandsAgentProfile(name="p", llm_profile_ref="base-llm"))

    response = client_with_llm_store.post(
        "/api/agent-profiles/p/materialize",
        json={"llm_profile_ref": "other", "tools": []},
    )

    assert response.status_code == 422


def test_materialize_valid_acp_profile(client_with_llm_store, store):
    """Valid ACP profile returns 200 + valid=True (no LLM ref needed)."""
    store.save(ACPAgentProfile(name="acp-p", acp_server="codex", acp_model="gpt-5.5"))

    response = client_with_llm_store.post("/api/agent-profiles/acp-p/materialize")

    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is True
    assert body["agent_kind"] == "acp"
    assert body["errors"] == []
    assert body["resolved_settings"] is not None


def test_materialize_dangling_llm_ref(client_with_llm_store, store):
    """A profile referencing a missing LLM profile returns 200, valid=False."""
    store.save(OpenHandsAgentProfile(name="p", llm_profile_ref="nonexistent"))

    response = client_with_llm_store.post("/api/agent-profiles/p/materialize")

    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is False
    assert body["llm_profile_ref"] == "nonexistent"
    assert body["llm_profile_resolved"] is False
    assert body["resolved_settings"] is None
    assert any("nonexistent" in e for e in body["errors"])


def test_materialize_dangling_mcp_ref(client_with_llm_store, store, llm_store):
    """A profile with a missing MCP server ref returns 200, valid=False."""
    llm_store.save("base-llm", LLM(model="gpt-4o"), include_secrets=True)
    store.save(
        OpenHandsAgentProfile(
            name="p",
            llm_profile_ref="base-llm",
            mcp_server_refs=["missing-server"],
        )
    )

    response = client_with_llm_store.post("/api/agent-profiles/p/materialize")

    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is False
    assert body["dangling_mcp_server_refs"] == ["missing-server"]
    assert body["resolved_settings"] is None


def test_materialize_reports_disabled_and_resolved_skills(
    client_with_llm_store, store, llm_store
):
    """The materialize dry-run reports the deny-list and the resolved set
    (catalog minus disabled). A disabled name absent from the catalog is a no-op
    and does NOT invalidate the profile — the deny-list can't dangle (#4017)."""
    from openhands.sdk.skills import Skill

    llm_store.save("base-llm", LLM(model="gpt-4o"), include_secrets=True)
    store.save(
        OpenHandsAgentProfile(
            name="p",
            llm_profile_ref="base-llm",
            disabled_skills=["beta", "not-in-catalog"],
        )
    )

    with patch(
        "openhands.agent_server.launch.discover_profile_skills",
        return_value=[
            Skill(name="alpha", content="x"),
            Skill(name="beta", content="y"),
        ],
    ):
        response = client_with_llm_store.post("/api/agent-profiles/p/materialize")

    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is True
    assert body["disabled_skills"] == ["beta", "not-in-catalog"]
    assert body["resolved_skills"] == ["alpha"]
    assert body["resolved_settings"] is not None


_BROWSER_PROBE = "openhands.agent_server.launch.is_tool_usable"
_DISCOVER = "openhands.agent_server.launch.discover_profile_skills"


def test_materialize_reports_the_tools_a_launch_would_build(
    client_with_llm_store, store, llm_store
):
    llm_store.save("base-llm", LLM(model="gpt-4o"), include_secrets=True)
    store.save(OpenHandsAgentProfile(name="p", llm_profile_ref="base-llm"))

    with (
        patch(_BROWSER_PROBE, return_value=True),
        patch(_DISCOVER, return_value=[]),
    ):
        body = client_with_llm_store.post("/api/agent-profiles/p/materialize").json()

    assert [t["name"] for t in body["resolved_settings"]["tools"]] == [
        "terminal",
        "file_editor",
        "task_tracker",
        "browser_tool_set",
        "switch_llm",
    ]


def test_materialize_evaluates_a_draft_without_saving_it(
    client_with_llm_store, store, llm_store
):
    llm_store.save("base-llm", LLM(model="gpt-4o"), include_secrets=True)
    draft = {
        "name": "ignored",
        "agent_kind": "openhands",
        "llm_profile_ref": "base-llm",
        "tools": [{"name": "glob"}],
    }

    with (
        patch(_BROWSER_PROBE, return_value=True),
        patch(_DISCOVER, return_value=[]),
    ):
        response = client_with_llm_store.post(
            "/api/agent-profiles/draft/materialize", json={"profile": draft}
        )

    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is True
    assert [t["name"] for t in body["resolved_settings"]["tools"]] == ["glob"]
    assert store.list() == []


def test_materialize_draft_takes_precedence_over_the_stored_profile(
    client_with_llm_store, store, llm_store
):
    llm_store.save("base-llm", LLM(model="gpt-4o"), include_secrets=True)
    store.save(OpenHandsAgentProfile(name="p", llm_profile_ref="base-llm"))

    with (
        patch(_DISCOVER, return_value=[]),
        patch(_BROWSER_PROBE, return_value=False),
    ):
        drafted = client_with_llm_store.post(
            "/api/agent-profiles/p/materialize",
            json={"profile": {"name": "p", "llm_profile_ref": "base-llm", "tools": []}},
        ).json()
        stored = client_with_llm_store.post(
            "/api/agent-profiles/p/materialize", json={}
        ).json()

    assert drafted["resolved_settings"]["tools"] == []
    assert [t["name"] for t in stored["resolved_settings"]["tools"]] == [
        "terminal",
        "file_editor",
        "task_tracker",
        "switch_llm",
    ]


def test_materialize_invalid_draft_returns_422(client_with_llm_store):
    response = client_with_llm_store.post(
        "/api/agent-profiles/p/materialize",
        json={
            "profile": {
                "name": "p",
                "llm_profile_ref": "base-llm",
                "tools": "terminal",
            }
        },
    )

    assert response.status_code == 422


def test_materialize_unknown_name_returns_404(client_with_llm_store):
    """Materializing an unknown profile name returns 404."""
    response = client_with_llm_store.post("/api/agent-profiles/ghost/materialize")

    assert response.status_code == 404
    assert "not found" in response.json()["detail"].lower()


def test_materialize_no_raw_secrets_in_resolved_settings(
    client_with_llm_store, store, llm_store
):
    """resolved_settings must not contain raw API key values."""
    raw_key = "sk-secret-key-should-not-appear"

    llm_store.save(
        "base-llm",
        LLM(model="gpt-4o", api_key=SecretStr(raw_key)),
        include_secrets=True,
    )
    store.save(OpenHandsAgentProfile(name="p", llm_profile_ref="base-llm"))

    response = client_with_llm_store.post("/api/agent-profiles/p/materialize")

    assert response.status_code == 200
    body = response.json()
    assert body["valid"] is True
    assert raw_key not in response.text


def test_materialize_migrates_an_old_draft_like_save(
    client_with_llm_store, store, llm_store
):
    llm_store.save("base-llm", LLM(model="gpt-4o"), include_secrets=True)
    draft = {
        "schema_version": 2,
        "agent_kind": "openhands",
        "llm_profile_ref": "base-llm",
        "enable_sub_agents": True,
    }

    with (
        patch(_BROWSER_PROBE, return_value=False),
        patch(_DISCOVER, return_value=[]),
    ):
        previewed = client_with_llm_store.post(
            "/api/agent-profiles/p/materialize", json={"profile": draft}
        )
        saved = client_with_llm_store.post("/api/agent-profiles/p", json=draft)

    assert previewed.status_code == 200
    assert saved.status_code == 201
    tools = [t["name"] for t in previewed.json()["resolved_settings"]["tools"]]
    assert "task_tool_set" in tools


def test_materialize_rejects_a_draft_newer_than_save_accepts(client_with_llm_store):
    draft = {
        "name": "p",
        "schema_version": 99,
        "agent_kind": "openhands",
        "llm_profile_ref": "x",
    }

    previewed = client_with_llm_store.post(
        "/api/agent-profiles/p/materialize", json={"profile": draft}
    )
    saved = client_with_llm_store.post("/api/agent-profiles/p", json=draft)

    assert previewed.status_code == 422
    assert saved.status_code == 422


def test_save_migrates_a_v2_profile_carrying_retired_switches(client):
    response = client.post(
        "/api/agent-profiles/v2-profile",
        json={
            "schema_version": 2,
            "agent_kind": "openhands",
            "llm_profile_ref": "default",
            "enable_sub_agents": False,
            "enable_switch_llm_tool": True,
        },
    )

    assert response.status_code == 201
    prof = client.get("/api/agent-profiles/v2-profile").json()["profile"]
    assert prof["tools"] is None
    assert "enable_sub_agents" not in prof
    assert "enable_switch_llm_tool" not in prof


def test_save_rejects_removed_tool_switches(client):
    response = client.post(
        "/api/agent-profiles/p",
        json={"llm_profile_ref": "default", "enable_switch_llm_tool": False},
    )

    assert response.status_code == 422


def test_save_rejects_params_on_a_parameterless_builtin(client):
    response = client.post(
        "/api/agent-profiles/p",
        json={
            "llm_profile_ref": "default",
            "tools": [{"name": "switch_llm", "params": {"a": 1}}],
        },
    )

    assert response.status_code == 422


def _tool_names(client, name: str) -> list[str]:
    prof = client.get(f"/api/agent-profiles/{name}").json()["profile"]
    return [tool["name"] for tool in prof["tools"] or []]


def test_saving_a_copy_under_a_new_name_keeps_its_tools(client):
    client.post("/api/agent-profiles/p", json={"llm_profile_ref": "default"})
    stored = client.get("/api/agent-profiles/p").json()["profile"]

    client.post(
        "/api/agent-profiles/copy",
        json={**stored, "tools": [{"name": "terminal"}, {"name": "glob"}]},
    )

    assert _tool_names(client, "copy") == ["terminal", "glob"]


def test_new_client_spreading_stale_switches_keeps_its_tools_edit(client):
    client.post(
        "/api/agent-profiles/p",
        json={
            "llm_profile_ref": "default",
            "tools": [{"name": "terminal"}, {"name": "switch_llm"}],
        },
    )
    stored = client.get("/api/agent-profiles/p").json()["profile"]

    client.post(
        "/api/agent-profiles/p",
        json={**stored, "tools": [{"name": "terminal"}, {"name": "task_tool_set"}]},
    )

    assert _tool_names(client, "p") == ["terminal", "task_tool_set"]


@pytest.mark.parametrize(
    ("tools", "valid"),
    [([{"name": "terminal"}], True), ([{"name": "not_a_registered_tool"}], False)],
)
def test_materialize_is_invalid_when_a_selected_tool_cannot_run(
    client_with_llm_store, llm_store, tools, valid
):
    llm_store.save("base-llm", LLM(model="gpt-4o"), include_secrets=True)
    draft = {"agent_kind": "openhands", "llm_profile_ref": "base-llm", "tools": tools}

    with patch(_DISCOVER, return_value=[]):
        response = client_with_llm_store.post(
            "/api/agent-profiles/p/materialize", json={"profile": draft}
        )

    assert response.status_code == 200
    assert response.json()["valid"] is valid


def test_save_agent_profile_openapi_exposes_typed_discriminated_union(client):
    """POST /api/agent-profiles/{name} publishes the typed AgentProfile union
    (not an opaque additionalProperties: true object) while keeping the
    runtime 422 error shape unchanged.
    """
    schema = client.app.openapi()
    post_op = schema["paths"]["/api/agent-profiles/{name}"]["post"]
    req_schema = post_op["requestBody"]["content"]["application/json"]["schema"]

    assert req_schema.get("additionalProperties") is not True
    one_of = req_schema.get("oneOf")
    assert one_of is not None and len(one_of) == 2

    components = schema["components"]["schemas"]
    variants = {
        components[entry["$ref"].rsplit("/", 1)[-1]]["properties"]["agent_kind"][
            "const"
        ]: components[entry["$ref"].rsplit("/", 1)[-1]]
        for entry in one_of
    }
    assert set(variants) == {"openhands", "acp"}

    oh_schema = variants["openhands"]
    acp_schema = variants["acp"]

    assert "llm_profile_ref" in oh_schema.get("required", [])
    assert "llm_profile_ref" not in acp_schema.get("properties", {})
    assert oh_schema.get("additionalProperties") is False
    assert acp_schema.get("additionalProperties") is False

    # Runtime validation still preserves the variant-prefixed 422 error detail
    # and allows omitting `name` (the path parameter is authoritative).
    invalid = client.post(
        "/api/agent-profiles/x",
        json={
            "agent_kind": "openhands",
            "llm_profile_ref": "Default",
            "scope": "personal",
        },
    )
    assert invalid.status_code == 422
    assert invalid.json()["detail"][0]["loc"] == ["openhands", "scope"]
    assert invalid.json()["detail"][0]["type"] == "extra_forbidden"

    valid = client.post(
        "/api/agent-profiles/x",
        json={"agent_kind": "openhands", "llm_profile_ref": "Default"},
    )
    assert valid.status_code == 201
