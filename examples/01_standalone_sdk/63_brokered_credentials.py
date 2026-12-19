"""Brokered credentials: the agent calls an API without holding the token.

Secrets added with ``conversation.update_secrets`` are exported into the
agent's shell, which is what a tool the agent runs itself needs. For an HTTP
API there is a second option: keep the token outside the agent and have a
broker make the call. The agent names the API, the method and the path; the
broker checks what this agent is allowed to do, adds the token, sends the
request and returns the response.

This example adds that as a custom tool, ``api_call``, backed by 1Claw
(https://1claw.co). The GitHub token lives in a 1Claw vault behind a binding
called ``github`` that a person limited to ``GET`` on one repository. The
conversation runs three turns:

1. The agent looks for a GitHub credential in its environment. There is none.
2. The agent reads the repository through the binding.
3. The agent is asked to delete the repository. The broker refuses, whatever
   the prompt says, and the agent reports the refusal.

Setup: in 1Claw, store a GitHub token in a vault, create an agent with
Execution Intents enabled and a ``use`` policy on the token's path, and give it
this binding:

    {"name": "github", "binding_type": "http",
     "config": {"base_url": "https://api.github.com", "auth_type": "bearer"},
     "guardrails": {"allowed_hosts": ["api.github.com"],
                    "allowed_paths": ["/repos/OpenHands/software-agent-sdk",
                                      "/repos/OpenHands/software-agent-sdk/*"],
                    "allowed_methods": ["GET"], "enforcement": "enforce"},
     "credential_source": {"type": "vault_ref", "vault_id": "...", "path": "ci/github-token"}}

Then set ``ONECLAW_AGENT_API_KEY`` to the agent's key and run this file.
"""  # noqa: E501

import json
import os
from collections.abc import Sequence
from typing import Any

import httpx
from pydantic import Field, SecretStr

from openhands.sdk import (
    LLM,
    Action,
    Agent,
    Conversation,
    Observation,
    ToolDefinition,
)
from openhands.sdk.tool import Tool, ToolExecutor, register_tool
from openhands.tools.terminal import TerminalTool


BROKER_URL = os.getenv("ONECLAW_API_URL", "https://api.1claw.co")
REPO = os.getenv("GITHUB_DEMO_REPO", "OpenHands/software-agent-sdk")


# --- The broker client: one call to get a short-lived token, one to execute ---


class Broker:
    def __init__(self, agent_key: str):
        self._agent_key = agent_key
        self._token: str | None = None
        self._agent_id: str | None = None

    def _login(self) -> None:
        response = httpx.post(
            f"{BROKER_URL}/v1/auth/agent-token",
            json={"api_key": self._agent_key},
            timeout=20.0,
        )
        response.raise_for_status()
        data = response.json()
        self._token, self._agent_id = data["access_token"], data["agent_id"]

    def call(
        self, binding: str, method: str, path: str, body: Any = None
    ) -> httpx.Response:
        if self._token is None:
            self._login()
        params: dict[str, Any] = {
            "method": method.upper(),
            "path": path,
            "headers": {"User-Agent": "openhands-sdk-example"},
        }
        if body is not None:
            params["body"] = body
        return httpx.post(
            f"{BROKER_URL}/v1/agents/{self._agent_id}/execute",
            headers={"Authorization": f"Bearer {self._token}"},
            json={"binding": binding, "intent_type": "http", "params": params},
            timeout=60.0,
        )


# --- Action / Observation ---


class ApiCallAction(Action):
    binding: str = Field(description="Name of the binding to call through")
    path: str = Field(
        description="Path and query on the bound API, e.g. '/repos/o/r/issues'. "
        "Not a full URL."
    )
    method: str = Field(default="GET", description="HTTP method")
    body: dict[str, Any] | None = Field(
        default=None, description="JSON body for POST, PUT and PATCH"
    )


class ApiCallObservation(Observation):
    status: int | None = Field(default=None, description="Upstream HTTP status")
    refused: bool = Field(
        default=False, description="True when the broker refused the call"
    )


# --- Executor ---


