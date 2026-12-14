import sys
from uuid import uuid4

import pytest

from openhands.sdk import Agent
from openhands.sdk.conversation import LocalConversation
from openhands.sdk.subagent.registry import _reset_registry_for_tests, register_agent
from openhands.sdk.trajectory.capture import bind_capture
from openhands.sdk.trajectory.journal import SPOOL_ENV
from openhands.tools.task.manager import TaskManager, TaskStatus
from tests.sdk.trajectory.support import (
    Provider,
    journals,
    llm,
    rows,
    text_reply,
)


pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="Trajectory capture is off on Windows"
)


def test_sub_agent_records_into_the_parent_journal(tmp_path, monkeypatch):
    spool = tmp_path / "spool"
    monkeypatch.setenv(SPOOL_ENV, str(spool))
    _reset_registry_for_tests()
    register_agent(
        name="answerer",
        factory_func=lambda sub_llm: Agent(llm=sub_llm, tools=[]),
        description="Answers.",
    )
    provider = Provider()
    provider.script(text_reply("child answer"))
    parent_id = uuid4()
    parent = LocalConversation(
        agent=Agent(llm=llm(provider), tools=[]),
        workspace=tmp_path / "workspace",
        conversation_id=parent_id,
        visualizer=None,
        delete_on_close=False,
    )
    manager = TaskManager()
    try:
        with bind_capture(parent):
            task = manager.start_task(
                prompt="Answer.", subagent_type="answerer", conversation=parent
            )
    finally:
        manager.close()
        parent.close()
        provider.close()
        _reset_registry_for_tests()

    assert task.status == TaskStatus.COMPLETED
    assert [path.name for path in spool.iterdir()] == [parent_id.hex]
    journal_rows = rows(journals(spool, parent_id)[0])
    (operation,) = [row for row in journal_rows if row["kind"] == "child_operation"]
    child = operation["data"]["child_conversation_id"]
    assert child == task.conversation_id.hex
    child_kinds = {
        row["kind"]
        for row in journal_rows
        if row["data"].get("conversation_id") == child
    }
    assert {"event", "run_start", "attempt_start", "attempt_end", "run_end"} <= (
        child_kinds
    )
    assert "capture_start" not in child_kinds
    (close,) = [row["data"] for row in journal_rows if row["kind"] == "child_close"]
    assert close["conversation_id"] == child
    assert close["execution_status"] == "finished"
    assert close["event_count"] > operation["data"]["initial_event_count"]
    assert close["sdk_metrics"]["response_entries"] == 1
    assert close["sdk_metrics"]["token_entries"] == 1
    assert journal_rows[-1]["kind"] == "capture_end"
