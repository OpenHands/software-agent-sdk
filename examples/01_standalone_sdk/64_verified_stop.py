"""Use a Stop hook to catch a regression before accepting a repair.

Run with `uv run python examples/01_standalone_sdk/64_verified_stop.py`.
TestLLM scripts two file edits so the example needs no key or network. The
first edit fixes a missing entry but changes an existing one. The verifier
reads the actual file on each Stop and returns the failing check to the agent.

Keep checks outside the editable workspace. This example only reads data.
For untrusted code, run tests in an isolated environment and obtain results
from a trusted runner. A hook is feedback, not a security boundary.
"""

import json
import os
import shlex
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory


def check_report(report: Path) -> list[str]:
    """Verify the requested addition and the previously working case."""
    try:
        counts = json.loads(report.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ["Write a valid JSON report."]
    if not isinstance(counts, dict):
        return ["The report must be a JSON object."]
    expected = {"apples": 2, "pears": 3}
    return [
        f"Expected {item} to have count {count}."
        for item, count in expected.items()
        if counts.get(item) != count
    ]


def stop_hook(report: Path) -> None:
    failures = check_report(report)
    if failures:
        feedback = " ".join(failures)
        print(json.dumps({"decision": "deny", "additionalContext": feedback}))
        raise SystemExit(2)


def demo() -> None:
    from openhands.sdk import Agent, LocalConversation, Message, TextContent, Tool
    from openhands.sdk.event import HookExecutionEvent, MessageEvent
    from openhands.sdk.hooks import HookConfig, HookDefinition, HookMatcher
    from openhands.sdk.llm import MessageToolCall
    from openhands.sdk.testing import TestLLM
    from openhands.tools.file_editor import FileEditorTool

    with TemporaryDirectory(prefix="verified stop ") as tmp:
        workspace = Path(tmp)
        report = workspace / "counts.json"
        original = '{"apples": 2}'
        regression = '{"apples": 1, "pears": 3}'
        repaired = '{"apples": 2, "pears": 3}'
        report.write_text(original, encoding="utf-8")

        def edit(call_id: str, before: str, after: str) -> Message:
            args = {
                "path": str(report),
                "command": "str_replace",
                "old_str": before,
                "new_str": after,
            }
            call = MessageToolCall(
                id=call_id,
                name=FileEditorTool.name,
                arguments=json.dumps(args),
                origin="completion",
            )
            return Message(role="assistant", tool_calls=[call])

        llm = TestLLM.from_messages(
            [
                edit("add", original, regression),
                Message(role="assistant", content=[TextContent(text="Added pears.")]),
                edit("repair", regression, repaired),
                Message(
                    role="assistant", content=[TextContent(text="Restored apples.")]
                ),
            ]
        )
        # The hook runs in a fresh process. Use this interpreter and absolute paths.
        cmd = [
            sys.executable,
            "-I",
            str(Path(__file__).resolve()),
            "--check",
            str(report),
        ]
        command = subprocess.list2cmdline(cmd) if os.name == "nt" else shlex.join(cmd)
        hooks = HookConfig(stop=[HookMatcher(hooks=[HookDefinition(command=command)])])
        conversation = LocalConversation(
            agent=Agent(llm=llm, tools=[Tool(name=FileEditorTool.name)]),
            workspace=tmp,
            hook_config=hooks,
            visualizer=None,
        )
        with closing(conversation):
            conversation.send_message(
                "Add three pears to counts.json. Keep the apples."
            )
            conversation.run()
            events = list(conversation.state.events)
            stops = [
                e
                for e in events
                if isinstance(e, HookExecutionEvent) and e.hook_event_type == "Stop"
            ]
            assert [e.exit_code for e in stops] == [2, 0]
            feedback = "Expected apples to have count 2."
            assert any(
                isinstance(e, MessageEvent)
                and e.source == "environment"
                and any(
                    isinstance(part, TextContent) and feedback in part.text
                    for part in e.llm_message.content
                )
                for e in events
            )
            assert not check_report(report)
            print("First Stop denied:", stops[0].additional_context)
            print("Second Stop accepted:", report.read_text(encoding="utf-8"))
            print("EXAMPLE_COST: 0.0")


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--check":
        stop_hook(Path(sys.argv[2]))
    else:
        demo()
