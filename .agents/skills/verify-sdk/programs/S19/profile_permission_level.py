"""Sandbox permission level on agent profiles.

Usage: profile_permission_level.py

`sandbox_permission_level` on both profile variants, beside `sandbox`: an
older payload without it, a round trip through `validate_agent_profile` and
`AgentProfileStore` with no sandbox spec, the empty string refused, and
`resolve()` giving the same settings with and without it. No model call is
made.
"""

from pydantic import SecretStr, ValidationError
from sdk_verify import emit

from openhands.sdk import LLM
from openhands.sdk.launch import LaunchStores, resolve
from openhands.sdk.llm.llm_profile_store import LLMProfileStore
from openhands.sdk.profiles import (
    AgentProfileStore,
    OpenHandsAgentProfile,
    validate_agent_profile,
)


LEVEL = "qa-s19-workspace-write"
out: dict = {"ok": True}

old = validate_agent_profile(
    {"schema_version": 4, "name": "old", "llm_profile_ref": "fast"}
)
out["old_payload_level"] = old.sandbox_permission_level
out["old_payload_sandbox"] = old.sandbox

variants = {}
for kind in ("openhands", "acp"):
    payload: dict = {
        "agent_kind": kind,
        "name": f"qa-{kind}",
        "sandbox_permission_level": LEVEL,
    }
    if kind == "openhands":
        payload["llm_profile_ref"] = "fast"
    else:
        payload["acp_server"] = "codex"
    profile = validate_agent_profile(payload)
    dumped = profile.model_dump(mode="json")
    variants[kind] = {
        "type": type(profile).__name__,
        "level": profile.sandbox_permission_level,
        "sandbox": profile.sandbox,
        "dumped_level": dumped.get("sandbox_permission_level"),
        "round_trip": validate_agent_profile(dumped) == profile,
    }
out["variants"] = variants

refused = {}
for label, value in {"empty": "", "number": 5}.items():
    try:
        validate_agent_profile(
            {
                "name": "bad",
                "llm_profile_ref": "fast",
                "sandbox_permission_level": value,
            }
        )
        refused[label] = "accepted"
    except ValidationError as exc:
        refused[label] = exc.errors()[0]["type"]
out["refused"] = refused

agents = AgentProfileStore()
agents.save(
    OpenHandsAgentProfile(
        name="qa-perm", llm_profile_ref="fast", sandbox_permission_level=LEVEL
    )
)
loaded = agents.load("qa-perm")
out["store"] = {
    "level": loaded.sandbox_permission_level,
    "sandbox": loaded.sandbox,
    "on_disk": (agents.base_dir / "qa-perm.json").read_text().count(LEVEL),
}

llms = LLMProfileStore()
llms.save(
    "fast",
    LLM(model="openai/fast-model", api_key=SecretStr("sk-fast"), usage_id="agent"),
    include_secrets=True,
)
stores = LaunchStores(llm_profiles=llms, mcp_config={}, skills=lambda: [])


def resolved_dump(profile: OpenHandsAgentProfile) -> dict:
    settings = resolve(profile, stores).settings.model_dump(mode="json")
    settings["agent_context"].pop("current_datetime", None)
    return settings


plain = resolved_dump(OpenHandsAgentProfile(name="plain", llm_profile_ref="fast"))
with_level = resolved_dump(
    OpenHandsAgentProfile(
        name="plain", llm_profile_ref="fast", sandbox_permission_level=LEVEL
    )
)
out["resolve"] = {
    "same_settings": plain == with_level,
    "settings_mention_level": LEVEL in str(with_level),
}
emit(out)
