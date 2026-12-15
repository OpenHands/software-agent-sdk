"""PTY-based terminal backend implementation (replaces pipe-based subprocess)."""

import errno
import os
import platform
import re
import shutil
import signal
import subprocess
import threading
import time
import uuid
from collections import deque
from collections.abc import Mapping


if platform.system() == "Windows":
    raise ImportError(
        "SubprocessTerminal is not supported on Windows "
        "(requires Unix-only modules: fcntl, pty, select)"
    )

import fcntl
import pty
import select
import termios

from openhands.sdk.logger import get_logger
from openhands.tools.terminal.constants import (
    CMD_OUTPUT_PS1_BEGIN,
    CMD_OUTPUT_PS1_END,
    HISTORY_LIMIT,
    TMUX_SESSION_HEIGHT,
    TMUX_SESSION_WIDTH,
)
from openhands.tools.terminal.env import (
    build_terminal_env,
    normalize_terminal_env,
)
from openhands.tools.terminal.metadata import CmdOutputMetadata
from openhands.tools.terminal.terminal import TerminalInterface
from openhands.tools.terminal.terminal.interface import parse_ctrl_key
from openhands.tools.terminal.terminal.process_priority import (
    process_priority_prefix,
)


logger = get_logger(__name__)

ENTER = b"\n"

# Map normalized special key names to ANSI escape bytes for PTY.
_SUBPROCESS_SPECIALS: dict[str, bytes] = {
    "ENTER": ENTER,
    "TAB": b"\t",
    "BS": b"\x7f",  # Backspace (DEL)
    "ESC": b"\x1b",
    "UP": b"\x1b[A",
    "DOWN": b"\x1b[B",
    "RIGHT": b"\x1b[C",
    "LEFT": b"\x1b[D",
    "HOME": b"\x1b[H",
    "END": b"\x1b[F",
    "PGUP": b"\x1b[5~",
    "PGDN": b"\x1b[6~",
    "C-L": b"\x0c",  # Ctrl+L
    "C-D": b"\x04",  # Ctrl+D (EOF)
    "C-C": b"\x03",  # Ctrl+C (SIGINT)
}


def _normalize_eols(raw: bytes) -> bytes:
    # CRLF/LF/CR -> CR, so each logical line is terminated with \r for the TTY
    raw = raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
    return ENTER.join(raw.split(b"\n"))


