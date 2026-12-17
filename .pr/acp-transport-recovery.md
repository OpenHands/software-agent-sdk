# Live ACP recovery evidence

Linux, Python 3.13, Antigravity CLI `agy` 1.5.25, `gemini-4-neon`, actual SDK
`Conversation.arun()` with the provider subprocess communicating over stdio.
Use a terminal already authenticated for Antigravity or supply a Gemini API key
via `GEMINI_API_KEY`. Do not pass the key on the command line.

Run `uv run python .pr/reproduce-acp-recovery.py`. To run on the base revision,
copy just that reproduction script to a separate worktree at `fc1719954` and run
the same command there.

The script uses a temporary workspace, completes a real model turn, then sends
`SIGKILL` to only its own test subprocess before the next turn. This reproduces
the closed transport, not the unknown cause of the original process failure.

| Revision | Interrupted turn | Next user turn | Exit |
| --- | --- | --- | --- |
| `fc1719954` | 5/15/30-second retries, then `Connection closed` | Same retries and error | 1 |
| Fix | `Connection closed` immediately, no retries | New ACP process, original session ID restored, model replied `RECOVERED` | 0 |

The regression tests additionally use a deterministic ACP stdio subprocess
that exits after receiving a prompt. They verify `run()` and `arun()` both keep
the failure visible, never resend that prompt, and send the next one only after
`session/load` on a replacement subprocess.
