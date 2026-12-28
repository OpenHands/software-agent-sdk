"""Tabs in a command must reach the program unchanged."""

import platform
import re
import shutil

import pytest

from openhands.tools.terminal.definition import TerminalAction
from openhands.tools.terminal.terminal import create_terminal_session


if platform.system() == "Windows":
    pytest.skip("Bash readline behaviour", allow_module_level=True)

parametrize_terminal_types = pytest.mark.parametrize(
    "terminal_type", ["tmux", "subprocess"]
)


@pytest.fixture
def session(terminal_type, tmp_path):
    # A lone file is what completion would insert in place of a tab.
    (tmp_path / "only-file").touch()
    session = create_terminal_session(
        work_dir=str(tmp_path), terminal_type=terminal_type
    )
    session.initialize()
    yield session
    session.close()


def _run(session, command, **kwargs):
    return session.execute(TerminalAction(command=command, timeout=20, **kwargs))


@parametrize_terminal_types
@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("printf '%s' 'World\tAgain' | wc -c", "11"),
        ("printf '%s' 'World\t\t\tAgain' | wc -c", "13"),
        ("printf '%s' only\t'\t' | wc -c", "5"),
    ],
    ids=["one_tab", "several_tabs", "after_file_prefix"],
)
def test_tabs_are_kept_and_echo_is_removed(session, command, expected):
    obs = _run(session, command)

    assert obs.metadata.exit_code == 0
    # Bash 5 wraps subprocess output in bracketed-paste toggles.
    assert re.sub(r"\x1b\[\?2004[hl]", "", obs.text).strip() == expected


@parametrize_terminal_types
def test_heredoc_keeps_tabs(session, tmp_path):
    body = "all:\n\t@echo made\n\t\tnested\n"
    obs = _run(session, f"cat <<'EOF' > out\n{body}EOF")

    assert obs.metadata.exit_code == 0
    assert (tmp_path / "out").read_text() == body


@parametrize_terminal_types
def test_multiline_command_keeps_tabs(session, tmp_path):
    obs = _run(session, "for i in 1; do\n\tprintf 'a\tb' > out\ndone")

    assert obs.metadata.exit_code == 0
    assert (tmp_path / "out").read_text() == "a\tb"


@parametrize_terminal_types
@pytest.mark.skipif(shutil.which("make") is None, reason="make is not installed")
def test_makefile_written_by_heredoc_runs(session):
    _run(session, "cat <<'EOF' > Makefile\nall:\n\t@echo made-$$((6*7))\nEOF")
    obs = _run(session, "make -s")

    assert obs.metadata.exit_code == 0
    assert "made-42" in obs.text


@parametrize_terminal_types
def test_tab_input_reaches_running_program(session, tmp_path):
    session.execute(TerminalAction(command="head -n 1 > out", timeout=1))
    _run(session, "a\tb", is_input=True)

    assert (tmp_path / "out").read_text() == "a\tb\n"
