"""Exercise next-turn recovery over a real stdio ACP connection."""

import json
import sys

import pytest

from openhands.sdk import Conversation
from openhands.sdk.agent.acp_agent import ACPAgent
from openhands.sdk.conversation.exceptions import ConversationRunError
from openhands.sdk.conversation.state import ConversationExecutionStatus


_SERVER = """
import json
import sys

for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request["method"]
    params = request.get("params", {})
    with open(sys.argv[1], "a", encoding="utf-8") as log:
        print(json.dumps([method, params]), file=log)
    if method == "initialize":
        result = {"protocolVersion": 1, "agentCapabilities": {"loadSession": True}}
    elif method == "session/new":
        result = {"sessionId": "original-session"}
    elif method == "session/load":
        result = {}
    elif method == "session/prompt":
        if any("INTERRUPT" in block.get("text", "") for block in params["prompt"]):
            sys.exit(17)
        result = {"stopReason": "end_turn"}
    else:
        raise AssertionError(method)
    response = {"jsonrpc": "2.0", "id": request["id"], "result": result}
    print(json.dumps(response), flush=True)
"""


@pytest.mark.asyncio
@pytest.mark.parametrize("async_run", [False, True], ids=["sync", "async"])
async def test_recovers_after_acp_subprocess_exits_mid_prompt(tmp_path, async_run):
    request_log = tmp_path / "requests.jsonl"
    agent = ACPAgent(
        acp_command=[sys.executable, "-u", "-c", _SERVER, str(request_log)]
    )
    conversation = Conversation(agent=agent, workspace=str(tmp_path), visualizer=None)

    async def run():
        if async_run:
            await conversation.arun()
        else:
            conversation.run()

    try:
        conversation.send_message("INTERRUPT")
        with pytest.raises(ConversationRunError, match="Connection closed"):
            await run()
        assert conversation.state.execution_status == ConversationExecutionStatus.ERROR

        # Running again without a new message must not replay the failed turn.
        await run()
        conversation.send_message("RECOVER")
        await run()
        assert (
            conversation.state.execution_status == ConversationExecutionStatus.FINISHED
        )

        requests = [json.loads(line) for line in request_log.read_text().splitlines()]
        assert [method for method, _ in requests] == [
            "initialize",
            "session/new",
            "session/prompt",
            "initialize",
            "session/load",
            "session/prompt",
        ]
        assert requests[4][1]["sessionId"] == "original-session"
        assert requests[5][1]["sessionId"] == "original-session"
        assert requests[5][1]["prompt"][-1]["text"] == "RECOVER"
    finally:
        conversation.close()
