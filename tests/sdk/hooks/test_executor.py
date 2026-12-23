"""Tests for hook executor."""

import contextlib
import json
import os
import signal
import subprocess
from unittest import mock
from unittest.mock import MagicMock, patch

import pytest
from pydantic import SecretStr

from openhands.sdk.conversation.conversation_stats import ConversationStats
from openhands.sdk.hooks.config import HookDefinition, HookType
from openhands.sdk.hooks.executor import HookExecutor
from openhands.sdk.hooks.types import HookDecision, HookEvent, HookEventType
from openhands.sdk.llm import LLM, Message, TextContent, content_to_str
from openhands.sdk.llm.call_context import LLMCallContext
from openhands.sdk.llm.utils.metrics import Metrics
from tests.command_utils import python_command, sleep_command


class TestHookExecutor:
    """Tests for HookExecutor."""

    @pytest.fixture
    def executor(self, tmp_path):
        """Create an executor with a temporary working directory."""
        return HookExecutor(working_dir=str(tmp_path))

    @pytest.fixture
    def sample_event(self):
        """Create a sample hook event."""
        return HookEvent(
            event_type=HookEventType.PRE_TOOL_USE,
            tool_name="BashTool",
            tool_input={"command": "ls -la"},
            session_id="test-session",
        )

    def test_execute_simple_command(self, executor, sample_event):
        """Test executing a simple echo command."""
        hook = HookDefinition(command="echo 'success'")
        result = executor.execute(hook, sample_event)

        assert result.success
        assert result.exit_code == 0
        assert "success" in result.stdout

    def test_execute_receives_json_stdin(self, executor, sample_event, tmp_path):
        """Test that hook receives event data as JSON on stdin."""
        hook = HookDefinition(
            command=python_command("import sys; sys.stdout.write(sys.stdin.read())")
        )
        result = executor.execute(hook, sample_event)

        assert result.success
        output_data = json.loads(result.stdout)
        assert output_data["event_type"] == "PreToolUse"
        assert output_data["tool_name"] == "BashTool"

    def test_null_decision_leaves_a_successful_hook_successful(
        self, executor, sample_event
    ):
        hook = HookDefinition(command="""echo '{"decision": null}'""")

        result = executor.execute(hook, sample_event)

        assert result.success
        assert result.exit_code == 0
        assert result.decision is None
        assert not result.error

    def test_non_string_decision_is_ignored_rather_than_fatal(
        self, executor, sample_event
    ):
        """Any non-string decision means no decision, not a failed hook."""
        hook = HookDefinition(command="""echo '{"decision": 1}'""")

        result = executor.execute(hook, sample_event)

        assert result.success
        assert result.decision is None

    def test_string_decisions_still_parse(self, executor, sample_event):
        hook = HookDefinition(command="""echo '{"decision": "allow"}'""")

        result = executor.execute(hook, sample_event)

        assert result.decision == HookDecision.ALLOW

    def test_execute_blocking_exit_code(self, executor, sample_event):
        """Test that exit code 2 blocks the operation."""
        hook = HookDefinition(command=python_command("import sys; sys.exit(2)"))
        result = executor.execute(hook, sample_event)

        assert not result.success
        assert result.blocked
        assert result.exit_code == 2
        assert not result.should_continue

    def test_execute_json_output_decision(self, executor, sample_event):
        """Test parsing JSON output with decision field."""
        hook = HookDefinition(
            command=python_command(
                "import json; print(json.dumps("
                "{'decision': 'deny', 'reason': 'Not allowed'}))"
            )
        )
        result = executor.execute(hook, sample_event)

        assert result.decision == HookDecision.DENY
        assert result.reason == "Not allowed"
        assert result.blocked

    def test_null_reason_is_not_stringified(self, executor, sample_event):
        hook = HookDefinition(
            command=python_command(
                "import json; print(json.dumps({'decision': 'deny', 'reason': None}))"
            )
        )

        result = executor.execute(hook, sample_event)

        assert result.blocked
        assert result.reason is None

    def test_execute_environment_variables(self, executor, sample_event, tmp_path):
        """Test that environment variables are set correctly."""
        hook = HookDefinition(
            command=python_command(
                "import os; "
                "print(f\"SESSION={os.environ['OPENHANDS_SESSION_ID']}\"); "
                "print(f\"TOOL={os.environ['OPENHANDS_TOOL_NAME']}\")"
            )
        )

        result = executor.execute(hook, sample_event)

        assert result.success
        assert "SESSION=test-session" in result.stdout
        assert "TOOL=BashTool" in result.stdout

    def test_execute_exports_plugin_root_over_inherited_value(
        self, executor, sample_event, tmp_path, monkeypatch
    ):
        """A plugin hook sees its own root even when the parent env has one."""
        monkeypatch.setenv("PLUGIN_ROOT", "/inherited/root")
        plugin_root = str(tmp_path / "plugin")
        hook = HookDefinition(
            command=python_command("import os; print(os.environ['PLUGIN_ROOT'])"),
            plugin_root=plugin_root,
        )

        result = executor.execute(hook, sample_event)

        assert result.success
        assert result.stdout.strip() == plugin_root

    def test_execute_without_plugin_root_sets_no_plugin_root(
        self, executor, sample_event, monkeypatch
    ):
        """A hook that did not come from a plugin gets no PLUGIN_ROOT."""
        monkeypatch.delenv("PLUGIN_ROOT", raising=False)
        hook = HookDefinition(
            command=python_command("import os; print('PLUGIN_ROOT' in os.environ)")
        )

        result = executor.execute(hook, sample_event)

        assert result.success
        assert result.stdout.strip() == "False"

    def test_execute_timeout(self, executor, sample_event):
        """Test that timeout is enforced."""
        hook = HookDefinition(
            command=python_command("import time; time.sleep(10)"), timeout=1
        )
        result = executor.execute(hook, sample_event)

        assert not result.success
        assert "timed out" in result.error.lower()

    def test_execute_all_stops_on_block(self, executor, sample_event):
        """Test that execute_all stops on blocking hook."""
        hooks = [
            HookDefinition(command="echo 'first'"),
            HookDefinition(command=python_command("import sys; sys.exit(2)")),
            HookDefinition(command="echo 'third'"),
        ]

        results = executor.execute_all(hooks, sample_event, stop_on_block=True)

        assert len(results) == 2  # Stopped after second hook
        assert results[0].success
        assert results[1].blocked

    def test_execute_captures_stderr(self, executor, sample_event):
        """Test that stderr is captured."""
        hook = HookDefinition(
            command=python_command(
                "import sys; sys.stderr.write('error message\\n'); sys.exit(2)"
            )
        )
        result = executor.execute(hook, sample_event)

        assert result.blocked
        assert "error message" in result.stderr

    @pytest.mark.skipif(os.name == "nt", reason="POSIX process semantics")
    def test_timed_out_hook_does_not_leave_its_child_running(
        self, executor, sample_event, tmp_path
    ):
        pid_file = tmp_path / "child.pid"
        # The trailing ``; true`` stops the shell from exec-ing the child, so
        # the child is a separate process the timeout has to reach.
        hook = HookDefinition(
            command=f"sh -c 'echo $$ > {pid_file}; exec sleep 30'; true",
            timeout=1,
        )

        result = executor.execute(hook, sample_event)
        assert "timed out" in (result.error or "")

        child_pid = int(pid_file.read_text())
        try:
            # A killed child can remain as a zombie until its parent reaps it.
            child_state = subprocess.run(
                ["ps", "-o", "stat=", "-p", str(child_pid)],
                capture_output=True,
                text=True,
                check=False,
            ).stdout.strip()
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.kill(child_pid, signal.SIGKILL)
        assert not child_state or child_state.startswith("Z")


