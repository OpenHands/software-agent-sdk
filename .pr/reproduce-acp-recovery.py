"""Run with `uv run python .pr/reproduce-acp-recovery.py` and authenticated agy."""

import asyncio
import os
import signal
from pathlib import Path
from tempfile import TemporaryDirectory

from openhands.sdk import Conversation
from openhands.sdk.agent.acp_agent import ACPAgent
from openhands.sdk.conversation.exceptions import ConversationRunError


async def main() -> None:
    with TemporaryDirectory() as workspace:
        agent = ACPAgent(acp_command=["agy", "acp"], acp_model="gemini-4-neon")
        try:
            conversation = Conversation(agent=agent, workspace=str(Path(workspace)))
            conversation.send_message("Reply exactly READY without calling any tools.")
            await conversation.arun()
            assert conversation.state.execution_status.value == "finished"
            process = agent._process
            assert process is not None
            session_id = agent._session_id
            assert session_id is not None
            print(f"Warm-up finished, ACP pid={process.pid}", flush=True)

            # Fault injection: kill only this test's child, not the shared backend.
            os.kill(process.pid, signal.SIGKILL)
            conversation.send_message("Reply exactly INTERRUPTED without tools.")
            try:
                await conversation.arun()
            except ConversationRunError as exc:
                assert "Connection closed" in str(exc)
                print("Interrupted turn: Connection closed", flush=True)
            else:
                raise AssertionError("Expected interrupted turn to fail")

            conversation.send_message("Reply exactly RECOVERED without tools.")
            await conversation.arun()
            assert conversation.state.execution_status.value == "finished"
            assert agent._process is not None and agent._process.pid != process.pid
            assert agent._session_id == session_id, "ACP session was not restored"
            print(f"Recovery finished, new ACP pid={agent._process.pid}; same session")
        finally:
            agent.close()


if __name__ == "__main__":
    asyncio.run(main())
