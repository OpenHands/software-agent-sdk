"""Tab characters in terminal commands.

Usage: terminal_tabs.py subprocess|tmux

`Tool(name="terminal", params={"terminal_type": MODE})`. A scripted agent
runs, in a folder whose only file is `only-file`:
  one_line  printf '%s' 'World<TAB>Again' | wc -c   (11 bytes if the tab
            reaches bash)
  heredoc   cat > Makefile <<'EOF' with a recipe line `<TAB>@echo made`
  make      make, which needs that tab
The program reports each call's exit code and text, and what the heredoc
wrote: the Makefile's recipe line and whether it starts with a tab.
"""

import re
import sys

from S14.toolkit import converse, tool_results, workspace
from sdk_verify import emit

from openhands.sdk import Tool
from openhands.tools.terminal import TerminalTool


mode = sys.argv[1]
folder = workspace() / "tabs"
folder.mkdir(parents=True, exist_ok=True)
(folder / "only-file").write_text("")
steps = [
    ("cd", {"command": f"cd {folder}"}),
    ("one_line", {"command": "printf '%s' 'World\tAgain' | wc -c"}),
    (
        "heredoc",
        {"command": "cat > Makefile <<'EOF'\nall:\n\t@echo made\nEOF"},
    ),
    ("make", {"command": "make"}),
]
script = [{"tool": "terminal", "args": args} for _, args in steps] + [
    {"finish": "done"}
]
conversation = converse(
    [Tool(name=TerminalTool.name, params={"terminal_type": mode})], script
)
rows = [r for r in tool_results(conversation) if r["tool"] == "terminal"]
named = {}
for (name, _), row in zip(steps, rows):
    named[name] = {
        "exit_code": row.get("exit_code"),
        "is_error": row["is_error"],
        "text": row["text"][:600],
    }
makefile = folder / "Makefile"
lines = makefile.read_text().splitlines() if makefile.exists() else []
recipe = lines[1] if len(lines) > 1 else None
# the subprocess backend passes escape sequences through; drop them to read wc
one_line = re.sub(
    r"\x1b\[[0-9;?]*[A-Za-z]", "", named.get("one_line", {}).get("text", "")
)
status = conversation.state.execution_status.value
conversation.close()

emit(
    {
        "ok": True,
        "mode": mode,
        "execution_status": status,
        "steps": named,
        "one_line_count": next(
            (int(x) for x in re.findall(r"^\s*(\d+)\s*$", one_line, re.M)), None
        ),
        "makefile_recipe": recipe,
        "recipe_starts_with_tab": bool(recipe and recipe.startswith("\t")),
    }
)