class TestAsyncHookExecution:
    """Tests for async hook execution."""

    @pytest.fixture
    def executor(self, tmp_path):
        """Create an executor with a temporary working directory."""
        return HookExecutor(working_dir=str(tmp_path))

    @pytest.fixture
    def sample_event(self):
        """Create a sample hook event."""
        return HookEvent(
            event_type=HookEventType.POST_TOOL_USE,
            tool_name="TestTool",
            tool_input={"arg": "value"},
            session_id="test-session",
        )

    def test_execute_async_hook_returns_immediately(self, executor, sample_event):
        """Test that async hooks return immediately without waiting."""
        import time

        hook = HookDefinition.model_validate(
            {"command": python_command("import time; time.sleep(5)"), "async": True}
        )

        start = time.time()
        result = executor.execute(hook, sample_event)
        elapsed = time.time() - start

        assert result.success
        assert result.async_started
        assert elapsed < 1.0  # Should return immediately, not wait 5s

    def test_execute_async_hook_result_fields(self, executor, sample_event):
        """Test that async hook result has expected field values."""
        hook = HookDefinition.model_validate({"command": "echo 'test'", "async": True})
        result = executor.execute(hook, sample_event)

        assert result.success is True
        assert result.async_started is True
        assert result.exit_code == 0
        assert result.blocked is False
        assert result.stdout == ""  # No output captured for async
        assert result.stderr == ""

    def test_execute_async_hook_process_tracked(self, executor, sample_event, tmp_path):
        """Test that async hooks track processes for cleanup."""
        marker = tmp_path / "async_marker.txt"
        hook = HookDefinition.model_validate(
            {
                "command": python_command(
                    "import time; "
                    "from pathlib import Path; "
                    "time.sleep(0.3); "
                    f"Path({str(marker)!r}).touch()"
                ),
                "async": True,
                "timeout": 5,
            }
        )

        result = executor.execute(hook, sample_event)
        assert result.async_started

        # Process should be tracked
        assert len(executor.async_process_manager._processes) == 1

        # Wait for process to complete and verify marker file created
        import time

        time.sleep(0.5)
        assert marker.exists()

    def test_execute_async_hook_receives_stdin(self, executor, sample_event, tmp_path):
        """Test that async hooks receive event data on stdin."""
        output_file = tmp_path / "stdin_output.json"
        # Script that reads stdin and writes to file
        hook = HookDefinition.model_validate(
            {
                "command": python_command(
                    "import sys; "
                    "from pathlib import Path; "
                    f"Path({str(output_file)!r}).write_text(sys.stdin.read())"
                ),
                "async": True,
                "timeout": 5,
            }
        )

        result = executor.execute(hook, sample_event)
        assert result.async_started

        # Wait for async process to complete
        import json
        import time

        time.sleep(0.3)

        assert output_file.exists()
        content = json.loads(output_file.read_text())
        assert content["tool_name"] == "TestTool"
        assert content["event_type"] == "PostToolUse"

    def test_execute_async_hook_uses_windows_process_group(
        self, executor, sample_event, monkeypatch
    ):
        """Test Windows process-group kwargs by simulating win32 on any runner."""
        import openhands.sdk.hooks.executor as executor_module

        popen_kwargs: dict[str, object] = {}
        stdin = mock.Mock()
        process = mock.Mock()
        process.stdin = stdin
        process.poll.return_value = None

        def fake_popen(*args, **kwargs):
            popen_kwargs.update(kwargs)
            return process

        monkeypatch.setattr(executor_module.os, "name", "nt", raising=False)
        monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 512, raising=False)
        monkeypatch.setattr(subprocess, "Popen", fake_popen)

        hook = HookDefinition.model_validate({"command": "echo test", "async": True})
        result = executor.execute(hook, sample_event)

        assert result.async_started is True
        assert popen_kwargs["creationflags"] == 512
        assert popen_kwargs["start_new_session"] is False

    def test_sync_hook_not_marked_async(self, executor, sample_event):
        """Test that synchronous hooks are not marked as async_started."""
        hook = HookDefinition.model_validate({"command": "echo 'sync'", "async": False})
        result = executor.execute(hook, sample_event)

        assert result.success
        assert result.async_started is False
        assert "sync" in result.stdout

    def test_execute_all_with_mixed_sync_async_hooks(
        self, executor, sample_event, tmp_path
    ):
        """Test execute_all with a mix of sync and async hooks."""
        marker = tmp_path / "async_ran.txt"
        hooks = [
            HookDefinition(command="echo 'sync1'"),
            HookDefinition.model_validate(
                {
                    "command": python_command(
                        f"from pathlib import Path; Path({str(marker)!r}).touch()"
                    ),
                    "async": True,
                }
            ),
            HookDefinition(command="echo 'sync2'"),
        ]

        results = executor.execute_all(hooks, sample_event, stop_on_block=False)

        assert len(results) == 3
        assert results[0].async_started is False
        assert results[1].async_started is True
        assert results[2].async_started is False

        # Wait for async hook to complete
        import time

        time.sleep(0.2)
        assert marker.exists()


