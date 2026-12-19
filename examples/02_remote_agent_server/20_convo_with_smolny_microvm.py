"""Example: Running OpenHands Agent Server inside a Smolny Firecracker microVM.

This example provisions a hardware-isolated Firecracker microVM via Smolny
(https://smolny.tech), starts `openhands-agent-server` inside the microVM,
exposes it over a temporary HTTPS preview link, and connects a `Workspace` +
`Conversation` to it.

Usage:
  pip install smolny
  export LLM_API_KEY="..."
  export SMOLNY_PROVIDER_TOKEN="smolny_..."
  uv run examples/02_remote_agent_server/20_convo_with_smolny_microvm.py
"""

from __future__ import annotations

import json
import os
import time
import urllib.parse
import urllib.request
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

from pydantic import SecretStr

from openhands.sdk import LLM, Conversation, Workspace, get_logger
from openhands.tools.preset.default import get_default_agent


logger = get_logger(__name__)

SMOLNY_API_URL = os.getenv("SMOLNY_PROVIDER_URL", "https://api.smolny.tech").rstrip("/")


def _smolny_request(
    method: str,
    path: str,
    token: str,
    payload: dict[str, object] | None = None,
) -> dict[str, object]:
    headers = {"Accept": "application/json", "Authorization": f"Bearer {token}"}
    data: bytes | None = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        f"{SMOLNY_API_URL}{path}", data=data, headers=headers, method=method
    )
    with urllib.request.urlopen(req, timeout=60) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}


@contextmanager
def smolny_agent_server(
    *,
    token: str,
    port: int = 8000,
    vcpu: int = 2,
    memory_mib: int = 2048,
) -> Iterator[str]:
    """Boot a Smolny Firecracker microVM running `openhands-agent-server`."""
    vm_name = f"oh-{uuid.uuid4().hex[:10]}"
    quoted = urllib.parse.quote(vm_name, safe="")
    logger.info(f"Creating Smolny Firecracker microVM {vm_name!r}...")
    _smolny_request(
        "POST",
        "/v1/microvms",
        token,
        {
            "name": vm_name,
            "template": "ubuntu-microvm",
            "vcpu": vcpu,
            "memory_mib": memory_mib,
        },
    )
    try:
        _smolny_request(
            "POST",
            f"/v1/microvms/{quoted}/exec",
            token,
            {
                "argv": [
                    "/bin/bash",
                    "-lc",
                    (
                        "mkdir -p /workspace && "
                        f"nohup openhands-agent-server --port {port} "
                        ">/tmp/openhands-agent-server.log 2>&1 &"
                    ),
                ],
                "timeout": 30,
            },
        )
        link = _smolny_request(
            "POST",
            f"/v1/microvms/{quoted}/preview-links",
            token,
            {"port": port, "ttl_seconds": 1800},
        )
        preview_url = str(link.get("url") or link.get("href") or "")
        if not preview_url:
            raise RuntimeError(f"Smolny preview link missing url: {link!r}")
        time.sleep(2.0)
        yield preview_url
    finally:
        logger.info(f"Deleting Smolny Firecracker microVM {vm_name!r}...")
        _smolny_request("DELETE", f"/v1/microvms/{quoted}", token)


def main() -> None:
    llm_api_key = os.getenv("LLM_API_KEY")
    smolny_token = os.getenv("SMOLNY_PROVIDER_TOKEN") or os.getenv("SMOLNY_API_KEY")
    if not llm_api_key or not smolny_token:
        raise SystemExit(
            "Set LLM_API_KEY and SMOLNY_PROVIDER_TOKEN to run this example."
        )

    llm = LLM(
        usage_id="agent",
        model=os.getenv("LLM_MODEL", "anthropic/claude-sonnet-4-5-20250929"),
        base_url=os.getenv("LLM_BASE_URL"),
        api_key=SecretStr(llm_api_key),
    )

    with smolny_agent_server(token=smolny_token) as host_url:
        workspace = Workspace(host=host_url, working_dir="/workspace")
        res = workspace.execute_command("uname -a && pwd")
        logger.info(f"MicroVM check ({res.exit_code}): {res.stdout.strip()}")

        agent = get_default_agent(llm=llm, cli_mode=True)
        conversation = Conversation(agent=agent, workspace=workspace)
        conversation.send_message(
            "Create /workspace/hello.py that prints "
            "'Hello from Smolny Firecracker!' and run it."
        )
        conversation.run()


if __name__ == "__main__":
    main()