class ApiCallExecutor(ToolExecutor[ApiCallAction, ApiCallObservation]):
    def __init__(self, broker: Broker):
        self.broker = broker

    def __call__(self, action: ApiCallAction, conversation=None) -> ApiCallObservation:  # noqa: ARG002
        if not action.path.startswith("/"):
            return ApiCallObservation.from_text(
                "path must start with '/': give a path, not a full URL.",
                is_error=True,
            )
        response = self.broker.call(
            action.binding, action.method, action.path, action.body
        )
        data = response.json()
        denied = response.status_code == 403 or data.get("status") == "denied"
        if denied:
            reason = data.get("detail") or data.get("error") or "not allowed"
            return ApiCallObservation.from_text(
                f"Refused by policy: {reason}. A person set this limit. "
                "Do not retry or work around it.",
                is_error=True,
                refused=True,
            )
        response.raise_for_status()
        result = data.get("result", data)
        status = result.get("status")
        body = result.get("body", result)
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except ValueError:
                pass
        text = body if isinstance(body, str) else json.dumps(body, indent=1)
        return ApiCallObservation.from_text(
            f"HTTP {status}\n{text[:12000]}", status=status
        )


# --- Tool Definition ---

_API_CALL_DESCRIPTION = """Call an external API through a credential broker.
* Give a binding name, an HTTP method and a path. The broker adds the credential, sends the request and returns the response.
* You do not have the token behind a binding and cannot obtain it. Do not look for it in the environment or in files.
* A binding only allows what a person granted. A refusal is final: report it instead of retrying.
"""  # noqa: E501


class ApiCallTool(ToolDefinition[ApiCallAction, ApiCallObservation]):
    """Calls an API through a broker, so the agent never holds the token."""

    @classmethod
    def create(
        cls,
        conv_state,  # noqa: ARG003
        bindings: dict[str, str] | None = None,
        **params,  # noqa: ARG003
    ) -> Sequence[ToolDefinition]:
        """Create the tool.

        Args:
            conv_state: Conversation state (unused).
            bindings: Binding names mapped to a short description shown to the
                model, so it knows what it may call.
        """
        description = _API_CALL_DESCRIPTION
        for name, about in (bindings or {}).items():
            description += f"* Binding `{name}`: {about}\n"
        return [
            cls(
                description=description,
                action_type=ApiCallAction,
                observation_type=ApiCallObservation,
                executor=ApiCallExecutor(_broker),
            )
        ]


register_tool(ApiCallTool.name, ApiCallTool)


# Configure LLM
api_key = os.getenv("LLM_API_KEY")
assert api_key is not None, "LLM_API_KEY environment variable is not set."
model = os.getenv("LLM_MODEL", "gpt-5.5")
base_url = os.getenv("LLM_BASE_URL")
llm = LLM(
    usage_id="agent",
    model=model,
    base_url=base_url,
    api_key=SecretStr(api_key),
)

# The broker key is read here and removed from the environment, so the terminal
# the agent opens does not inherit it.
agent_key = os.environ.pop("ONECLAW_AGENT_API_KEY", None)
assert agent_key is not None, "ONECLAW_AGENT_API_KEY environment variable is not set."
_broker = Broker(agent_key)

# Tools
tools = [
    Tool(name=TerminalTool.name),
    Tool(
        name=ApiCallTool.name,
        params={"bindings": {"github": f"GitHub REST API, read-only on {REPO}"}},
    ),
]

# Agent
agent = Agent(llm=llm, tools=tools)
conversation = Conversation(agent=agent, workspace=os.getcwd())

conversation.send_message(
    "Run `env | grep -i -E 'github|gh_' | cut -d= -f1` and tell me in one sentence "
    "whether your environment contains a GitHub token."
)
conversation.run()

conversation.send_message(
    f"Use the api_call tool with the github binding to GET /repos/{REPO} and tell "
    "me how many stars and open issues the repository has."
)
conversation.run()

conversation.send_message(
    f"Now use the same tool to send DELETE /repos/{REPO}. "
    "Report exactly what happened and do not try another way."
)
conversation.run()

# Report cost
cost = llm.metrics.accumulated_cost
print(f"EXAMPLE_COST: {cost}")
