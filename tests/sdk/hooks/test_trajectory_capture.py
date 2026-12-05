import json
from contextlib import closing
from typing import Any
from uuid import uuid4

import pytest
from litellm import ModelResponse
from pydantic import SecretStr

from openhands.sdk import LLM, Agent, LocalConversation
from openhands.sdk.event.hook_execution import HookExecutionEvent
from openhands.sdk.hooks.config import HookConfig, HookDefinition, HookMatcher, HookType
from openhands.sdk.observability.trajectory_capture import use_ingress
from openhands.sdk.observability.trajectory_journal import Journal, model_input
from openhands.sdk.tool.builtins.finish import FinishTool


@pytest.mark.parametrize("phase", ["user_prompt_submit", "pre_tool_use"])
def test_agent_hook_captures_only_the_owned_child(tmp_path, monkeypatch, phase):
    conversation_id = uuid4()
    spool = tmp_path / "shadow"
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_IDS", str(conversation_id))
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_SHADOW_SPOOL", str(spool))
    monkeypatch.setenv("OPENHANDS_TRAJECTORY_WITNESS_SPOOL", str(tmp_path / "witness"))
    hook_prompt = "Compare the hook event with the policy and return a verdict."
    hook = HookDefinition(type=HookType.AGENT, system_prompt=hook_prompt)
    config = HookConfig.model_validate({phase: [HookMatcher(hooks=[hook])]})
    child_inputs = []
    hook_events = []

    def provider(**kwargs):
        messages = kwargs["messages"]
        message: dict[str, Any] = {"role": "assistant"}
        if hook_prompt in repr(messages[0]):
            child_inputs.append(messages)
            message["content"] = '{"decision":"allow","reason":"policy passes"}'
            finish_reason = "stop"
        else:
            finish_reason = "tool_calls"
            message["tool_calls"] = [
                {
                    "id": "finish-call",
                    "type": "function",
                    "function": {
                        "name": FinishTool.name,
                        "arguments": json.dumps({"message": "parent done"}),
                    },
                }
            ]
        return ModelResponse(
            id="provider-response",
            model="gpt-4o",
            choices=[{"index": 0, "message": message, "finish_reason": finish_reason}],
        )

    monkeypatch.setattr("openhands.sdk.llm.llm.litellm_completion", provider)
    for session, prompt in (
        (conversation_id, "enrolled parent"),
        (uuid4(), "private control"),
    ):
        llm = LLM(model="gpt-4o", api_key=SecretStr("local-test"), stream=False)
        with closing(
            LocalConversation(
                agent=Agent(llm=llm),
                workspace=tmp_path,
                conversation_id=session,
                hook_config=config,
                visualizer=None,
            )
        ) as conversation:
            with use_ingress("parent-ingress"):
                conversation.send_message(prompt)
                conversation.run()
            (hook_event,) = (
                event
                for event in conversation.state.events
                if isinstance(event, HookExecutionEvent)
            )
            assert hook_event.success and hook_event.reason == "policy passes"
            hook_events.append(hook_event)

    assert len(child_inputs) == 2
    assert {path.name for path in spool.glob("*.sqlite3")} == {
        f"{conversation_id}.sqlite3"
    }
    records = []
    payloads = {}
    with Journal(spool, str(conversation_id)).read() as (_, items):
        for record, new_payloads in items:
            records.append(record)
            payloads.update(new_payloads)

    (start,) = (record for record in records if record.kind == "operation_start")
    (link,) = (record for record in records if record.kind == "child_operation")
    (end,) = (record for record in records if record.kind == "operation_end")
    operation_id = start.data["operation_id"]
    assert start.data["operation"] == "agent_hook"
    assert start.data["expected_provider"] is False
    assert start.data["action_id"] == hook_events[0].action_id
    assert (start.run_id is not None) == (phase == "pre_tool_use")
    assert link.run_id == start.run_id == end.run_id
    assert link.data["operation_id"] == end.data["operation_id"] == operation_id
    assert end.data["status"] == "completed"
    child = [
        record
        for record in records
        if record.data.get("child_operation_id") == operation_id
    ]
    assert all(
        record.data["child_conversation_id"] == link.data["child_id"]
        for record in child
    )
    assert all("ingress_ref" not in record.data for record in child)
    assert child[-1].kind == "child_operation_end"
    assert child[-1].data["status"] == "completed"
    assert records.index(start) < records.index(link) < records.index(child[0])
    assert records.index(child[-1]) < records.index(end)
    (child_run,) = (record for record in child if record.kind == "run_start")
    (attempt,) = (record for record in child if record.kind == "attempt_start")
    assert attempt.run_id == child_run.run_id != start.run_id
    assert attempt.data.get("operation_id") is None
    inputs = model_input(
        attempt.data, tuple(payloads[ref] for ref in attempt.data["payload_refs"])
    )
    assert inputs["messages"] == child_inputs[0]
    assert "private control" not in repr(payloads)
