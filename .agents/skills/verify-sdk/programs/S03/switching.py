"""Change a running conversation's model: `switch_profile`, `switch_llm`, the
`switch_llm` tool and the `route_task_to_model` tool. Each model is a real
`LLM` answering from its own local endpoint, so the program can tell which
model served each step. Profiles go to the run's default store
(`$OH_PERSISTENCE_DIR/profiles`), as a user's would.

Usage: switching.py MODE
  profile        conversation.switch_profile, persistence, stats, missing profile
  llm-object     conversation.switch_llm, registry reuse, condensers, ask_agent
  shared-llm     one LLM object in two conversations: usage stays per conversation
  switch-usage   condenser and ask_agent usage in the stats after switch_llm
  tool           the switch_llm tool (sync run, or `tool-async` for arun)
  route          route_task_to_model with structured classes and errors
  route-direct   route_task_to_model with a direct prompt template
  route-router   route_task_to_model on a RouterLLM agent: pins a route
  reasoning-effort  conversation.switch_reasoning_effort: native, profile, router, ACP
"""

import asyncio
import json
import sys
import uuid

from pydantic import SecretStr
from S02.fake_provider import FakeProvider
from sdk_verify import conversation_dir, emit, run_paths

from openhands.sdk import LLM, Agent, Conversation, LLMProfileStore, Tool
from openhands.sdk.event import AgentErrorEvent, ObservationEvent
from openhands.tools.terminal import TerminalTool


mode = sys.argv[1]
paths = run_paths()
WORKSPACE = str(paths["workspace"])
PRICE = {"input_cost_per_token": 0.001, "output_cost_per_token": 0.002}
out: dict = {"ok": True, "mode": mode}


def fake_llm(server: FakeProvider, usage_id: str, model: str, **kw) -> LLM:
    return LLM(
        model=model,
        base_url=server.url,
        api_key=SecretStr("sk-test"),
        usage_id=usage_id,
        num_retries=1,
        **{**PRICE, **kw},
    )


def observations(conversation) -> list[dict]:
    rows = []
    for e in conversation.state.events:
        if isinstance(e, ObservationEvent):
            text = "".join(getattr(c, "text", "") for c in e.observation.to_llm_content)
            rows.append(
                {
                    "tool": e.tool_name,
                    "error": e.observation.is_error,
                    "text": text[:200],
                }
            )
        elif isinstance(e, AgentErrorEvent):
            rows.append({"tool": e.tool_name, "error": True, "text": e.error[:200]})
    return rows


store = LLMProfileStore()

if mode == "profile":
    cid = uuid.uuid4()
    with (
        FakeProvider([{"finish": "from A"}]) as a,
        FakeProvider([{"finish": "from B"}]) as b,
    ):
        store.save(
            "model-b", fake_llm(b, "b", "openai/gpt-4.1-mini"), include_secrets=True
        )
        conversation = Conversation(
            agent=Agent(
                llm=fake_llm(a, "agent", "openai/gpt-4.1"),
                tools=[Tool(name=TerminalTool.name)],
            ),
            workspace=WORKSPACE,
            persistence_dir=str(paths["conversations"]),
            conversation_id=cid,
            visualizer=None,
        )
        conversation.send_message("First task.")
        conversation.run()
        conversation.switch_profile("model-b")
        conversation.send_message("Second task.")
        conversation.run()
        try:
            conversation.switch_profile("no-such-profile")
            missing = None
        except Exception as exc:
            missing = type(exc).__name__
        state_file = json.loads(
            (conversation_dir(str(cid)) / "base_state.json").read_text()
        )
        key_a = a.requests[0]["body"].get("prompt_cache_key") if a.requests else None
        key_b = b.requests[0]["body"].get("prompt_cache_key") if b.requests else None
        out |= {
            "requests": {"a": len(a.requests), "b": len(b.requests)},
            "active_model": conversation.agent.llm.model,
            "registry": sorted(conversation.llm_registry.list_usage_ids()),
            "stats": {
                k: round(v.accumulated_cost, 4)
                for k, v in conversation.conversation_stats.usage_to_metrics.items()
            },
            "persisted_model": state_file["agent"]["llm"]["model"],
            "missing_profile_error": missing,
            "model_after_missing": conversation.agent.llm.model,
            "prompt_cache_key_kept": key_a is not None and key_a == key_b,
            "prompt_cache_key_is_conversation_id": key_a == str(cid),
            "status": conversation.state.execution_status.value,
        }
        conversation.close()

