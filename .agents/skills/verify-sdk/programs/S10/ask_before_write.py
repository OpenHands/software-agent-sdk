"""A PreToolUse hook defers a file write until the caller approves its action."""

from sdk_verify import emit, make_llm, run_paths

from openhands.sdk import Agent, Conversation, Tool
from openhands.sdk.conversation.state import ConversationState
from openhands.sdk.hooks import HookConfig, HookDefinition, HookMatcher
from openhands.sdk.security.confirmation_policy import NeverConfirm
from openhands.tools.file_editor import FileEditorTool


workspace = run_paths()["workspace"]
target = workspace / "notes.txt"
llm = make_llm(
    [
        {
            "tool": "file_editor",
            "args": {"command": "create", "path": str(target), "file_text": "approved"},
        },
        {"finish": "done"},
    ]
)
ask = HookDefinition(command="""echo '{"decision":"ask","reason":"Review this"}'""")
conversation = Conversation(
    agent=Agent(llm=llm, tools=[Tool(name=FileEditorTool.name)]),
    workspace=str(workspace),
    hook_config=HookConfig(
        pre_tool_use=[HookMatcher(matcher="file_editor", hooks=[ask])]
    ),
    visualizer=None,
)
try:
    conversation.set_confirmation_policy(NeverConfirm())
    conversation.send_message("Create notes.txt.")
    conversation.run(hook_approvals=[])
    state = conversation.state
    (action,) = ConversationState.get_unmatched_actions(state.active_branch())
    waiting = state.execution_status.value
    wrote_before_approval = target.exists()
    conversation.run(hook_approvals=["stale"])
    wrote_with_stale_id = target.exists()
    conversation.run(hook_approvals=[action.id])
    emit(
        {
            "waiting": waiting,
            "reason": action.hook_confirmation_reason,
            "wrote_before_approval": wrote_before_approval,
            "wrote_with_stale_id": wrote_with_stale_id,
            "contents": target.read_text() if target.exists() else None,
            "execution_status": state.execution_status.value,
        }
    )
finally:
    conversation.close()
