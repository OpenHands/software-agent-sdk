"""Tests for UTF-8 decoding in the subprocess PTY terminal."""

import os
import platform
import threading
import time

import pytest

from openhands.tools.terminal.definition import TerminalAction
from openhands.tools.terminal.terminal.factory import create_terminal_session


if platform.system() == "Windows":
    pytest.skip(
        "SubprocessTerminal is not supported on Windows",
        allow_module_level=True,
    )

from openhands.tools.terminal.terminal.subprocess_terminal import SubprocessTerminal


def _start_reader(terminal: SubprocessTerminal, read_fd: int) -> threading.Thread:
    terminal._pty_master_fd = read_fd
    reader = threading.Thread(target=terminal._read_output_continuously_pty)
    reader.start()
    return reader


def test_utf8_character_split_across_reads_decodes_intact():
    terminal = SubprocessTerminal(work_dir=os.getcwd())
    read_fd, write_fd = os.pipe()
    reader = _start_reader(terminal, read_fd)

    data = "中文\n".encode()
    # Split in the middle of "文" (a 3-byte UTF-8 character).
    for chunk in (data[:4], data[4:]):
        os.write(write_fd, chunk)
        time.sleep(0.2)

    os.close(write_fd)
    reader.join(timeout=5)

    output = "".join(terminal.output_buffer)
    assert output == "中文\n"
    assert "\ufffd" not in output


def test_invalid_utf8_bytes_are_replaced_without_error():
    terminal = SubprocessTerminal(work_dir=os.getcwd())
    read_fd, write_fd = os.pipe()
    reader = _start_reader(terminal, read_fd)

    os.write(write_fd, b"A\xffB\n")
    time.sleep(0.2)
    os.close(write_fd)
    reader.join(timeout=5)

    output = "".join(terminal.output_buffer)
    assert "A" in output
    assert "B" in output
    assert output.count("\ufffd") == 1
    assert "A\ufffdB\n" in output


def test_partial_utf8_at_eof_is_flushed_as_replacement():
    terminal = SubprocessTerminal(work_dir=os.getcwd())
    read_fd, write_fd = os.pipe()
    reader = _start_reader(terminal, read_fd)

    # First two bytes of "文" (e2 96 87), then EOF.
    os.write(write_fd, "中".encode() + b"\xe6\x96")
    time.sleep(0.2)
    os.close(write_fd)
    reader.join(timeout=5)

    output = "".join(terminal.output_buffer)
    assert output == "中\ufffd"
    assert output.count("\ufffd") == 1


def test_text_before_split_utf8_has_no_spurious_replacement():
    terminal = SubprocessTerminal(work_dir=os.getcwd())
    read_fd, write_fd = os.pipe()
    reader = _start_reader(terminal, read_fd)

    payload = ("hello " + ("中" * 200) + " world\n").encode()
    # Force a split inside a multibyte character.
    split = 10
    while payload[split] & 0xC0 == 0x80:
        split += 1
    split += 1  # move into the middle of a multibyte sequence

    os.write(write_fd, payload[:split])
    time.sleep(0.2)
    os.write(write_fd, payload[split:])
    time.sleep(0.2)
    os.close(write_fd)
    reader.join(timeout=5)

    output = "".join(terminal.output_buffer)
    assert "hello " in output
    assert " world\n" in output
    assert output.count("中") == 200
    assert "\ufffd" not in output


def test_large_non_ascii_output_has_no_replacement_chars():
    session = create_terminal_session(work_dir=os.getcwd(), terminal_type="subprocess")
    session.initialize()
    try:
        obs = session.execute(
            TerminalAction(command="python3 -c \"print('中' * 9000)\"")
        )

        assert obs.metadata.exit_code == 0
        assert "\ufffd" not in obs.text
        assert obs.text.count("中") >= 9000
    finally:
        session.close()
