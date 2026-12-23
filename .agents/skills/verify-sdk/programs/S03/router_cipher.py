"""A cipher-backed conversation whose agent LLM is a `MultimodalRouter`: the
route api keys on disk, after a reopen from disk alone, and in the request the
reopened conversation sends; plus the same round trip through
`Agent.model_validate(..., context=cipher_context(cipher))` and a plain-LLM
control. Each route is a real `LLM` answering from its own local endpoint
(`S02/fake_provider.py`), so the program sees the Authorization header each
route sends. Keys are never printed: the result holds booleans and lengths.

Usage: router_cipher.py
"""

import json

from pydantic import SecretStr
from S02.fake_provider import FakeProvider
from sdk_verify import emit, run_paths

from openhands.sdk import LLM, Agent
from openhands.sdk.conversation import LocalConversation
from openhands.sdk.llm.router import MultimodalRouter
from openhands.sdk.utils.cipher import Cipher
from openhands.sdk.utils.pydantic_secrets import cipher_context


paths = run_paths()
WORKSPACE = str(paths["workspace"])
BASE = paths["run"] / "router-cipher"
KEYS = {"primary": "sk-route-primary-0001", "secondary": "sk-route-secondary-00002"}
cipher = Cipher("verify-router-cipher-key")
ctx = cipher_context(cipher)
out: dict = {"ok": True}


def route_llm(name: str, url: str) -> LLM:
    return LLM(
        model="openai/gpt-4o-mini" if name == "primary" else "openai/gpt-4.1-mini",
        base_url=url,
        api_key=SecretStr(KEYS[name]),
        usage_id=f"router-{name}",
        num_retries=1,
        retry_min_wait=0,
        retry_max_wait=0,
    )


def key_view(llm: LLM | None, plain: str) -> dict:
    """How an in-memory LLM's key compares to the plaintext (no values)."""
    value = llm.api_key.get_secret_value() if llm and llm.api_key else None
    return {
        "is_plain": value == plain,
        "is_fernet": isinstance(value, str) and value.startswith("gAAAAA"),
        "length": len(value) if value is not None else None,
    }


def on_disk(raw, plain: str) -> str:
    if raw == plain:
        return "plaintext"
    if isinstance(raw, str):
        try:
            decrypted = cipher.decrypt(raw)
        except Exception:
            decrypted = None
        if decrypted is not None and decrypted.get_secret_value() == plain:
            return "encrypted"
    return f"other: {type(raw).__name__}"


def routes_view(router) -> dict:
    routes = getattr(router, "llms_for_routing", None) or {}
    return {name: key_view(routes.get(name), plain) for name, plain in KEYS.items()}


with (
    FakeProvider([]) as primary,
    FakeProvider(
        [{"finish": "fresh turn done"}, {"finish": "reopened turn done"}]
    ) as secondary,
):
    servers = {"primary": primary, "secondary": secondary}
    router = MultimodalRouter(
        usage_id="router",
        llms_for_routing={n: route_llm(n, s.url) for n, s in servers.items()},
    )
    agent = Agent(llm=router, tools=[])

    # 1. Fresh conversation: one text turn (goes to secondary), then close.
    conversation = LocalConversation(
        agent=agent,
        workspace=WORKSPACE,
        persistence_dir=str(BASE),
        cipher=cipher,
        visualizer=None,
        delete_on_close=False,
    )
    conversation.send_message("Finish.")
    conversation.run()
    cid = conversation.id
    out["fresh_status"] = conversation.state.execution_status.value
    state = json.loads((BASE / cid.hex / "base_state.json").read_text())
    stored_routes = state["agent"]["llm"].get("llms_for_routing", {})
    out["on_disk"] = {
        name: on_disk((stored_routes.get(name) or {}).get("api_key"), plain)
        for name, plain in KEYS.items()
    }
    conversation.close()

    # 2. Reopen from disk alone (agent=None) with the same cipher.
    reopened = LocalConversation(
        agent=None,
        workspace=WORKSPACE,
        persistence_dir=str(BASE),
        conversation_id=cid,
        cipher=cipher,
        visualizer=None,
        delete_on_close=False,
    )
    out["reopened_router_type"] = type(reopened.agent.llm).__name__
    out["reopened"] = routes_view(reopened.agent.llm)
    reopened.send_message("Finish again.")
    reopened.run()
    out["reopened_status"] = reopened.state.execution_status.value
    auth = [r["headers"].get("authorization") for r in secondary.requests]
    out["secondary_requests"] = len(auth)
    out["authorization_is_plain"] = [a == f"Bearer {KEYS['secondary']}" for a in auth]
    reopened.close()
    state = json.loads((BASE / cid.hex / "base_state.json").read_text())
    stored_routes = state["agent"]["llm"].get("llms_for_routing", {})
    out["on_disk_after_reopen"] = {
        name: on_disk((stored_routes.get(name) or {}).get("api_key"), plain)
        for name, plain in KEYS.items()
    }

    # 3. Agent.model_validate with the cipher context (#7466's path).
    dumped = agent.model_dump(mode="json", context=ctx)
    out["dump_encrypted"] = {
        name: on_disk(dumped["llm"]["llms_for_routing"][name]["api_key"], plain)
        for name, plain in KEYS.items()
    }
    restored = Agent.model_validate(dumped, context=ctx)
    out["model_validate"] = routes_view(restored.llm)

    # Control: a plain-LLM agent decrypts through the same call.
    plain_agent = Agent(llm=route_llm("primary", primary.url), tools=[])
    plain_restored = Agent.model_validate(
        plain_agent.model_dump(mode="json", context=ctx), context=ctx
    )
    out["control_plain_llm"] = key_view(plain_restored.llm, KEYS["primary"])

emit(out)
