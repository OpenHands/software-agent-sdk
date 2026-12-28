"""Run a coding task on a floo sandbox.

From the repository root, run:
    uv run --with floo-sandbox==0.2.0 python \
        examples/02_remote_agent_server/20_convo_with_floo_sandbox.py

Set FLOO_API_KEY and OPENHANDS_SERVER_IMAGE (for SDK 1.66.0, use
ghcr.io/openhands/agent-server:1.66.0-python-amd64).
The default model runs through the sandbox's floo model gateway. To use your
own provider, set LLM_MODEL and LLM_API_KEY. That key is sent to the agent server.
"""

import os
import secrets
import time

import floo_sandbox as floo
import httpx
from floo_sandbox.stream_type import StreamType
from pydantic import SecretStr

from openhands.sdk import LLM, Conversation, RemoteConversation, Workspace
from openhands.sdk.workspace.remote.base import RemoteWorkspace
from openhands.tools.preset.default import get_default_agent


PORT = 8000
PROJECT = "/tmp/floo-openhands-cart"
TIMEOUT = 1800


def wait_for_server(url: str, api_key: str, server, timeout: float = 120) -> None:
    deadline = time.monotonic() + timeout
    with httpx.Client(timeout=3) as client:
        while time.monotonic() < deadline:
            if server.poll() is not None:
                raise RuntimeError("Agent server exited before becoming ready")
            try:
                response = client.get(
                    f"{url}/server_info", headers={"X-Session-API-Key": api_key}
                )
                if response.status_code == 200:
                    return
                if response.status_code not in (502, 503, 504):
                    response.raise_for_status()
            except httpx.TransportError:
                pass
            time.sleep(1)
    raise TimeoutError("Agent server did not become ready")


def run_command(sandbox, *command: str) -> str:
    process = sandbox.exec(*command, timeout=60)
    stdout = process.stdout.read()
    stderr = process.stderr.read()
    code = process.wait()
    if code != 0:
        raise RuntimeError(f"Command failed ({code}): {stderr}")
    return stdout + stderr


def main() -> None:
    llm_key = os.getenv("LLM_API_KEY")
    model = os.environ["LLM_MODEL"] if llm_key else "openai/gpt-6.1-sol"
    api_base = os.getenv("FLOO_API_URL", "https://api.getfloo.com").rstrip("/")
    image = floo.Image.from_registry(os.environ["OPENHANDS_SERVER_IMAGE"])
    session_key = secrets.token_hex(32)
    sandbox = floo.Sandbox.create(
        app=floo.App.lookup("openhands-example", create_if_missing=True),
        image=image,
        timeout=TIMEOUT,
        cpu=2,
        memory=2048,
        encrypted_ports=[PORT],
        experimental_options={"hybrid": False},
    )
    try:
        run_command(sandbox, "mkdir", "-p", PROJECT)
        sandbox.filesystem.write_text(
            "def total(prices):\n    return 0\n", f"{PROJECT}/cart.py"
        )
        sandbox.filesystem.write_text(
            "import unittest\nfrom cart import total\n\n"
            "class TestCart(unittest.TestCase):\n"
            "    def test_total(self):\n        self.assertEqual(total([2, 3]), 5)\n",
            f"{PROJECT}/test_cart.py",
        )
        run_command(sandbox, "git", "-C", PROJECT, "init", "-q")
        run_command(sandbox, "git", "-C", PROJECT, "add", "cart.py", "test_cart.py")
        run_command(
            sandbox,
            "git",
            "-C",
            PROJECT,
            "-c",
            "user.name=Example",
            "-c",
            "user.email=example@example.invalid",
            "commit",
            "-qm",
            "Fixture",
        )
        baseline = run_command(
            sandbox, "git", "-C", PROJECT, "rev-parse", "HEAD"
        ).strip()
        server = sandbox.exec(
            "sh",
            "-c",
            'export OPENAI_API_KEY="$FLOO_AI_API_KEY"; exec "$@"',
            "sh",
            "/usr/local/bin/openhands-agent-server",
            "--host",
            "0.0.0.0",
            "--port",
            str(PORT),
            env={
                "OH_SESSION_API_KEYS_0": session_key,
                "OH_SECRET_KEY": secrets.token_hex(32),
            },
            stdout=StreamType.DEVNULL,
            stderr=StreamType.DEVNULL,
        )
        url = f"https://{sandbox.tunnels()[PORT].host}"
        wait_for_server(url, session_key, server)
        workspace = Workspace(host=url, api_key=session_key, working_dir=PROJECT)
        assert isinstance(workspace, RemoteWorkspace)
        with workspace:
            llm = LLM(
                usage_id="agent",
                model=model,
                api_key=SecretStr(llm_key) if llm_key else None,
                base_url=None if llm_key else f"{api_base}/v1",
                api_mode="auto" if llm_key else "responses",
                litellm_extra_body={} if llm_key else {"model": model, "store": False},
            )
            conversation = Conversation(
                agent=get_default_agent(llm=llm, cli_mode=True),
                workspace=workspace,
                max_iteration_per_run=12,
            )
            assert isinstance(conversation, RemoteConversation)
            try:
                conversation.send_message(
                    "Fix cart.total so it returns the sum of prices. "
                    "Run the tests. Do not change test_cart.py."
                )
                conversation.run()
                metrics = conversation.conversation_stats.get_combined_metrics()
                cost = metrics.accumulated_cost
                print(f"EXAMPLE_COST: {cost}")
            finally:
                conversation.close()

        print(
            run_command(
                sandbox, "git", "-C", PROJECT, "diff", baseline, "--", "cart.py"
            )
        )
        run_command(
            sandbox,
            "git",
            "-C",
            PROJECT,
            "diff",
            "--exit-code",
            baseline,
            "--",
            "test_cart.py",
        )
        print(
            run_command(sandbox, "python3", "-m", "unittest", "discover", "-s", PROJECT)
        )
        run_command(
            sandbox,
            "python3",
            "-c",
            "import sys; sys.path.insert(0, sys.argv[1]); from cart import total; "
            "assert total([]) == 0 and total([3, -1, 4]) == 6",
            PROJECT,
        )
    finally:
        sandbox.terminate(wait=True)


if __name__ == "__main__":
    main()
