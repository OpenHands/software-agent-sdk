"""A message sent with a sender-chosen `message_id`, then sent again.

Usage: message_id.py

A persisted conversation with a scripted agent (one `finish` per run) and a
UserPromptSubmit hook that adds context (`S10/hooks/add_context.sh`). The
program sends a message with `message_id=U` and reports the saved event's id
and hook context; sends `U` again with other text; sends one body twice
without an id; runs to `finished` and sends `U` once more; then reopens the
conversation from `persistence_dir` in a new object and sends `U` again.
Scripted: no model call is made.
"""

import uuid
from pathlib import Path

from sdk_verify import emit, make_llm, run_paths

from openhands.sdk import Agent, Conversation
from openhands.sdk.event import MessageEvent
from openhands.sdk.hooks import HookConfig, HookDefinition, HookMatcher


HOOKS = Path(__file__).resolve().parent.parent / "S10" / "hooks"
paths = run_paths()
store = paths["run"] / "message-id-store"
hook_config = HookConfig(
    user_prompt_submit=[
        HookMatcher(hooks=[HookDefinition(command=f"{HOOKS}/add_context.sh")])
    ]
)


def open_conversation(conversation_id=None):
    return Conversation(
        agent=Agent(llm=make_llm(script=[{"finish": "done"}]), tools=[]),
        workspace=str(paths["workspace"]),
        persistence_dir=str(store),
        conversation_id=conversation_id,
        hook_config=hook_config,
        visualizer=None,
        delete_on_close=False,
    )


def user_messages(conversation) -> list[MessageEvent]:
    with conversation.state:
        return [
            e
            for e in conversation.state.events
            if isinstance(e, MessageEvent) and e.source == "user"
        ]


def texts(conversation) -> list[str]:
    return [e.llm_message.content[0].text for e in user_messages(conversation)]


chosen = uuid.uuid4()
conversation = open_conversation()
cid = conversation.id
conversation.send_message("QA_S04_FIRST", message_id=chosen)
first = user_messages(conversation)[0]
saved_id = first.id
context = [c.text for c in first.extended_content]
last_user_message_id = conversation.state.last_user_message_id
conversation.send_message("QA_S04_RESENT_OTHER_TEXT", message_id=chosen)
after_resend = texts(conversation)
conversation.send_message("QA_S04_NO_ID")
conversation.send_message("QA_S04_NO_ID")
after_no_id = texts(conversation)
conversation.run()
status_after_run = conversation.state.execution_status.value
events_before = len(conversation.state.events)
conversation.send_message("QA_S04_AFTER_FINISH", message_id=chosen)
status_after_finished_resend = conversation.state.execution_status.value
events_after = len(conversation.state.events)
conversation.close()

reopened = open_conversation(cid)
reopened.send_message("QA_S04_AFTER_RELOAD", message_id=chosen)
after_reload = texts(reopened)
reopened.close()

emit(
    {
        "chosen": str(chosen),
        "saved_id_is_chosen": saved_id == str(chosen),
        "last_user_message_id_is_chosen": last_user_message_id == str(chosen),
        "hook_context": context,
        "after_resend": after_resend,
        "after_no_id": after_no_id,
        "status_after_run": status_after_run,
        "finished_resend_new_events": events_after - events_before,
        "status_after_finished_resend": status_after_finished_resend,
        "after_reload": after_reload,
    }
)
