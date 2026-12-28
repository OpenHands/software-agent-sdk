"""Root conversation id and tags sent to an allowlisted LLM gateway.

A real `LLM(model="openai/gpt-4o-mini", base_url=<local endpoint>)` runs a
`Conversation(tags=...)` against `programs/S02/fake_provider.py`, which
records every request's headers. `OH_LLM_GATEWAY_ATTRIBUTION` (a JSON object
of gateway base URL -> allowed tag keys) is set in this process before each
case, as a deployment sets it in the SDK's environment:

  enabled     the endpoint is allowlisted with tag keys `ticket`, `team` and
              `note`; the conversation carries `ticket`, `team`, `private`
              (not allowlisted) and `note` (a value with CR/LF). The agent
              delegates once with the task tool to a sub-agent on a copy of
              its LLM, then finishes: three requests (parent, sub-agent,
              parent).
  unset       no variable: one request.
  other-base  only another base URL on the same host is allowlisted.
  invalid     the variable is not a valid allowlist (an upper-case tag key);
              the SDK logs a warning and ignores it.
  provider    the endpoint is allowlisted, but the LLM is `hosted_vllm/...`,
              a provider outside openai / openai_like / litellm_proxy / anthropic.

For each request the program reports the `x-litellm-session-id` header, the
`x-openhands-root-session-id` header and every `x-openhands-tag-*` header.
"""

import json
import logging
import os

from pydantic import SecretStr
from S02.fake_provider import FakeProvider
from sdk_verify import emit, run_paths

from openhands.sdk import LLM, Agent, Conversation, Tool
from openhands.sdk.subagent import register_agent
from openhands.tools.task import TaskToolSet


paths = run_paths()
ENV = "OH_LLM_GATEWAY_ATTRIBUTION"
TAGS = {
    "ticket": "DEMO-42",
    "team": "apps",
    "private": "excluded",
    "note": "bad\r\nX-Injected: yes",
}
ALLOWED = ["ticket", "team", "note"]

register_agent(
    "kin",
    lambda llm: Agent(llm=llm, tools=[]),
    "Answers on the parent's model.",
)


class Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


capture = Capture()
logging.getLogger().addHandler(capture)


def view(request: dict) -> dict:
    headers = request["headers"]
    return {
        "session": headers.get("x-litellm-session-id"),
        "root": headers.get("x-openhands-root-session-id"),
        "tags": {
            name.removeprefix("x-openhands-tag-"): value
            for name, value in headers.items()
            if name.startswith("x-openhands-tag-")
        },
        "injected": "x-injected" in headers,
    }


def run_case(
    setting, *, delegate: bool = False, model: str = "openai/gpt-4o-mini"
) -> dict:
    script = (
        [
            {"tool": "task", "args": {"prompt": "Help.", "subagent_type": "kin"}},
            {"finish": "child done"},
            {"finish": "parent done"},
        ]
        if delegate
        else [{"finish": "done"}]
    )
    with FakeProvider(script) as server:
        if setting is None:
            os.environ.pop(ENV, None)
        else:
            os.environ[ENV] = (
                setting if isinstance(setting, str) else json.dumps(setting(server))
            )
        conversation = Conversation(
            agent=Agent(
                llm=LLM(
                    model=model,
                    base_url=server.url,
                    api_key=SecretStr("sk-test"),
                    usage_id="agent",
                    num_retries=1,
                ),
                tools=[Tool(name=TaskToolSet.name)] if delegate else [],
            ),
            workspace=str(paths["workspace"]),
            visualizer=None,
            tags=TAGS,
        )
        conversation.send_message("Go.")
        conversation.run()
        requests = [view(r) for r in server.requests]
        conversation_id = str(conversation.id)
        out = {
            "status": conversation.state.execution_status.value,
            "requests": len(requests),
            "root_is_conversation": [r["root"] == conversation_id for r in requests],
            "session_is_conversation": [
                r["session"] == conversation_id for r in requests
            ],
            "has_session": [bool(r["session"]) for r in requests],
            "has_root": [r["root"] is not None for r in requests],
            "tags": [r["tags"] for r in requests],
            "injected": any(r["injected"] for r in requests),
        }
        conversation.close()
    os.environ.pop(ENV, None)
    return out


out: dict = {"ok": True}
out["enabled"] = run_case(lambda s: {s.url: ALLOWED}, delegate=True)
out["unset"] = run_case(None)
out["other_base"] = run_case(lambda s: {s.root + "/other/v1": ALLOWED})
before = len(capture.lines)
out["invalid"] = run_case(lambda s: {s.url: ["Ticket"]})
out["invalid"]["warnings"] = [line for line in capture.lines[before:] if ENV in line]
out["provider"] = run_case(lambda s: {s.url: ALLOWED}, model="hosted_vllm/gpt-4o-mini")
emit(out)
