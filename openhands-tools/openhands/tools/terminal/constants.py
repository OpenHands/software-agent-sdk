import re
from typing import Final


CMD_OUTPUT_PS1_BEGIN: Final[str] = "\n###PS1JSON###\n"
CMD_OUTPUT_PS1_END: Final[str] = "\n###PS1END###"
# Regex to match PS1 metadata blocks. Uses negative lookahead to handle corruption
# scenarios where concurrent output causes nested ###PS1JSON### markers. This ensures
# we match only the LAST ###PS1JSON### before each ###PS1END###.
CMD_OUTPUT_METADATA_PS1_REGEX: Final[re.Pattern[str]] = re.compile(
    rf"^{CMD_OUTPUT_PS1_BEGIN.strip()}((?:(?!{CMD_OUTPUT_PS1_BEGIN.strip()}).)*?){CMD_OUTPUT_PS1_END.strip()}",
    re.DOTALL | re.MULTILINE,
)

# Default max size for command output content
# to prevent too large observations from being saved in the stream
# This matches the default max_message_chars in LLM class
MAX_CMD_OUTPUT_SIZE: Final[int] = 30000


# Common timeout message that can be used across different timeout scenarios
TIMEOUT_MESSAGE_TEMPLATE: Final[str] = (
    "You may wait longer to see additional output by sending empty command '', "
    "send other commands to interact with the current process, send keys "
    '("C-c", "C-z", "C-d") '
    "to interrupt/kill the previous command before sending your new command, "
    "or use the timeout parameter in terminal for future commands."
)

# How long to wait with no new output before considering it a no-change timeout
NO_CHANGE_TIMEOUT_SECONDS: Final[int] = 30

# How often to poll for new output in seconds, once a command has run for a while
POLL_INTERVAL: Final[float] = 0.5
# Shortest poll interval, used right after a command is sent
MIN_POLL_INTERVAL: Final[float] = 0.02
HISTORY_LIMIT: Final[int] = 10_000

# Keeps readline from treating a tab in a command as a completion request.
DISABLE_COMPLETION_COMMAND: Final[str] = "bind 'set disable-completion on' 2>/dev/null"

TMUX_SOCKET_NAME: Final[str] = "openhands"

# tmux user option recording the PID of the process that created a socket.
# Startup cleanup reads it so it does not kill the live sessions of a sibling
# agent-server that shares one externally supplied TMUX_TMPDIR.
TMUX_SOCKET_OWNER_OPTION: Final[str] = "@openhands_socket_owner_pid"

# Cross-process lock file, inside the tmux socket directory, that serializes
# socket creation with the agent-server's startup cleanup. A socket only exists
# between creation and the recording of its owner, so both operations take this
# lock to keep cleanup from reclaiming a socket that a live process is still
# setting up.
TMUX_SOCKET_CREATION_LOCK: Final[str] = ".openhands-socket-creation.lock"

# Tmux session dimensions (columns x rows). Keep the viewport wide enough for
# common command output while leaving scrollback retention to HISTORY_LIMIT.
# Output wider than TMUX_SESSION_WIDTH columns will wrap; this is an accepted
# tradeoff to avoid the oversized 1000x1000 virtual terminal grid.
TMUX_SESSION_WIDTH: Final[int] = 256
TMUX_SESSION_HEIGHT: Final[int] = 200
