"""An agent profile that may use several saved LLM profiles.

Usage: profile_llm_routes.py

Saves LLM profiles `fast`, `smart` and `cheap` in the run's store
(OH_PERSISTENCE_DIR), then resolves `OpenHandsAgentProfile`s with
`available_llm_profile_refs` (a list, `"all"`, unset, or naming a missing
profile) through `openhands.sdk.launch.resolve`, with and without
`selected_llm_profile_ref`. Reports the LLM each launch gets (a `RouterLLM`
with its routes and manual selection, or a plain `LLM`), the errors, the
`preview_launch` verdict, the reference guards (`find_referrers`,
`delete_llm_profile`, `rename_llm_profile`) on a saved profile, and a scripted
turn through the launched router, whose routes are swapped for scripted
models named like them. No model call is made.
"""

from pydantic import SecretStr
from sdk_verify import emit, make_llm, run_paths

from openhands.sdk import LLM, Conversation
from openhands.sdk.conversation.response_utils import get_agent_final_response
from openhands.sdk.launch import (
    LaunchRuntime,
    LaunchStores,
    UnresolvedProfileReferences,
    finalize,
    preview_launch,
    resolve,
)
from openhands.sdk.llm.llm_profile_store import LLMProfileStore
from openhands.sdk.llm.router import RouterLLM
from openhands.sdk.profiles import (
    AgentProfileStore,
    OpenHandsAgentProfile,
    ProfileReferenced,
    delete_llm_profile,
    find_referrers,
    rename_llm_profile,
)


out: dict = {"ok": True}
llms = LLMProfileStore()
for name in ("fast", "smart", "cheap"):
    llms.save(
        name,
        LLM(
            model=f"openai/{name}-model",
            api_key=SecretStr(f"sk-{name}"),
            usage_id="agent",
        ),
        include_secrets=True,
    )


def names() -> list[str]:
    return [n.removesuffix(".json") for n in llms.list()]


stores = LaunchStores(llm_profiles=llms, mcp_config={}, skills=lambda: [])
stores_with_names = LaunchStores(
    llm_profiles=llms, mcp_config={}, skills=lambda: [], llm_profile_names=names
)


def attempt(fn):
    try:
        return fn(), None
    except Exception as exc:  # noqa: BLE001 - reported, not judged here
        return None, f"{type(exc).__name__}: {exc}"[:300]


def describe(llm):
    if isinstance(llm, RouterLLM):
        return {
            "type": "RouterLLM",
            "routes": sorted(llm.llms_for_routing),
            "route_models": {
                k: v.model for k, v in sorted(llm.llms_for_routing.items())
            },
            "routes_stream": sorted(
                k for k, v in llm.llms_for_routing.items() if v.stream
            ),
            "routes_with_key": sorted(
                k for k, v in llm.llms_for_routing.items() if v.api_key is not None
            ),
            "mode": llm.selection.mode,
            "manual_route": llm.selection.manual_route_name,
        }
    return {"type": type(llm).__name__, "model": llm.model}


def launch(profile, store=stores, **kwargs):
    resolved, err = attempt(lambda: resolve(profile, store, **kwargs))
    return (describe(resolved.settings.llm) if resolved else {"error": err}), resolved


scoped = OpenHandsAgentProfile(
    name="router", llm_profile_ref="fast", available_llm_profile_refs=["smart"]
)
out["normalized_refs"] = scoped.available_llm_profile_refs
out["default"], resolved = launch(scoped)
out["selected_smart"], _ = launch(scoped, selected_llm_profile_ref="smart")
out["selected_cheap"], _ = launch(scoped, selected_llm_profile_ref="cheap")
out["selected_disagree"], _ = launch(
    scoped, selected_llm_profile_ref="smart", llm_profile_ref="fast"
)
single = OpenHandsAgentProfile(name="single", llm_profile_ref="fast")
out["single_refs"] = single.available_llm_profile_refs
out["single"], _ = launch(single)
everything = OpenHandsAgentProfile(
    name="everything", llm_profile_ref="smart", available_llm_profile_refs="all"
)
out["all"], _ = launch(everything, stores_with_names)
out["all_without_names"], _ = launch(everything)
dangling = OpenHandsAgentProfile(
    name="dangling",
    llm_profile_ref="fast",
    available_llm_profile_refs=["ghost", "smart"],
)
try:
    resolve(dangling, stores)
    out["dangling"] = None
except UnresolvedProfileReferences as exc:
    out["dangling"] = {
        "type": type(exc).__name__,
        "llm_profile_refs": exc.llm_profile_refs,
    }
preview = preview_launch(dangling, stores, LaunchRuntime())
out["dangling_preview"] = {
    "valid": preview.valid,
    "dangling_llm_profile_refs": preview.dangling_llm_profile_refs,
}

# The reference guards cover every listed profile, not only the default.
agents = AgentProfileStore()
agents.save(scoped)
out["referrers_of_smart"] = sorted(find_referrers(agents, "smart"))
_, out["delete_smart_error"] = attempt(
    lambda: delete_llm_profile(agents, llms, "smart")
)
out["delete_smart_refused"] = (out["delete_smart_error"] or "").startswith(
    ProfileReferenced.__name__
)
_, out["rename_error"] = attempt(
    lambda: rename_llm_profile(agents, llms, "smart", "brainy")
)
reloaded = agents.load("router")
out["after_rename"] = {
    "llm_profile_ref": reloaded.llm_profile_ref,
    "available_llm_profile_refs": reloaded.available_llm_profile_refs,
}

# Launch the router and run one scripted turn on its selected route.
if resolved is not None:
    launched = finalize(resolved, LaunchRuntime()).agent
    router = launched.llm
    scripted = router.model_copy(
        update={
            "llms_for_routing": {
                name: make_llm(
                    [{"finish": f"answered by {name}"}], usage_id=f"route-{name}"
                )
                for name in router.llms_for_routing
            }
        }
    )
    conv = Conversation(
        # The launched tools are not the point here; a bare agent runs the turn.
        agent=launched.model_copy(update={"llm": scripted, "tools": []}),
        workspace=str(run_paths()["workspace"]),
        visualizer=None,
    )
    conv.send_message("hi")
    conv.run()
    status = conv.state.execution_status.value
    final = get_agent_final_response(conv.state.events)
    out["launched"] = {
        "agent_llm_type": type(router).__name__,
        "status": status,
        "final": final,
        "last_route_name": scripted.status().last_route_name,
    }
    conv.close()
emit(out)