elif mode == "llm-object":
    from openhands.sdk.context.condenser import LLMSummarizingCondenser

    with (
        FakeProvider([{"finish": "from A"}]) as a,
        FakeProvider(
            [{"finish": "from B"}, {"text": "B answers the side question"}]
        ) as b,
        FakeProvider([]) as c,
    ):
        agent_llm = fake_llm(a, "agent", "openai/gpt-4o-mini")
        shared_condenser = LLMSummarizingCondenser(
            llm=agent_llm.model_copy(update={"usage_id": "condenser"}),
            max_size=80,
            keep_first=2,
        )
        conversation = Conversation(
            agent=Agent(llm=agent_llm, tools=[], condenser=shared_condenser),
            workspace=WORKSPACE,
            visualizer=None,
        )
        conversation.send_message("First task.")
        conversation.run()
        store_before = sorted(store.list())
        conversation.switch_llm(fake_llm(b, "other", "openai/gpt-4.1-mini"))
        conversation.send_message("Second task.")
        conversation.run()
        side = conversation.ask_agent("Which model are you?")
        # Same usage_id again: the posted object replaces the registry entry
        # (#5779), and the shared condenser follows it.
        conversation.switch_llm(fake_llm(c, "other", "openai/gpt-4.1-nano"))
        out |= {
            "requests": {
                "a": len(a.requests),
                "b": len(b.requests),
                "c": len(c.requests),
            },
            "profile_store_untouched": sorted(store.list()) == store_before,
            "side_answer": side,
            "model_after_reswitch": conversation.agent.llm.model,
            "condenser_model": conversation.agent.condenser.llm.model,
            "condenser_base_url_is_c": conversation.agent.condenser.llm.base_url
            == c.url,
            "registry": sorted(conversation.llm_registry.list_usage_ids()),
        }
        conversation.close()
        # A condenser with its own model and endpoint is left alone.
        independent = LLMSummarizingCondenser(
            llm=fake_llm(c, "condenser", "anthropic/claude-sonnet-4-5-20250929"),
            max_size=80,
            keep_first=2,
        )
        conversation = Conversation(
            agent=Agent(
                llm=fake_llm(a, "agent", "openai/gpt-4o-mini"),
                tools=[],
                condenser=independent,
            ),
            workspace=WORKSPACE,
            visualizer=None,
        )
        conversation.switch_llm(fake_llm(b, "other", "openai/gpt-4.1-mini"))
        out["independent_condenser_model"] = conversation.agent.condenser.llm.model
        conversation.close()

elif mode == "shared-llm":
    # One LLM object serves two conversations: each conversation's stats count
    # its own calls, the LLM object counts all of them.
    def cost_and_calls(metrics) -> dict:
        return {
            "cost": round(metrics.accumulated_cost, 4),
            "calls": len(metrics.costs),
        }

    with FakeProvider([{"finish": "one"}, {"finish": "two"}, {"finish": "three"}]) as a:
        llm = fake_llm(a, "agent", "openai/gpt-4o-mini")
        first = Conversation(
            agent=Agent(llm=llm, tools=[]), workspace=WORKSPACE, visualizer=None
        )
        second = Conversation(
            agent=Agent(llm=llm, tools=[]), workspace=WORKSPACE, visualizer=None
        )
        first.send_message("First conversation.")
        first.run()
        after_first = cost_and_calls(llm.metrics)
        for text in ("Second conversation.", "Second conversation again."):
            second.send_message(text)
            second.run()
        out |= {
            "requests": len(a.requests),
            "llm_after_first": after_first,
            "first": cost_and_calls(first.conversation_stats.usage_to_metrics["agent"]),
            "second": cost_and_calls(
                second.conversation_stats.usage_to_metrics["agent"]
            ),
            "llm": cost_and_calls(llm.metrics),
            "first_combined_cost": round(
                first.conversation_stats.get_combined_metrics().accumulated_cost, 4
            ),
            "second_combined_cost": round(
                second.conversation_stats.get_combined_metrics().accumulated_cost, 4
            ),
            "statuses": [
                first.state.execution_status.value,
                second.state.execution_status.value,
            ],
        }
        first.close()
        second.close()