class SubprocessTerminal(TerminalInterface):
    """PTY-backed terminal backend.

    Creates an interactive bash in a pseudoterminal (PTY) so programs behave as if
    attached to a real terminal. Initialization uses a sentinel-based handshake
    and prompt detection instead of blind sleeps.
    """

    PS1: str
    process: subprocess.Popen | None
    _pty_master_fd: int | None
    output_buffer: deque[str]
    output_lock: threading.Lock
    reader_thread: threading.Thread | None
    _current_command_running: bool

    def __init__(
        self,
        work_dir: str,
        username: str | None = None,
        shell_path: str | None = None,
        env: Mapping[str, str] | None = None,
    ):
        super().__init__(work_dir, username)
        self.PS1 = CmdOutputMetadata.to_ps1_prompt()
        self.process = None
        self._pty_master_fd = None
        # Use a slightly larger buffer to match tmux behavior which seems to keep
        # ~10,001 lines instead of exactly 10,000
        self.output_buffer = deque(maxlen=HISTORY_LIMIT + 50)  # Circular buffer
        self.output_lock = threading.Lock()
        self.reader_thread = None
        self._current_command_running = False
        self._reader_finished = threading.Event()
        self.shell_path = shell_path
        self._env = normalize_terminal_env(env)

    # ------------------------- Lifecycle -------------------------

    def initialize(self) -> None:
        """Initialize the PTY terminal session."""
        if self._initialized:
            return

        # Resolve shell path with precedence:
        # 1. Explicit shell_path argument
        # 2. Auto-detection via shutil.which("bash") (searches PATH like `env bash`)
        resolved_shell_path: str | None
        if self.shell_path:
            resolved_shell_path = self.shell_path
        else:
            resolved_shell_path = shutil.which("bash")
            if resolved_shell_path is None:
                raise RuntimeError(
                    "Could not find bash in PATH. "
                    "Please provide an explicit shell_path parameter "
                    "when creating the terminal."
                )

        # Validate the shell path exists and is executable
        if not os.path.isfile(resolved_shell_path):
            raise RuntimeError(
                f"Shell binary not found at: {resolved_shell_path}. "
                "Please provide a valid shell_path parameter."
            )
        if not os.access(resolved_shell_path, os.X_OK):
            raise RuntimeError(
                f"Shell binary is not executable: {resolved_shell_path}. "
                "Please check file permissions."
            )

        # Store the resolved shell path for later access
        self.shell_path = resolved_shell_path
        logger.info(f"Using shell: {resolved_shell_path}")

        # Inherit environment variables from the parent process
        env = build_terminal_env(self._env)
        # Disable interactive pagers (git, man, systemctl, ...) so commands that
        # auto-launch `less` on a TTY don't capture the PTY and wedge the session.
        env.setdefault("GIT_PAGER", "cat")
        env.setdefault("PAGER", "cat")
        env["PS1"] = self.PS1
        env["PS2"] = ""
        env["TERM"] = "xterm-256color"

        bash_cmd = [*process_priority_prefix(env), resolved_shell_path, "-i"]

        # Create a PTY; give the slave to the child, keep the master
        master_fd, slave_fd = pty.openpty()
        # A new PTY has a zero-sized viewport on macOS. Readline otherwise
        # inserts wrapping spaces into echoed commands and completion markers.
        termios.tcsetwinsize(slave_fd, (TMUX_SESSION_HEIGHT, TMUX_SESSION_WIDTH))

        logger.debug("Initializing PTY terminal with: %s", " ".join(bash_cmd))
        try:
            self.process = subprocess.Popen(
                bash_cmd,
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                cwd=self.work_dir,
                env=env,
                text=False,  # bytes I/O
                bufsize=0,
                preexec_fn=os.setsid,  # new process group for signal handling
                close_fds=True,
            )
        finally:
            # Parent must close its copy of the slave FD
            try:
                os.close(slave_fd)
            except Exception:
                pass

        self._pty_master_fd = master_fd

        # Set master FD non-blocking
        flags = fcntl.fcntl(self._pty_master_fd, fcntl.F_GETFL)
        fcntl.fcntl(self._pty_master_fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)

        # Start output reader thread
        self.reader_thread = threading.Thread(
            target=self._read_output_continuously_pty, daemon=True
        )
        self.reader_thread.start()
        self._initialized: bool = True

        # Configure bash: disable history expansion, set up PS1/PS2 prompts
        marker = f"__OH_READY_{uuid.uuid4().hex}__"
        init_cmd = (
            f"set +H; export PROMPT_COMMAND='export PS1=\"{self.PS1}\"'; "
            f"export PS2=\"\"; printf '%s%s\\n' '{marker[:16]}' '{marker[16:]}'"
        ).encode("utf-8", "ignore")
        try:
            self._write_pty(init_cmd + ENTER)
            ready = re.compile(
                re.escape(marker) + r"[\s\S]*" + re.escape(CMD_OUTPUT_PS1_END)
            )
            if not self._wait_for_output(ready, timeout=10):
                raise RuntimeError("Timed out waiting for subprocess shell readiness")
            self.clear_screen()
        except BaseException:
            self.close()
            raise

        logger.debug("PTY terminal initialized with work dir: %s", self.work_dir)

    @property
    def closed(self) -> bool:
        # Keep _closed reserved for completed resource cleanup.
        return (
            self._closed
            or self._reader_finished.is_set()
            or (self.process is not None and self.process.poll() is not None)
        )

    def close(self) -> None:
        """Clean up the PTY terminal."""
        if self._closed:
            return

        try:
            if self.process:
                # Try a graceful exit
                try:
                    self._write_pty(b"exit\n")
                except Exception:
                    pass
                try:
                    self.process.wait(timeout=0.5)
                except subprocess.TimeoutExpired:
                    # Escalate both foreground job PGID and shell PGID
                    self.terminate_foreground(signal.SIGTERM)
                    try:
                        os.killpg(os.getpgid(self.process.pid), signal.SIGTERM)
                        self.process.wait(timeout=0.5)
                    except subprocess.TimeoutExpired:
                        self.terminate_foreground(signal.SIGKILL)
                        os.killpg(os.getpgid(self.process.pid), signal.SIGKILL)
        except Exception as e:
            logger.error(f"Error closing PTY terminal: {e}", exc_info=True)
        finally:
            # Reader thread stop: close master FD; thread exits on read error/EOF
            try:
                if self._pty_master_fd is not None:
                    os.close(self._pty_master_fd)
            except Exception:
                pass
            self._pty_master_fd = None

            if self.reader_thread and self.reader_thread.is_alive():
                self.reader_thread.join(timeout=1)

            self.process = None
            self._closed: bool = True

    # ------------------------- I/O Core -------------------------

    def _write_pty(self, data: bytes) -> None:
        if not self._initialized and self._pty_master_fd is None:
            # allow init path to call before _initialized flips
            raise RuntimeError("PTY master FD not ready")
        if self._pty_master_fd is None:
            raise RuntimeError("PTY terminal is not initialized")
        try:
            logger.debug("Wrote to subprocess PTY (byte_count=%s)", len(data))
            os.write(self._pty_master_fd, data)
        except Exception as e:
            logger.error(f"Failed to write to PTY: {e}", exc_info=True)
            raise

    def _read_output_continuously_pty(self) -> None:
        """Continuously read output from the PTY master in a separate thread."""
        fd = self._pty_master_fd
        if fd is None:
            return

        try:
            while True:
                # Use select to avoid busy spin
                r, _, _ = select.select([fd], [], [], 0.1)
                if not r:
                    if self.process and self.process.poll() is not None:
                        break
                    continue

                try:
                    chunk = os.read(fd, 4096)
                    if not chunk:
                        break  # EOF
                    # Normalize newlines; PTY typically uses \n already
                    text = chunk.decode("utf-8", errors="replace")
                    with self.output_lock:
                        # Store one line per buffer item to make deque truncation work
                        self._add_text_to_buffer(text)
                except OSError as error:
                    if error.errno in (errno.EAGAIN, errno.EWOULDBLOCK, errno.EINTR):
                        continue
                    # Linux reports PTY slave closure as EIO rather than empty bytes.
                    break
                except Exception as e:
                    logger.debug(f"Error reading PTY output: {e}")
                    break
        except Exception as e:
            logger.error(f"PTY reader thread error: {e}", exc_info=True)
        finally:
            self._reader_finished.set()

    def _add_text_to_buffer(self, text: str) -> None:
        """Add text to buffer, ensuring one line per buffer item."""
        # If there's a partial line in the last buffer item, combine with new text
        if self.output_buffer and not self.output_buffer[-1].endswith("\n"):
            combined_text = self.output_buffer[-1] + text
            self.output_buffer.pop()  # Remove the partial line
        else:
            combined_text = text

        # Split into lines and add each line as a separate buffer item
        lines = combined_text.split("\n")

        # Add all complete lines (all but the last, which might be partial)
        for line in lines[:-1]:
            self.output_buffer.append(line + "\n")

        # Add the last part (might be partial line)
        if lines[-1]:  # Only add if not empty
            self.output_buffer.append(lines[-1])

    # ------------------------- Readiness Helpers -------------------------

    def _wait_for_output(self, pattern: str | re.Pattern, timeout: float = 5.0) -> bool:
        """Wait until the output buffer contains pattern (regex or literal)."""
        deadline = time.monotonic() + timeout
        is_regex = hasattr(pattern, "search")
        while time.monotonic() < deadline:
            if self.closed:
                return False
            # quick yield to reader thread
            if self._pty_master_fd is not None:
                select.select([], [], [], 0.02)
            with self.output_lock:
                data = "".join(self.output_buffer)
            if is_regex:
                assert isinstance(pattern, re.Pattern)
                if pattern.search(data):
                    return True
            else:
                assert isinstance(pattern, str)
                if pattern in data:
                    return True
        return False

    def _wait_for_prompt(self, timeout: float = 5.0) -> bool:
        """Wait until the screen ends with our PS1 end marker (prompt visible)."""
        pat = re.compile(re.escape(CMD_OUTPUT_PS1_END.rstrip()) + r"\s*$")
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self.output_lock:
                tail = "".join(self.output_buffer)[-4096:]
            if pat.search(tail):
                return True
            time.sleep(0.05)
        return False

    # ------------------------- Public API -------------------------

    # Threshold for multi-line commands that need flow-controlled sending.
    # Commands with more lines than this use paced line-by-line sending to avoid
    # overwhelming the shell's input processing (see GitHub issue #2181).
    # Value chosen based on empirical testing: shell input overflow typically
    # occurs around 50+ lines on macOS, so 20 provides safety margin.
    _MULTILINE_THRESHOLD: int = 20

    # Timeout for select() when waiting for PTY to be writable (seconds).
    _SELECT_WRITE_TIMEOUT: float = 0.05

    # Small delay between lines for pacing (seconds). This delay is intentional
    # and cannot be replaced by select() alone: select() only checks kernel
    # buffer availability, but the PTY is almost always writable. The actual
    # bottleneck is the shell's line discipline which can't process input fast
    # enough. Without this delay, long heredocs hang on macOS even though
    # select() reports the fd as writable. (See GitHub issue #2181)
    _LINE_PACING_DELAY: float = 0.002

    def send_keys(self, text: str, enter: bool = True) -> None:
        """Send keystrokes to the PTY.

        Supports:
          - Plain text
          - Ctrl sequences: 'C-a'..'C-z' (Ctrl+C sends ^C byte)
          - Special names: 'ENTER','TAB','BS','ESC','UP','DOWN','LEFT','RIGHT',
                           'HOME','END','PGUP','PGDN','C-L','C-D','C-C'

        For multi-line commands exceeding _MULTILINE_THRESHOLD lines, sends
        line-by-line with pacing to prevent overwhelming the shell's input
        processing (fixes heredoc hang issue on macOS, see #2181).
        """
        if not self._initialized:
            raise RuntimeError("PTY terminal is not initialized")

        upper = text.upper().strip()
        payload: bytes | None = None

        # Named specials
        if upper in _SUBPROCESS_SPECIALS:
            payload = _SUBPROCESS_SPECIALS[upper]
            # Do NOT auto-append another EOL; special already includes it when needed.
            append_eol = False
        # Generic Ctrl-<letter>
        elif (ctrl := parse_ctrl_key(text)) is not None:
            # ctrl is "C-x" — extract the letter
            key_char = ctrl[-1].upper()
            payload = bytes([ord(key_char) & 0x1F])
            append_eol = False  # ctrl combos are "instant"
        else:
            # Check if this is a long multi-line command that needs chunked sending
            input_lines = text.split("\n")
            if len(input_lines) > self._MULTILINE_THRESHOLD:
                self._send_multiline_with_flow_control(input_lines, enter)
                return

            raw = text.encode("utf-8", "ignore")
            payload = _normalize_eols(raw) if enter else raw
            append_eol = enter and not payload.endswith(ENTER)

        if append_eol:
            payload += ENTER

        self._write_pty(payload)
        self._current_command_running = self._current_command_running or (
            append_eol or payload.endswith(ENTER)
        )

    def _wait_for_pty_writable(self, timeout: float) -> bool:
        """Wait for the PTY to be ready for writing using select().

        Returns True if the PTY is writable, False if timeout occurred.
        """
        if self._pty_master_fd is None:
            return False
        _, writable, _ = select.select([], [self._pty_master_fd], [], timeout)
        return len(writable) > 0

    def _send_multiline_with_flow_control(self, lines: list[str], enter: bool) -> None:
        """Send multi-line command with flow control and pacing.

        Uses select() to ensure the PTY is writable, plus a small inter-line
        delay for pacing. The delay is necessary because select() only checks
        kernel buffer space, not shell input processing capacity.
        """
        for i, line in enumerate(lines):
            is_last = i == len(lines) - 1
            payload = line.encode("utf-8", "ignore")

            # Add newline between lines, and at the end if enter=True
            if not is_last or enter:
                payload += ENTER

            # Wait for PTY to be writable (handles kernel buffer backpressure)
            self._wait_for_pty_writable(self._SELECT_WRITE_TIMEOUT)

            self._write_pty(payload)

            # Add small pacing delay between lines (handles shell processing)
            if not is_last:
                time.sleep(self._LINE_PACING_DELAY)

        self._current_command_running = True

    def read_screen(self) -> str:
        """Read the current terminal screen content.

        The content we return should NOT contains carriage returns (CR, \r).
        """
        if not self._initialized:
            raise RuntimeError("PTY terminal is not initialized")

        if (
            self.process is not None
            and self.process.poll() is not None
            and self.reader_thread is not None
        ):
            self.reader_thread.join(timeout=0.2)

        # Give the reader thread a moment to capture any pending output
        # This is especially important after sending a command
        time.sleep(0.01)

        with self.output_lock:
            content = "".join(self.output_buffer)
            lines = content.split("\n")
            content = "\n".join(lines).replace("\r", "")
            logger.debug("Read from subprocess PTY (content_length=%s)", len(content))
            return content

    def clear_screen(self) -> None:
        """Drop buffered output, retaining only the latest PS1 block; emit no input."""
        if not self._initialized:
            return

        with self.output_lock:
            data = "".join(self.output_buffer).replace("\r", "")
            start_idx = data.rfind(CMD_OUTPUT_PS1_BEGIN)
            end_idx = data.rfind(CMD_OUTPUT_PS1_END)
            self.output_buffer.clear()
            if start_idx != -1 and end_idx != -1 and end_idx >= start_idx:
                # A heredoc boundary may complete before the final prompt, so
                # output after the latest prompt can still belong to that command.
                self.output_buffer.append(
                    data[start_idx : end_idx + len(CMD_OUTPUT_PS1_END)] + "\n"
                )

    def _foreground_pgid(self) -> int | None:
        if self._pty_master_fd is None:
            return None
        try:
            pgid = os.tcgetpgrp(self._pty_master_fd)
            return pgid if pgid > 0 else None
        except OSError:
            return None

    def terminate_foreground(self, sig: signal.Signals = signal.SIGTERM) -> bool:
        """Signal the active foreground job process group without killing the shell."""
        if not self._initialized or not self.process:
            return False
        try:
            shell_pgid = os.getpgid(self.process.pid)
            fg_pgid = self._foreground_pgid()
            if fg_pgid is not None and fg_pgid != shell_pgid:
                os.killpg(fg_pgid, sig)
                return True
        except ProcessLookupError:
            return True
        except Exception as e:
            logger.debug(f"Failed to signal foreground pgid with {sig}: {e}")
        return False

    def interrupt(self) -> bool:
        """Send SIGINT to the foreground PTY job group (falling back to shell PGID)."""
        if not self._initialized or not self.process:
            return False

        try:
            fg_pgid = self._foreground_pgid()
            target_pgid = (
                fg_pgid if fg_pgid is not None else os.getpgid(self.process.pid)
            )
            os.killpg(target_pgid, signal.SIGINT)
            self._current_command_running = False
            return True
        except Exception as e:
            logger.error(f"Failed to interrupt subprocess: {e}", exc_info=True)
            return False

    def is_running(self) -> bool:
        """Heuristic: command running if not at PS1 prompt and process alive."""
        if not self._initialized or not self.process:
            return False

        # Check if process is still alive
        if self.process.poll() is not None:
            return False

        try:
            content = self.read_screen()
            # If screen ends with prompt, no command is running
            return not content.rstrip().endswith(CMD_OUTPUT_PS1_END.rstrip())
        except Exception:
            return self._current_command_running
