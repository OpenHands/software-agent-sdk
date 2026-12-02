"""Exercise the editor defaults visible to the code-server process at startup."""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest


PACKAGE = Path(__file__).parents[2] / "openhands-agent-server/openhands/agent_server"
DEFAULTS = "openhands-chat-defaults"

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX code-server launcher")


@pytest.mark.parametrize("bundled", [True, False], ids=["openhands-image", "stock"])
@pytest.mark.parametrize(
    "original",
    [None, '// my settings\n{"chat.disableAIFeatures": false,}', '["keep this"]'],
    ids=["fresh", "explicit-jsonc", "invalid-settings-object"],
)
def test_editor_defaults_at_startup(
    tmp_path: Path, bundled: bool, original: str | None
):
    root = tmp_path / "code-server"
    builtins = root / "lib/vscode/extensions"
    (builtins / "git").mkdir(parents=True)
    (builtins / "git/package.json").write_text('{"name": "git"}')
    if bundled:
        shutil.copytree(PACKAGE / "vscode_extensions" / DEFAULTS, builtins / DEFAULTS)

    binary = root / "bin/code-server"
    binary.parent.mkdir()
    binary.write_text(
        """#!/usr/bin/env node
const fs = require("node:fs");
const path = require("node:path");
const args = process.argv.slice(2);
const override = args.indexOf("--builtin-extensions-dir");
const dir = override < 0 ? path.resolve(__dirname, "../lib/vscode/extensions")
                         : args[override + 1];
function readManifest(name) {
  return JSON.parse(fs.readFileSync(path.join(dir, name, "package.json"), "utf8"));
}
const manifests = ["git", "openhands-chat-defaults"].map(readManifest);
console.log(JSON.stringify(manifests));
process.exitCode = 23;
"""
    )
    binary.chmod(0o755)
    settings = tmp_path / ".local/share/openhands-code-server/8001/User/settings.json"
    if original is not None:
        settings.parent.mkdir(parents=True)
        settings.write_text(original)
    result = subprocess.run(
        ["node", str(PACKAGE / "code_server_proxy.cjs")],
        input=json.dumps({"root": str(root), "port": 8001, "token": "test-token"}),
        env={
            "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path),
            "PATH": os.environ["PATH"],
        },
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 23, result.stderr
    git_manifest, manifest = json.loads(result.stdout)
    assert git_manifest["name"] == "git"
    defaults = manifest["contributes"]["configurationDefaults"]
    assert defaults["chat.disableAIFeatures"] is True
    assert (settings.read_text() if settings.exists() else None) == original
    assert (builtins / DEFAULTS).exists() == bundled