elif mode == "switch-usage":
    from openhands.sdk.context.condenser import LLMSummarizingCondenser

    def stats(conversation) -> dict:
        return {
            usage_id: {
                "cost": round(m.accumulated_cost, 4),
                "calls": len(m.costs),
                "models": sorted({c.model for c in m.costs}),
            }
            for usage_id, m in conversation.conversation_stats.usage_to_metrics.items()
        }

    with (
        FakeProvider([{"finish": "from A"}, {"text": "A answers"}]) as a,
        FakeProvider(
            [
                {"finish": "from B"},
                {"text": "B answers"},
                {"text": "Summary written by B."},
            ]
        ) as b,
    ):
        agent_llm = fake_llm(a, "agent", "openai/gpt-4o-mini")
        condenser = LLMSummarizingCondenser(
            llm=agent_llm.model_copy(update={"usage_id": "condenser"}),
            max_size=80,
            keep_first=2,
        )
        conversation = Conversation(
            agent=Agent(llm=agent_llm, tools=[], condenser=condenser),
            workspace=WORKSPACE,
            visualizer=None,
        )
        conversation.send_message("First task.")
        conversation.run()
        conversation.ask_agent("Which model are you?")
        before = stats(conversation)
        conversation.switch_llm(fake_llm(b, "other", "openai/gpt-4.1-mini"))
        conversation.send_message("Second task.")
        conversation.run()
        side = conversation.ask_agent("And now?")
        conversation.condense()
        out |= {
            "requests": {"a": len(a.requests), "b": len(b.requests)},
            "side_answer": side,
            "before_switch": before,
            "after_switch": stats(conversation),
            "combined_cost": round(
                conversation.conversation_stats.get_combined_metrics().accumulated_cost,
                4,
            ),
            "status": conversation.state.execution_status.value,
        }
        conversation.close()

elif mode in ("tool", "tool-async"):
    with (
        FakeProvider(
            [
                {
                    "tool": "switch_llm",
                    "args": {"profile_name": "missing-profile", "reason": "try"},
                },
                {
                    "tool": "switch_llm",
                    "args": {"profile_name": "model-b", "reason": "better fit"},
                },
            ]
        ) as a,
        FakeProvider([{"finish": "finished on B"}]) as b,
    ):
        store.save(
            "model-b", fake_llm(b, "b", "openai/gpt-4.1-mini"), include_secrets=True
        )
        agent = Agent(
            llm=fake_llm(a, "agent", "openai/gpt-4o-mini"),
            tools=[Tool(name=TerminalTool.name)],
            include_default_tools=["FinishTool", "SwitchLLMTool"],
            filter_tools_regex="^(finish|terminal)$",
        )
        conversation = Conversation(agent=agent, workspace=WORKSPACE, visualizer=None)
        conversation.send_message("Switch to model-b, then finish.")
        if mode == "tool-async":
            asyncio.run(asyncio.wait_for(conversation.arun(), timeout=60))
        else:
            conversation.run()
        tools_sent = [
            t["function"]["name"] for t in a.requests[0]["body"].get("tools", [])
        ]
        switch_description = next(
            (
                t["function"]["description"]
                for t in a.requests[0]["body"].get("tools", [])
                if t["function"]["name"] == "switch_llm"
            ),
            "",
        )
        out |= {
            "status": conversation.state.execution_status.value,
            "active_model": conversation.agent.llm.model,
            "requests": {"a": len(a.requests), "b": len(b.requests)},
            "tools_sent": sorted(tools_sent),
            "description_lists_profile": "model-b" in switch_description,
            "observations": observations(conversation),
        }
        conversation.close()