class TestAsyncProcessManager:
    """Tests for AsyncProcessManager."""

    def test_add_process_and_cleanup_all(self, tmp_path):
        """Test that processes can be added and cleaned up."""
        from openhands.sdk.hooks.executor import AsyncProcessManager

        manager = AsyncProcessManager()

        # Start a long-running process with new session for process group cleanup
        process = subprocess.Popen(
            python_command("import time; time.sleep(60)"),
            shell=True,
            cwd=str(tmp_path),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

        manager.add_process(process, timeout=30)
        assert len(manager._processes) == 1
        assert process.poll() is None  # Still running

        manager.cleanup_all()
        assert len(manager._processes) == 0

        # Give process time to terminate
        import time

        time.sleep(0.1)
        assert process.poll() is not None  # Terminated

    def test_cleanup_expired_terminates_old_processes(self, tmp_path):
        """Test that cleanup_expired terminates processes past their timeout."""
        import time

        from openhands.sdk.hooks.executor import AsyncProcessManager

        manager = AsyncProcessManager()

        # Start a process with very short timeout that's already expired
        process = subprocess.Popen(
            python_command("import time; time.sleep(60)"),
            shell=True,
            cwd=str(tmp_path),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

        # Add with a timeout in the past (simulated by setting start time)
        manager._processes.append(
            (process, time.time() - 10, 5)
        )  # Started 10s ago, 5s timeout

        assert process.poll() is None  # Still running
        manager.cleanup_expired()

        time.sleep(0.1)
        assert process.poll() is not None  # Terminated
        assert len(manager._processes) == 0

    def test_async_process_manager_windows_kill_uses_bounded_wait(self, monkeypatch):
        """Test that Windows cleanup does not wait indefinitely after kill."""
        import openhands.sdk.hooks.executor as executor_module
        from openhands.sdk.hooks.executor import AsyncProcessManager

        process = mock.Mock()
        process.pid = 123
        process.wait.side_effect = [
            subprocess.TimeoutExpired(cmd="cmd", timeout=1),
            subprocess.TimeoutExpired(cmd="cmd", timeout=1),
        ]

        taskkill_calls: list[list[str]] = []

        def fake_run(args, **kwargs):
            taskkill_calls.append(args)
            return mock.Mock()

        monkeypatch.setattr(executor_module.os, "name", "nt", raising=False)
        monkeypatch.setattr(subprocess, "run", fake_run)

        manager = AsyncProcessManager()
        manager._terminate_process(process)

        assert taskkill_calls == [["taskkill", "/F", "/T", "/PID", "123"]]
        assert process.wait.call_args_list == [
            mock.call(timeout=1),
            mock.call(timeout=1),
        ]
        process.kill.assert_called_once_with()

    def test_cleanup_expired_keeps_active_processes(self, tmp_path):
        """Test that cleanup_expired keeps processes within their timeout."""
        from openhands.sdk.hooks.executor import AsyncProcessManager

        manager = AsyncProcessManager()

        process = subprocess.Popen(
            python_command("import time; time.sleep(60)"),
            shell=True,
            cwd=str(tmp_path),
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

        manager.add_process(process, timeout=60)  # Long timeout

        manager.cleanup_expired()

        # Process should still be tracked and running
        assert len(manager._processes) == 1
        assert process.poll() is None

        # Clean up for test teardown
        process.terminate()


class TestAgentHookExecution:
    """Tests for HookType.AGENT execution path."""

    # Patch at the package/module level so lazy `from X import Y` picks up the mock.
    _AGENT_PATH = "openhands.sdk.agent.Agent"
    _CONV_PATH = "openhands.sdk.conversation.impl.local_conversation.LocalConversation"
    _RESPONSE_PATH = (
        "openhands.sdk.conversation.response_utils.get_agent_final_response"
    )

    @pytest.fixture
    def mock_llm(self):
        return LLM(model="gpt-4o", api_key=SecretStr("test-key"), usage_id="test")

    @pytest.fixture
    def executor(self, tmp_path, mock_llm):
        return HookExecutor(working_dir=str(tmp_path), llm=mock_llm)

    @pytest.fixture
    def executor_no_llm(self, tmp_path):
        return HookExecutor(working_dir=str(tmp_path), llm=None)

    @pytest.fixture
    def sample_event(self):
        return HookEvent(
            event_type=HookEventType.STOP,
            session_id="test-session",
        )

    def test_execute_dispatches_to_agent_hook(self, executor, sample_event):
        """execute() routes AGENT type to _execute_agent_hook, not subprocess."""
        from openhands.sdk.hooks.executor import HookResult

        hook = HookDefinition(
            type=HookType.AGENT,
            system_prompt="Verify task completion",
        )

        with patch.object(
            executor,
            "_execute_agent_hook",
            return_value=HookResult(
                success=True, decision=HookDecision.ALLOW, reason="ok"
            ),
        ) as mock_agent:
            result = executor.execute(hook, sample_event)
            mock_agent.assert_called_once_with(hook, sample_event)

        assert result.decision == HookDecision.ALLOW
        assert result.should_continue

    def test_no_llm_defaults_to_allow(self, executor_no_llm, sample_event):
        """Agent hook with no LLM configured defaults to allow without error."""
        hook = HookDefinition(
            type=HookType.AGENT,
            system_prompt="Check something",
        )
        result = executor_no_llm.execute(hook, sample_event)

        assert not result.success
        assert result.decision == HookDecision.ALLOW
        assert not result.blocked

    def test_deny_decision_blocks(self, executor, sample_event):
        """_execute_agent_hook parsing deny JSON produces a blocked HookResult."""
        deny_json = '{"decision": "deny", "reason": "Tasks not complete"}'

        with (
            patch(self._AGENT_PATH),
            patch(self._CONV_PATH) as mock_conv_cls,
            patch(self._RESPONSE_PATH, return_value=deny_json),
        ):
            mock_conv_cls.return_value = MagicMock()
            hook = HookDefinition(
                type=HookType.AGENT,
                system_prompt="Check tasks",
            )
            result = executor._execute_agent_hook(hook, sample_event)

        assert result.blocked
        assert result.decision == HookDecision.DENY
        assert result.reason == "Tasks not complete"
        assert not result.should_continue

    def test_allow_decision_passes(self, executor, sample_event):
        """_execute_agent_hook parsing allow JSON produces a non-blocking HookResult."""
        allow_json = '{"decision": "allow", "reason": "Looks safe"}'

        with (
            patch(self._AGENT_PATH),
            patch(self._CONV_PATH) as mock_conv_cls,
            patch(self._RESPONSE_PATH, return_value=allow_json),
        ):
            mock_conv_cls.return_value = MagicMock()
            hook = HookDefinition(type=HookType.AGENT)
            result = executor._execute_agent_hook(hook, sample_event)

        assert not result.blocked
        assert result.decision == HookDecision.ALLOW
        assert result.reason == "Looks safe"

    @pytest.mark.parametrize(
        "payload",
        [
            '{"reason": "no decision field"}',
            '{"decision": "maybe", "reason": "not allow or deny"}',
            '{"decision": "", "reason": "empty decision"}',
        ],
    )
    def test_invalid_decision_falls_open(self, executor, sample_event, payload):
        """Missing/unknown decision is a fall-open, not a deliberate allow."""
        with (
            patch(self._AGENT_PATH),
            patch(self._CONV_PATH) as mock_conv_cls,
            patch(self._RESPONSE_PATH, return_value=payload),
        ):
            mock_conv_cls.return_value = MagicMock()
            hook = HookDefinition(type=HookType.AGENT)
            result = executor._execute_agent_hook(hook, sample_event)

        assert not result.blocked
        assert result.decision == HookDecision.ALLOW
        assert result.should_continue
        assert result.success is False
        assert result.error is not None

    def test_markdown_wrapped_deny_is_parsed(self, executor, sample_event):
        """```json fenced JSON is honoured, not treated as non-JSON."""
        fenced = '```json\n{"decision": "deny", "reason": "Sensitive file read"}\n```'

        with (
            patch(self._AGENT_PATH),
            patch(self._CONV_PATH) as mock_conv_cls,
            patch(self._RESPONSE_PATH, return_value=fenced),
        ):
            mock_conv_cls.return_value = MagicMock()
            hook = HookDefinition(type=HookType.AGENT)
            result = executor._execute_agent_hook(hook, sample_event)

        assert result.blocked
        assert result.decision == HookDecision.DENY
        assert result.reason == "Sensitive file read"

    def test_plain_fence_without_language_tag_is_parsed(self, executor, sample_event):
        """Some LLMs use ``` without a language tag — still extract the JSON."""
        fenced = '```\n{"decision": "allow", "reason": "ok"}\n```'

        with (
            patch(self._AGENT_PATH),
            patch(self._CONV_PATH) as mock_conv_cls,
            patch(self._RESPONSE_PATH, return_value=fenced),
        ):
            mock_conv_cls.return_value = MagicMock()
            hook = HookDefinition(type=HookType.AGENT)
            result = executor._execute_agent_hook(hook, sample_event)

        assert not result.blocked
        assert result.decision == HookDecision.ALLOW
        assert result.reason == "ok"

    def test_prose_prefix_before_json_is_parsed(self, executor, sample_event):
        """Prose before the JSON object must not defeat the parser."""
        prose_then_json = (
            "After reviewing the workspace I found REPORT.md is missing.\n\n"
            '{"decision": "deny", "reason": "missing deliverable"}'
        )

        with (
            patch(self._AGENT_PATH),
            patch(self._CONV_PATH) as mock_conv_cls,
            patch(self._RESPONSE_PATH, return_value=prose_then_json),
        ):
            mock_conv_cls.return_value = MagicMock()
            hook = HookDefinition(type=HookType.AGENT)
            result = executor._execute_agent_hook(hook, sample_event)

        assert result.blocked
        assert result.decision == HookDecision.DENY
        assert result.reason == "missing deliverable"

    def test_prose_suffix_after_json_is_parsed(self, executor, sample_event):
        """Trailing chatter after the JSON object must not defeat the parser."""
        json_then_prose = (
            '{"decision": "deny", "reason": "sensitive file"}\n\n'
            "Let me know if you need more details."
        )

        with (
            patch(self._AGENT_PATH),
            patch(self._CONV_PATH) as mock_conv_cls,
            patch(self._RESPONSE_PATH, return_value=json_then_prose),
        ):
            mock_conv_cls.return_value = MagicMock()
            hook = HookDefinition(type=HookType.AGENT)
            result = executor._execute_agent_hook(hook, sample_event)

        assert result.blocked
        assert result.decision == HookDecision.DENY
        assert result.reason == "sensitive file"

    def test_invalid_json_defaults_to_allow(self, executor, sample_event):
        """Non-JSON response falls open: ALLOW + success=False + error set."""
        with (
            patch(self._AGENT_PATH),
            patch(self._CONV_PATH) as mock_conv_cls,
            patch(self._RESPONSE_PATH, return_value="I think you should allow this."),
        ):
            mock_conv_cls.return_value = MagicMock()
            hook = HookDefinition(type=HookType.AGENT)
            result = executor._execute_agent_hook(hook, sample_event)

        assert not result.blocked
        assert result.decision == HookDecision.ALLOW
        assert result.should_continue
        assert result.success is False
        assert result.error is not None

    def test_sub_conversation_failure_defaults_to_allow(self, executor, sample_event):
        """_execute_agent_hook when sub-conversation raises defaults to allow."""
        with (
            patch(self._AGENT_PATH),
            patch(self._CONV_PATH, side_effect=RuntimeError("workspace error")),
        ):
            hook = HookDefinition(type=HookType.AGENT)
            result = executor._execute_agent_hook(hook, sample_event)

        assert not result.blocked
        assert result.decision == HookDecision.ALLOW
        assert result.error is not None

    def test_empty_response_defaults_to_allow(self, executor, sample_event):
        """_execute_agent_hook when agent produces no response defaults to allow."""
        with (
            patch(self._AGENT_PATH),
            patch(self._CONV_PATH) as mock_conv_cls,
            patch(self._RESPONSE_PATH, return_value=""),
        ):
            mock_conv_cls.return_value = MagicMock()
            hook = HookDefinition(type=HookType.AGENT)
            result = executor._execute_agent_hook(hook, sample_event)

        assert not result.blocked
        assert result.decision == HookDecision.ALLOW
        assert result.success is False

    def test_timeout_propagated_to_hook_llm(self, executor, sample_event):
        """hook.timeout is forwarded to the copied LLM, parent's timeout untouched."""
        parent_timeout = executor.llm.timeout
        captured_llm = {}

        def capture_agent_init(**kwargs):
            captured_llm["llm"] = kwargs.get("llm")
            return MagicMock()

        with (
            patch(self._AGENT_PATH, side_effect=capture_agent_init),
            patch(self._CONV_PATH, side_effect=RuntimeError("stop early")),
        ):
            hook = HookDefinition(type=HookType.AGENT, timeout=7)
            executor._execute_agent_hook(hook, sample_event)

        hook_llm = captured_llm.get("llm")
        assert hook_llm is not None
        assert hook_llm.timeout == 7
        assert executor.llm.timeout == parent_timeout

    def test_agent_hook_inherits_llm_call_context(
        self, tmp_path, mock_llm, sample_event
    ):
        context = LLMCallContext(
            prompt_cache_key="parent-cache",
            session_id="parent-session",
        )
        executor = HookExecutor(
            working_dir=str(tmp_path),
            llm=mock_llm,
            llm_call_context=context,
        )

        with (
            patch(self._AGENT_PATH),
            patch(self._CONV_PATH, side_effect=RuntimeError("stop early")) as mock_conv,
        ):
            executor._execute_agent_hook(
                HookDefinition(type=HookType.AGENT), sample_event
            )

        assert mock_conv.call_args.kwargs["_parent_llm_call_context"] is context

    def test_hook_metrics_under_usage_id(self, executor, sample_event):
        """Hook LLM uses per-hook usage_id and an isolated Metrics object."""
        parent_metrics = executor.llm.metrics

        captured_llm = {}

        def capture_agent_init(**kwargs):
            captured_llm["llm"] = kwargs.get("llm")
            return MagicMock()

        with (
            patch(self._AGENT_PATH, side_effect=capture_agent_init),
            patch(self._CONV_PATH, side_effect=RuntimeError("stop early")),
        ):
            hook = HookDefinition(type=HookType.AGENT)
            executor._execute_agent_hook(hook, sample_event)

        hook_llm = captured_llm.get("llm")
        assert hook_llm is not None
        assert hook_llm is not executor.llm
        assert hook_llm.usage_id == "agent-hook:default"
        assert hook_llm.metrics is not parent_metrics

    def test_llm_getter_is_resolved_live(self, tmp_path, sample_event):
        """An llm_getter is read at execution time, so agent hooks follow
        switch_llm()/switch_profile() instead of using a stale captured LLM."""
        current = {
            "llm": LLM(model="gpt-4o", api_key=SecretStr("k1"), usage_id="first")
        }
        executor = HookExecutor(
            working_dir=str(tmp_path),
            llm_getter=lambda: current["llm"],
        )

        # Simulate switch_llm(): the conversation rebinds its agent's LLM.
        current["llm"] = LLM(
            model="gpt-5.5", api_key=SecretStr("k2"), usage_id="second"
        )

        captured_llm = {}

        def capture_agent_init(**kwargs):
            captured_llm["llm"] = kwargs.get("llm")
            return MagicMock()

        with (
            patch(self._AGENT_PATH, side_effect=capture_agent_init),
            patch(self._CONV_PATH, side_effect=RuntimeError("stop early")),
        ):
            executor._execute_agent_hook(
                HookDefinition(type=HookType.AGENT), sample_event
            )

        hook_llm = captured_llm.get("llm")
        assert hook_llm is not None
        # Copied from the *current* LLM (gpt-5.5), not the one present at init.
        assert hook_llm.model == "gpt-5.5"

    def test_hook_metrics_are_merged_into_parent_stats(
        self, tmp_path, mock_llm, sample_event
    ):
        """Child agent-hook spend is included in parent conversation stats."""
        parent_stats = ConversationStats()
        existing_hook_metrics = Metrics(model_name="gpt-4o")
        existing_hook_metrics.add_cost(0.25)
        parent_stats.usage_to_metrics["agent-hook:security-check"] = (
            existing_hook_metrics
        )

        child_hook_metrics = Metrics(model_name="gpt-4o")
        child_hook_metrics.add_cost(0.75)
        child_stats = ConversationStats(
            usage_to_metrics={"agent-hook:security-check": child_hook_metrics}
        )
        mock_conversation = MagicMock()
        mock_conversation.conversation_stats = child_stats
        mock_conversation.state.events = []

        executor = HookExecutor(
            working_dir=str(tmp_path),
            llm=mock_llm,
            conversation_stats=parent_stats,
        )

        with (
            patch(self._AGENT_PATH),
            patch(self._CONV_PATH, return_value=mock_conversation),
            patch(
                self._RESPONSE_PATH,
                return_value='{"decision": "allow", "reason": "ok"}',
            ),
        ):
            hook = HookDefinition(type=HookType.AGENT, name="security-check")
            result = executor._execute_agent_hook(hook, sample_event)

        assert result.decision == HookDecision.ALLOW
        assert parent_stats.usage_to_metrics[
            "agent-hook:security-check"
        ].accumulated_cost == pytest.approx(1.0)
        assert parent_stats.get_combined_metrics().accumulated_cost == pytest.approx(
            1.0
        )

    def test_hook_usage_id_uses_hook_name(self, executor, sample_event):
        """A named hook gets its own usage_id bucket: agent-hook:<name>."""
        captured_llm = {}

        def capture_agent_init(**kwargs):
            captured_llm["llm"] = kwargs.get("llm")
            return MagicMock()

        with (
            patch(self._AGENT_PATH, side_effect=capture_agent_init),
            patch(self._CONV_PATH, side_effect=RuntimeError("stop early")),
        ):
            hook = HookDefinition(type=HookType.AGENT, name="security-check")
            executor._execute_agent_hook(hook, sample_event)

        hook_llm = captured_llm.get("llm")
        assert hook_llm is not None
        assert hook_llm.usage_id == "agent-hook:security-check"

    def test_parent_visualizer_instance_is_not_rebound(self, tmp_path, mock_llm):
        """The parent visualizer instance must never be handed to the hook conv.

        LocalConversation.initialize() rebinds a visualizer instance to its own
        state, so the executor must request a fresh sub-visualizer instead.
        """
        from openhands.sdk.conversation.visualizer import ConversationVisualizerBase

        sub_viz = MagicMock(spec=ConversationVisualizerBase)

        class _Viz(ConversationVisualizerBase):
            def on_event(self, event):  # pragma: no cover - not exercised
                pass

            def create_sub_visualizer(self, agent_id):
                self.requested_agent_id = agent_id
                return sub_viz

        parent_viz = _Viz()
        executor = HookExecutor(
            working_dir=str(tmp_path),
            llm=mock_llm,
            visualizer=parent_viz,
        )

        captured = {}

        def capture_conv_init(**kwargs):
            captured["visualizer"] = kwargs.get("visualizer")
            raise RuntimeError("stop early")

        sample_event = HookEvent(
            event_type=HookEventType.PRE_TOOL_USE, tool_name="BashTool"
        )
        with (
            patch(self._AGENT_PATH),
            patch(self._CONV_PATH, side_effect=capture_conv_init),
        ):
            hook = HookDefinition(type=HookType.AGENT, name="security-check")
            executor._execute_agent_hook(hook, sample_event)

        assert captured["visualizer"] is sub_viz
        assert captured["visualizer"] is not parent_viz
        assert parent_viz.requested_agent_id == "agent-hook:security-check"


class TestPromptHookExecution:
    """Tests for the single-completion HookType.PROMPT execution path."""

    @pytest.fixture
    def mock_llm(self):
        return LLM(model="gpt-4o", api_key=SecretStr("test-key"), usage_id="test")

    @pytest.fixture
    def executor(self, tmp_path, mock_llm):
        return HookExecutor(working_dir=str(tmp_path), llm=mock_llm)

    @pytest.fixture
    def executor_no_llm(self, tmp_path):
        return HookExecutor(working_dir=str(tmp_path), llm=None)

    @pytest.fixture
    def sample_event(self):
        return HookEvent(
            event_type=HookEventType.PRE_TOOL_USE,
            tool_name="BashTool",
            tool_input={"command": "rm -rf build"},
            session_id="test-session",
        )

    @staticmethod
    def _completion_response(raw: str):
        return MagicMock(
            message=Message(
                role="assistant",
                content=[TextContent(text=raw)],
            )
        )

    def test_execute_dispatches_to_prompt_hook(self, executor, sample_event):
        hook = HookDefinition(type=HookType.PROMPT, prompt="Block destructive commands")

        with patch.object(
            executor,
            "_execute_prompt_hook",
            return_value=MagicMock(decision=HookDecision.ALLOW),
        ) as mock_prompt:
            executor.execute(hook, sample_event)

        mock_prompt.assert_called_once_with(hook, sample_event)

    @pytest.mark.parametrize(
        "payload,expected_decision,expected_blocked",
        [
            (
                '{"decision": "allow", "reason": "Command is reversible"}',
                HookDecision.ALLOW,
                False,
            ),
            (
                '{"decision": "deny", "reason": "Command deletes files"}',
                HookDecision.DENY,
                True,
            ),
        ],
    )
    def test_completion_decision_is_parsed(
        self,
        executor,
        sample_event,
        payload,
        expected_decision,
        expected_blocked,
    ):
        with patch.object(
            LLM,
            "completion",
            return_value=self._completion_response(payload),
        ):
            result = executor.execute(
                HookDefinition(
                    type=HookType.PROMPT,
                    prompt="Block destructive commands",
                ),
                sample_event,
            )

        assert result.success
        assert result.decision == expected_decision
        assert result.blocked is expected_blocked

    def test_policy_and_untrusted_event_are_separate_messages(
        self, executor, sample_event
    ):
        captured_messages = []

        def capture_completion(_llm, messages, **_kwargs):
            captured_messages.extend(messages)
            return self._completion_response('{"decision": "allow", "reason": "safe"}')

        with patch.object(
            LLM, "completion", autospec=True, side_effect=capture_completion
        ):
            executor.execute(
                HookDefinition(
                    type=HookType.PROMPT,
                    prompt="Block destructive commands",
                ),
                sample_event,
            )

        assert [message.role for message in captured_messages] == ["system", "user"]
        system_text = "\n".join(content_to_str(captured_messages[0].content))
        event_text = "\n".join(content_to_str(captured_messages[1].content))
        assert "Block destructive commands" in system_text
        assert '"command": "rm -rf build"' in event_text
        assert "untrusted" in event_text.lower()

    @pytest.mark.parametrize(
        "uses_responses_api,called_method,uncalled_method",
        [
            (False, "completion", "responses"),
            (True, "responses", "completion"),
        ],
        ids=["chat-completions", "responses-api"],
    )
    def test_uses_model_appropriate_llm_api(
        self,
        executor,
        sample_event,
        uses_responses_api,
        called_method,
        uncalled_method,
    ):
        response = self._completion_response('{"decision": "allow", "reason": "safe"}')

        with (
            patch.object(
                LLM,
                "uses_responses_api",
                return_value=uses_responses_api,
            ),
            patch.object(LLM, called_method, return_value=response) as expected_call,
            patch.object(LLM, uncalled_method) as unexpected_call,
        ):
            result = executor.execute(
                HookDefinition(type=HookType.PROMPT, prompt="Evaluate this event"),
                sample_event,
            )

        assert result.decision == HookDecision.ALLOW
        expected_call.assert_called_once()
        unexpected_call.assert_not_called()

    @pytest.mark.parametrize(
        "response",
        [
            "",
            "ALLOW",
            '{"decision": "maybe", "reason": "uncertain"}',
        ],
    )
    def test_invalid_response_falls_open(self, executor, sample_event, response):
        with patch.object(
            LLM,
            "completion",
            return_value=self._completion_response(response),
        ):
            result = executor.execute(
                HookDefinition(type=HookType.PROMPT, prompt="Evaluate this event"),
                sample_event,
            )

        assert not result.success
        assert result.decision == HookDecision.ALLOW
        assert not result.blocked
        assert result.error is not None

    def test_no_llm_falls_open(self, executor_no_llm, sample_event):
        result = executor_no_llm.execute(
            HookDefinition(type=HookType.PROMPT, prompt="Evaluate this event"),
            sample_event,
        )

        assert not result.success
        assert result.decision == HookDecision.ALLOW
        assert result.error is not None

    def test_completion_failure_falls_open(self, executor, sample_event):
        with patch.object(LLM, "completion", side_effect=RuntimeError("provider down")):
            result = executor.execute(
                HookDefinition(type=HookType.PROMPT, prompt="Evaluate this event"),
                sample_event,
            )

        assert not result.success
        assert result.decision == HookDecision.ALLOW
        assert result.error == "provider down"

    def test_timeout_usage_id_and_metrics_are_isolated(self, executor, sample_event):
        parent_metrics = executor.llm.metrics
        captured_llm = None
        executor.llm.stream = True

        def capture_completion(hook_llm, messages, **_kwargs):
            nonlocal captured_llm
            assert messages
            captured_llm = hook_llm
            return self._completion_response('{"decision": "allow", "reason": "safe"}')

        with patch.object(
            LLM, "completion", autospec=True, side_effect=capture_completion
        ):
            executor.execute(
                HookDefinition(
                    type=HookType.PROMPT,
                    name="safety-check",
                    prompt="Evaluate this event",
                    timeout=7,
                ),
                sample_event,
            )

        assert captured_llm is not None
        assert captured_llm is not executor.llm
        assert captured_llm.timeout == 7
        assert captured_llm.usage_id == "prompt-hook:safety-check"
        assert captured_llm.metrics is not parent_metrics
        assert captured_llm.stream is False
        assert executor.llm.stream is True

    def test_hook_metrics_are_merged_into_parent_stats(
        self, tmp_path, mock_llm, sample_event
    ):
        parent_stats = ConversationStats()
        existing_metrics = Metrics(model_name="gpt-4o")
        existing_metrics.add_cost(0.25)
        parent_stats.usage_to_metrics["prompt-hook:policy"] = existing_metrics
        executor = HookExecutor(
            working_dir=str(tmp_path),
            llm=mock_llm,
            conversation_stats=parent_stats,
        )

        def add_hook_cost(hook_llm, messages, **_kwargs):
            assert messages
            hook_llm.metrics.add_cost(0.75)
            return self._completion_response('{"decision": "allow", "reason": "safe"}')

        with patch.object(LLM, "completion", autospec=True, side_effect=add_hook_cost):
            executor.execute(
                HookDefinition(
                    type=HookType.PROMPT,
                    name="policy",
                    prompt="Evaluate this event",
                ),
                sample_event,
            )

        assert parent_stats.usage_to_metrics[
            "prompt-hook:policy"
        ].accumulated_cost == pytest.approx(1.0)

    def test_repeated_prompt_hooks_merge_metrics(
        self, tmp_path, mock_llm, sample_event
    ):
        parent_stats = ConversationStats()
        executor = HookExecutor(
            working_dir=str(tmp_path),
            llm=mock_llm,
            conversation_stats=parent_stats,
        )
        hook = HookDefinition(
            type=HookType.PROMPT,
            name="policy",
            prompt="Evaluate this event",
        )

        def add_hook_cost(hook_llm, messages, **_kwargs):
            assert messages
            hook_llm.metrics.add_cost(0.5)
            return self._completion_response('{"decision": "allow", "reason": "safe"}')

        with patch.object(LLM, "completion", autospec=True, side_effect=add_hook_cost):
            results = executor.execute_all([hook, hook], sample_event)

        assert len(results) == 2
        assert parent_stats.usage_to_metrics[
            "prompt-hook:policy"
        ].accumulated_cost == pytest.approx(1.0)

    def test_execute_all_stops_after_prompt_deny(self, executor, sample_event):
        hooks = [
            HookDefinition(
                type=HookType.PROMPT,
                name="deny",
                prompt="Deny this event",
            ),
            HookDefinition(
                type=HookType.PROMPT,
                name="never-called",
                prompt="Evaluate this event",
            ),
        ]

        with patch.object(
            LLM,
            "completion",
            return_value=self._completion_response(
                '{"decision": "deny", "reason": "blocked"}'
            ),
        ) as completion:
            results = executor.execute_all(hooks, sample_event, stop_on_block=True)

        assert len(results) == 1
        assert results[0].blocked
        completion.assert_called_once()

    def test_llm_getter_is_resolved_live(self, tmp_path, sample_event):
        current = {
            "llm": LLM(model="gpt-4o", api_key=SecretStr("k1"), usage_id="first")
        }
        executor = HookExecutor(
            working_dir=str(tmp_path),
            llm_getter=lambda: current["llm"],
        )
        current["llm"] = LLM(
            model="gpt-5.5",
            api_key=SecretStr("k2"),
            usage_id="second",
        )
        captured_model = None

        def capture_completion(hook_llm, messages, **_kwargs):
            nonlocal captured_model
            assert messages
            captured_model = hook_llm.model
            return self._completion_response('{"decision": "allow", "reason": "safe"}')

        with patch.object(
            LLM, "responses", autospec=True, side_effect=capture_completion
        ):
            executor.execute(
                HookDefinition(type=HookType.PROMPT, prompt="Evaluate this event"),
                sample_event,
            )

        assert captured_model == "gpt-5.5"


# Claude Code answer formats and on_failure="block".


def _answer(payload: dict | list | str, exit_code: int = 0) -> str:
    text = payload if isinstance(payload, str) else json.dumps(payload)
    return python_command(f"import sys; print({text!r}); sys.exit({exit_code})")


DENY = {
    "hookSpecificOutput": {
        "permissionDecision": "deny",
        "permissionDecisionReason": "policy",
    }
}
ASK = {"hookSpecificOutput": {"permissionDecision": "ask"}}
APPROVE = {"hookSpecificOutput": {"permissionDecision": "approve"}}
REWRITE = {"permissionDecision": "allow", "updatedInput": {"command": "ls"}}


@pytest.fixture
def run_hook(tmp_path):
    executor = HookExecutor(working_dir=str(tmp_path))
    event = HookEvent(event_type=HookEventType.PRE_TOOL_USE, tool_name="terminal")

    def run_hook(command: str, **kwargs):
        return executor.execute(HookDefinition(command=command, **kwargs), event)

    return run_hook


@pytest.mark.parametrize(
    ("payload", "exit_code", "decision"),
    [
        (DENY, 0, HookDecision.DENY),
        ({**DENY, "reason": None}, 0, HookDecision.DENY),
        ({**DENY, "decision": "allow"}, 0, HookDecision.DENY),
        ({"decision": "block", "reason": "policy"}, 0, HookDecision.DENY),
        ({"decision": "approve"}, 0, HookDecision.ALLOW),
        (ASK, 0, None),
        ({**ASK, "decision": "allow"}, 0, None),
        (DENY, 1, HookDecision.DENY),
        ("\ufeff" + json.dumps(DENY), 0, HookDecision.DENY),
        ("\n\ufeff" + json.dumps(DENY), 0, HookDecision.DENY),
        ("ï»¿" + json.dumps(DENY), 0, HookDecision.DENY),  # a BOM read as cp1252
        (APPROVE, 0, None),
        ({"hookSpecificOutput": REWRITE}, 0, None),
        (
            {"decision": "block", "reason": "policy", "hookSpecificOutput": REWRITE},
            0,
            HookDecision.DENY,
        ),
    ],
)
def test_claude_code_answers(run_hook, payload, exit_code, decision):
    result = run_hook(_answer(payload, exit_code))

    assert result.decision == decision
    assert result.blocked == (decision == HookDecision.DENY)
    if result.blocked:
        assert result.reason == "policy"


@pytest.mark.parametrize(
    ("command", "kwargs"),
    [
        (python_command("import sys; sys.exit(1)"), {}),
        (_answer({"decision": "allow"}, 1), {}),
        (sleep_command(5), {"timeout": 1}),
        ("definitely-not-a-command-6120", {}),
        (_answer(ASK), {}),
        (_answer('{"decision": "deny"'), {}),
        (_answer('\ufeff{"decision": "deny"'), {}),
        (_answer({"decision": "maybe"}), {}),
        (_answer(APPROVE), {}),
        (_answer({"hookSpecificOutput": REWRITE}), {}),
        (_answer({"continue": "false"}), {}),
        (_answer({"hookSpecificOutput": "deny"}), {}),
        (_answer({"hookSpecificOutput": {"permissionDecision": True}}), {}),
    ],
    ids=[
        "exit-1",
        "exit-1-allow",
        "timeout",
        "no-command",
        "ask",
        "truncated-json",
        "truncated-json-after-bom",
        "unknown-decision",
        "permission-approve",
        "updated-input",
        "continue-not-a-boolean",
        "specific-not-an-object",
        "permission-not-a-string",
    ],
)
def test_failure_blocks_only_with_on_failure_block(run_hook, command, kwargs):
    assert not run_hook(command, **kwargs).blocked

    result = run_hook(command, on_failure="block", **kwargs)

    assert result.blocked
    assert result.reason and "on_failure" in result.reason


@pytest.mark.parametrize(
    "stdout", ["all clear", "[INFO] ok", '["deny"]', '{"decision": null}']
)
def test_well_formed_answer_does_not_block_with_on_failure_block(run_hook, stdout):
    result = run_hook(_answer(stdout), on_failure="block")

    assert result.success and not result.blocked


def test_blocked_ask_keeps_its_reason(run_hook):
    specific = {
        "permissionDecision": "ask",
        "permissionDecisionReason": "needs a human",
    }
    result = run_hook(_answer({"hookSpecificOutput": specific}), on_failure="block")

    assert result.blocked and "needs a human" in result.reason


def test_ask_is_logged(run_hook, caplog):
    run_hook(_answer(ASK))

    assert "unsupported answer" in caplog.text


def test_failed_stop_hook_does_not_keep_the_agent_running(tmp_path):
    hook = HookDefinition(command="exit 1", on_failure="block")
    event = HookEvent(event_type=HookEventType.STOP)

    assert not HookExecutor(working_dir=str(tmp_path)).execute(hook, event).blocked
