import os

import pytest

from openhands.tools.terminal.definition import TerminalAction
from openhands.tools.terminal.terminal import create_terminal_session


@pytest.mark.parametrize("terminal_type", ["tmux", "subprocess"])
def test_exit_code_top_level_completed(terminal_type):
    session = create_terminal_session(work_dir=os.getcwd(), terminal_type=terminal_type)
    session.initialize()
    try:
        obs = session.execute(TerminalAction(command="echo top-level"))
        assert obs.metadata.exit_code == 0
        assert obs.exit_code == 0
        assert obs.exit_code == obs.metadata.exit_code
    finally:
        session.close()


@pytest.mark.parametrize("terminal_type", ["tmux", "subprocess"])
def test_exit_code_top_level_soft_timeout(terminal_type):
    session = create_terminal_session(
        work_dir=os.getcwd(), no_change_timeout_seconds=1, terminal_type=terminal_type
    )
    session.initialize()
    try:
        # Leave enough time for polling and command-echo settling before exit.
        obs = session.execute(TerminalAction(command="sleep 10"))
        assert obs.metadata.exit_code == -1
        assert obs.exit_code == -1
        assert obs.exit_code == obs.metadata.exit_code
    finally:
        session.close()


@pytest.mark.parametrize("terminal_type", ["tmux", "subprocess"])
def test_exit_code_top_level_hard_timeout(terminal_type):
    session = create_terminal_session(work_dir=os.getcwd(), terminal_type=terminal_type)
    session.initialize()
    try:
        # Hard timeout should set exit_code to -1 as per schema docs
        obs = session.execute(TerminalAction(command="sleep 10", timeout=1.0))
        assert obs.metadata.exit_code == -1
        assert obs.exit_code == -1
        assert obs.exit_code == obs.metadata.exit_code
    finally:
        session.close()


@pytest.mark.parametrize(
    ("terminal_type", "expected_signal"), [("subprocess", "SIGINT"), ("tmux", None)]
)
def test_executor_interrupt_records_only_a_sent_signal(terminal_type, expected_signal):
    session = create_terminal_session(work_dir=os.getcwd(), terminal_type=terminal_type)
    session.initialize()
    try:
        running = session.execute(TerminalAction(command="read -r answer", timeout=0.3))
        assert running.exit_code == -1
        assert session.interrupt()
        result = session.execute(TerminalAction(command="", timeout=2))
        assert result.metadata.executor_signal_sent == expected_signal
        rendered = result.to_llm_content[0].text
        if expected_signal:
            assert f"[Executor sent {expected_signal}]" in rendered
        else:
            assert "[Executor sent " not in rendered

        normal = session.execute(
            TerminalAction(command="bash -c 'exit 143'", timeout=2)
        )
        assert normal.exit_code == 143
        assert normal.metadata.executor_signal_sent is None
    finally:
        session.close()