elif mode in ("route", "route-direct"):
    from openhands.sdk import OpenHandsAgentSettings
    from openhands.sdk.llm.meta_profile_store import MetaProfile, MetaProfileClass

    direct = mode == "route-direct"
    classifier_reply = '{"model": "cheap", "reason": "simple"}' if direct else "2"
    route = {"tool": "route_task_to_model", "args": {}}
    with (
        FakeProvider([route, route, route]) as a,
        FakeProvider([{"text": classifier_reply}, {"text": "7"}]) as classifier,
        FakeProvider([{"finish": "done on cheap"}]) as cheap,
        FakeProvider([{"finish": "done on strong"}]) as strong,
    ):
        store.save(
            "classifier",
            fake_llm(classifier, "classifier", "openai/gpt-4o-mini"),
            include_secrets=True,
        )
        store.save(
            "cheap",
            fake_llm(cheap, "cheap", "openai/gpt-4.1-nano"),
            include_secrets=True,
        )
        store.save(
            "strong", fake_llm(strong, "strong", "openai/gpt-4.1"), include_secrets=True
        )
        if direct:
            meta = MetaProfile(
                classifier_model="classifier",
                prompt_template=(
                    "Pick a model.\n{{ model_table }}\nTask:\n{{ instance_text }}"
                ),
                model_table="- cheap: small tasks\n- strong: hard tasks",
            )
        else:
            meta = MetaProfile(
                classifier_model="classifier",
                classes=[
                    MetaProfileClass(description="small edits", model="cheap"),
                    MetaProfileClass(description="hard debugging", model="strong"),
                ],
            )
        settings = OpenHandsAgentSettings(
            llm=fake_llm(a, "agent", "openai/gpt-4o-mini"),
            tools=[],
            enable_classify_and_switch_llm_tool=True,
            active_meta_profile="router",
            meta_profile=meta,
        )
        agent = settings.create_agent()
        conversation = Conversation(agent=agent, workspace=WORKSPACE, visualizer=None)
        conversation.send_message(
            "Debug this hard failure, routing to the right model first."
        )
        conversation.run()
        classifier_prompt = (
            json.dumps(classifier.requests[0]["body"]) if classifier.requests else ""
        )
        out |= {
            "status": conversation.state.execution_status.value,
            "active_model": conversation.agent.llm.model,
            "requests": {
                "agent": len(a.requests),
                "classifier": len(classifier.requests),
                "cheap": len(cheap.requests),
                "strong": len(strong.requests),
            },
            "classifier_saw_task": "hard failure" in classifier_prompt,
            "stats": sorted(conversation.conversation_stats.usage_to_metrics),
            "observations": observations(conversation),
        }
        conversation.close()
        # Errors come back as observations: a class index out of range, and a
        # meta-profile whose classifier profile does not exist.
        with FakeProvider([route, {"finish": "gave up"}]) as a2:
            settings = OpenHandsAgentSettings(
                llm=fake_llm(a2, "agent", "openai/gpt-4o-mini"),
                tools=[],
                enable_classify_and_switch_llm_tool=True,
                active_meta_profile="router",
                meta_profile=meta,
            )
            conversation = Conversation(
                agent=settings.create_agent(), workspace=WORKSPACE, visualizer=None
            )
            conversation.send_message("Route again.")
            conversation.run()
            out["bad_class"] = (
                observations(conversation)[0] if observations(conversation) else None
            )
            conversation.close()
        with FakeProvider([route, {"finish": "gave up"}]) as a3:
            settings = OpenHandsAgentSettings(
                llm=fake_llm(a3, "agent", "openai/gpt-4o-mini"),
                tools=[],
                enable_classify_and_switch_llm_tool=True,
                active_meta_profile="router",
                meta_profile=meta.model_copy(
                    update={"classifier_model": "no-classifier"}
                ),
            )
            conversation = Conversation(
                agent=settings.create_agent(), workspace=WORKSPACE, visualizer=None
            )
            conversation.send_message("Route once more.")
            conversation.run()
            out["missing_classifier"] = (
                observations(conversation)[0] if observations(conversation) else None
            )
            conversation.close()

