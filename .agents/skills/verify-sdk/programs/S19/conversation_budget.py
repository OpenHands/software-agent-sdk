"""A default per-conversation budget held in ConversationSettings.

A settings store persists `ConversationSettings(max_budget_per_run=...)`; the
settings UI reads it from the schema's general section; `create_request()`
puts it on the `StartConversationRequest` unless the caller passes its own; and
a conversation started from that request with a priced model stops once its
cost reaches the budget.
"""

from pydantic import SecretStr, ValidationError
from S02.fake_provider import FakeProvider
from sdk_verify import emit, run_paths

from openhands.sdk import LLM, Agent, Tool
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.request import StartConversationRequest
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.settings import ConversationSettings
from openhands.sdk.workspace import LocalWorkspace
from openhands.tools.terminal import TerminalTool


WORKSPACE = str(run_paths()["workspace"])
PRICE = {"input_cost_per_token": 0.001, "output_cost_per_token": 0.002}  # 0.14/call
ECHO = {"tool": "terminal", "args": {"command": "echo spend", "security_risk": "LOW"}}
out: dict = {}

# Default and persistence.
default = ConversationSettings()
saved = ConversationSettings(max_budget_per_run=0.2).model_dump(mode="json")
out["default"] = default.max_budget_per_run
out["dumped"] = saved.get("max_budget_per_run")
out["reloaded"] = ConversationSettings.from_persisted(saved).max_budget_per_run

# Refused values.
refused = {}
for label, value in (("zero", 0), ("negative", -1), ("text", "lots")):
    try:
        ConversationSettings(max_budget_per_run=value)
        refused[label] = None
    except ValidationError as exc:
        refused[label] = exc.errors()[0]["type"]
out["refused"] = refused

# What a settings UI renders.
schema = ConversationSettings.export_schema().model_dump(mode="json")
sections = {s["key"]: s for s in schema["sections"]}
general = {f["key"]: f for f in sections["general"]["fields"]}
field = general.get("max_budget_per_run", {})
out["schema"] = {
    "general_fields": sorted(general),
    "label": field.get("label"),
    "default": field.get("default"),
    "prominence": field.get("prominence"),
    "value_type": field.get("value_type"),
}

# create_request(): forwarded, overridden by an explicit kwarg.
probe_agent = Agent(llm=LLM(model="test-model", usage_id="probe"), tools=[])
workspace = LocalWorkspace(working_dir=WORKSPACE)


def request(settings: ConversationSettings, **kw) -> StartConversationRequest:
    return settings.create_request(
        StartConversationRequest, agent=probe_agent, workspace=workspace, **kw
    )


budgeted = ConversationSettings.from_persisted(saved)
out["request"] = {
    "unset": request(ConversationSettings()).max_budget_per_run,
    "forwarded": request(budgeted).max_budget_per_run,
    "override_none": request(budgeted, max_budget_per_run=None).max_budget_per_run,
    "override_raise": request(budgeted, max_budget_per_run=5.0).max_budget_per_run,
}

# A conversation started from each request with a priced model.
runs = {}
for name, settings in (("budgeted", budgeted), ("unbudgeted", ConversationSettings())):
    req = request(settings)
    with FakeProvider([ECHO, ECHO, ECHO, {"finish": "done"}]) as server:
        llm = LLM(
            model="openai/gpt-4o-mini",
            base_url=server.url,
            api_key=SecretStr("sk-test"),
            usage_id="agent",
            num_retries=1,
            **PRICE,
        )
        conversation = LocalConversation(
            agent=Agent(llm=llm, tools=[Tool(name=TerminalTool.name)]),
            workspace=WORKSPACE,
            visualizer=None,
            max_iteration_per_run=req.max_iterations,
            max_budget_per_run=req.max_budget_per_run,
        )
        conversation.send_message("Spend.")
        conversation.run()
        runs[name] = {
            "status": conversation.state.execution_status.value,
            "codes": [
                e.code
                for e in conversation.state.events
                if isinstance(e, ConversationErrorEvent)
            ],
            "llm_calls": len(server.requests),
            "state_budget": conversation.state.max_budget_per_run,
        }
        conversation.close()
out["runs"] = runs
emit(out)
