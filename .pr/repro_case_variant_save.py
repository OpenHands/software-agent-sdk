"""Repro for #7586: saving `Foo` / `Default` replaces `foo` / `default`.

Needs a case-insensitive filesystem (macOS default, Windows). Exits 1 while the
bug is present, 0 once the server refuses the case variant.

    uv run python .pr/repro_case_variant_save.py
"""

import logging
import os
import sys
import tempfile
from pathlib import Path


root = Path(tempfile.mkdtemp()) / "settings"
root.mkdir()
os.environ["OH_PERSISTENCE_DIR"] = str(root)
os.environ["OPENHANDS_SUPPRESS_BANNER"] = "1"
logging.disable(logging.WARNING)

from fastapi.testclient import TestClient  # noqa: E402

from openhands.agent_server.api import create_app  # noqa: E402
from openhands.agent_server.config import Config  # noqa: E402


client = TestClient(
    create_app(Config(static_files_path=None, session_api_keys=[], secret_key=None))
)


def listing() -> tuple[dict[str, str], str]:
    body = client.get("/api/agent-profiles").json()
    return {p["name"]: p["id"] for p in body["profiles"]}, body[
        "active_agent_profile_id"
    ]


probe = root / "probe.json"
probe.touch()
if not (root / "PROBE.json").exists():
    sys.exit("This filesystem is case-sensitive; the bug cannot occur here.")
probe.unlink()

bugs = 0
names, active = listing()
client.post(
    "/api/agent-profiles/foo",
    json={"llm_profile_ref": "A", "system_message_suffix": "ORIGINAL"},
)
names, _ = listing()
print(f"before: foo id={names['foo']}  default id={names['default']}  active={active}")

for variant, target in (("Foo", "foo"), ("Default", "default")):
    before = client.get(f"/api/agent-profiles/{target}").json()["profile"]
    r = client.post(f"/api/agent-profiles/{variant}", json={"llm_profile_ref": "B"})
    after = client.get(f"/api/agent-profiles/{target}").json()["profile"]
    names, active = listing()
    replaced = after != before
    bugs += replaced
    print(
        f"POST /api/agent-profiles/{variant} -> {r.status_code} {r.json()}\n"
        f"  {target}: id {before['id']} -> {after['id']}, "
        f"suffix {before.get('system_message_suffix')!r} -> "
        f"{after.get('system_message_suffix')!r}, active={active}\n"
        f"  {'BUG: ' + target + ' was replaced' if replaced else 'ok: unchanged'}"
    )

sys.exit(1 if bugs else 0)