elif mode == "route-router":
    # The agent LLM is a RouterLLM: the classifier picks one of the router's
    # route names (or a unique underlying model) and the tool pins that route,
    # keeping the router as the conversation LLM.
    from openhands.sdk.llm import RouterLLM
    from openhands.sdk.llm.meta_profile_store import MetaProfile, MetaProfileClass

    route = {"tool": "route_task_to_model", "args": {}}

    def router_run(reply: str) -> dict:
        with (
            FakeProvider([route, {"finish": "gave up"}]) as planner,
            FakeProvider([{"text": reply}]) as classifier,
            FakeProvider([{"finish": "done on strong"}]) as strong,
        ):
            store.save(
                "classifier",
                fake_llm(classifier, "classifier", "openai/gpt-4o-mini"),
                include_secrets=True,
            )
            router = RouterLLM(
                usage_id="router",
                llms_for_routing={
                    "planner": fake_llm(planner, "route-planner", "openai/gpt-4o-mini"),
                    "strong": fake_llm(strong, "route-strong", "openai/gpt-4.1"),
                },
            )
            meta = MetaProfile(
                classifier_model="classifier",
                classes=[
                    MetaProfileClass(description="hard debugging", model="strong")
                ],
            )
            agent = Agent(
                llm=router,
                tools=[
                    Tool(
                        name="ClassifyAndSwitchLLMTool",
                        params={
                            "active_meta_profile": "router",
                            "meta_profile": meta.model_dump(mode="json"),
                        },
                    )
                ],
            )
            conversation = Conversation(
                agent=agent, workspace=WORKSPACE, visualizer=None
            )
            conversation.send_message("Debug this hard failure on the right route.")
            conversation.run()
            prompt = (
                json.dumps(classifier.requests[0]["body"])
                if classifier.requests
                else ""
            )
            llm = conversation.agent.llm
            row = {
                "status": conversation.state.execution_status.value,
                "agent_llm": type(llm).__name__,
                "selection": llm.status().selection.model_dump(mode="json")
                if isinstance(llm, RouterLLM)
                else None,
                "requests": {
                    "planner": len(planner.requests),
                    "classifier": len(classifier.requests),
                    "strong": len(strong.requests),
                },
                "classifier_saw_routes": "- planner" in prompt and "- strong" in prompt,
                "observation": (observations(conversation) or [None])[0],
            }
            conversation.close()
            return row

    out["by_route"] = router_run('{"route": "strong", "reason": "hard"}')
    out["by_model"] = router_run('{"model": "openai/gpt-4.1"}')
    out["unknown"] = router_run('{"route": "nonexistent"}')

elif mode == "reasoning-effort":
    # conversation.switch_reasoning_effort on a native agent (plain LLM, a
    # profile, a router) and an ACP agent before its first session.
    from openhands.sdk.agent import ACPAgent
    from openhands.sdk.llm.router import RouterLLM

    def refused(fn, *args) -> str | None:
        try:
            fn(*args)
        except ValueError as exc:
            return str(exc)
        return None

    def sent_effort(server: FakeProvider) -> list:
        return [r["body"].get("reasoning_effort", "absent") for r in server.requests]

    def run_turn(conversation, text: str) -> None:
        conversation.send_message(text)
        conversation.run()

    with (
        FakeProvider([{"finish": "one"}, {"finish": "two"}, {"finish": "three"}]) as a,
        FakeProvider([{"finish": "p"}]) as p,
        FakeProvider([]) as r1,
        FakeProvider([{"finish": "routed"}]) as r2,
    ):
        cid = uuid.uuid4()
        conversation = Conversation(
            agent=Agent(llm=fake_llm(a, "agent", "openai/o4-mini"), tools=[]),
            workspace=WORKSPACE,
            persistence_dir=str(paths["conversations"]),
            conversation_id=cid,
            visualizer=None,
        )
        out["default_effort"] = conversation.agent.llm.reasoning_effort
        out["available"] = list(conversation.agent.llm.available_reasoning_efforts())
        conversation.switch_reasoning_effort("low")
        state_file = conversation_dir(str(cid)) / "base_state.json"
        out["after_low"] = {
            "agent": conversation.agent.llm.reasoning_effort,
            "state": conversation.state.agent.llm.reasoning_effort,
            "usage_id": conversation.agent.llm.usage_id,
            "registry": conversation.llm_registry.get("agent").reasoning_effort,
            "persisted": json.loads(state_file.read_text())["agent"]["llm"].get(
                "reasoning_effort"
            ),
        }
        run_turn(conversation, "First task.")
        out["invalid"] = refused(conversation.switch_reasoning_effort, "ultra")
        out["after_invalid"] = conversation.agent.llm.reasoning_effort
        conversation.switch_reasoning_effort(None)
        out["after_clear"] = conversation.agent.llm.reasoning_effort
        # The cleared effort is persisted as an explicit null, so a reload of
        # the stored state does not fall back to the model's default.
        stored_llm = json.loads(state_file.read_text())["agent"]["llm"]
        out["after_clear_persisted"] = (
            stored_llm["reasoning_effort"]
            if "reasoning_effort" in stored_llm
            else "absent"
        )
        run_turn(conversation, "Second task.")
        conversation.switch_reasoning_effort("xhigh")
        run_turn(conversation, "Third task.")
        out["sent"] = sent_effort(a)
        out["status"] = conversation.state.execution_status.value

        # A saved profile: the switch changes the conversation's copy only.
        store.save(
            "effort-p",
            fake_llm(p, "p", "openai/o4-mini", reasoning_effort="medium"),
            include_secrets=True,
        )
        conversation.switch_profile("effort-p")
        conversation.switch_reasoning_effort("none")
        run_turn(conversation, "Profile task.")
        out["profile"] = {
            "usage_id": conversation.agent.llm.usage_id,
            "agent": conversation.agent.llm.reasoning_effort,
            "saved": store.load("effort-p").reasoning_effort,
            "sent": sent_effort(p),
        }

        # A model without configurable effort refuses every value, null too.
        conversation.switch_llm(fake_llm(a, "plain", "openai/gpt-4.1"))
        out["unsupported"] = refused(conversation.switch_reasoning_effort, "low")
        out["unsupported_null"] = refused(conversation.switch_reasoning_effort, None)
        conversation.close()

        # A router: refused until a route is pinned, then only that route changes.
        router = RouterLLM(
            usage_id="router",
            llms_for_routing={
                "first": fake_llm(r1, "first", "openai/o4-mini"),
                "second": fake_llm(r2, "second", "openai/o4-mini"),
            },
        )
        routed = Conversation(
            agent=Agent(llm=router, tools=[]), workspace=WORKSPACE, visualizer=None
        )
        out["router_unpinned"] = refused(routed.switch_reasoning_effort, "low")
        routed.switch_routed_llm("second")
        routed.switch_reasoning_effort("low")
        run_turn(routed, "Routed task.")
        agent_llm = routed.agent.llm
        out["router"] = {
            "is_router": isinstance(agent_llm, RouterLLM),
            "pinned": agent_llm.selection.manual_route_name,
            "second": agent_llm.llms_for_routing["second"].reasoning_effort,
            "first": agent_llm.llms_for_routing["first"].reasoning_effort,
            "registry_second": routed.llm_registry.get("second").reasoning_effort,
            "sent_second": sent_effort(r2),
            "requests_first": len(r1.requests),
        }
        routed.close()

    # ACP: the same call stores a level for the first session; null is refused.
    acp = Conversation(
        agent=ACPAgent(acp_command=["false"]), workspace=WORKSPACE, visualizer=None
    )
    out["acp_null"] = refused(acp.switch_reasoning_effort, None)
    acp.switch_reasoning_effort("high")
    out["acp"] = {
        "acp_effort": acp.agent.acp_effort,
        "hint": acp.state.agent_state.get("acp_current_effort"),
    }
    acp.close()

else:
    raise SystemExit(f"unknown mode {mode}")

emit(out)
