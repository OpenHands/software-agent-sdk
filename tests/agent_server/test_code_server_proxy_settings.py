"""Tests for the editor user settings seeded by code_server_proxy.cjs.

The proxy is the only place the code-server user-data-dir is defined, so the
seeding of ``chat.disableAIFeatures`` (hides the AI chat, e.g. GitHub
Copilot, by default) is exercised by running the real proxy script with a
fake code-server binary and a scratch HOME.
"""

import json
import shutil
import signal
import socket
import subprocess
import time
from pathlib import Path

import pytest


PROXY_SCRIPT = (
    Path(__file__).parents[2]
    / "openhands-agent-server/openhands/agent_server/code_server_proxy.cjs"
)


@pytest.fixture
def fake_code_server_root(tmp_path):
    """A fake CODE_SERVER_ROOT whose binary just sleeps, keeping the proxy up."""
    root = tmp_path / "code-server-root"
    (root / "bin").mkdir(parents=True)
    binary = root / "bin" / "code-server"
    binary.write_text("#!/bin/sh\nexec sleep 30\n")
    binary.chmod(0o755)
    return root


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _run_proxy(monkeypatch, tmp_path, fake_code_server_root, port) -> subprocess.Popen:
    monkeypatch.setenv("HOME", str(tmp_path))
    node = shutil.which("node")
    assert node is not None
    process = subprocess.Popen(
        [node, str(PROXY_SCRIPT)],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    assert process.stdin is not None
    config = json.dumps(
        {
            "root": str(fake_code_server_root),
            "port": port,
            "token": "test-token",
            "basePath": None,
        }
    ).encode()
    process.stdin.write(config)
    process.stdin.close()
    return process


def _stop_proxy(process: subprocess.Popen) -> None:
    process.send_signal(signal.SIGTERM)
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=10)


def _settings_path(tmp_path: Path, port: int) -> Path:
    return (
        tmp_path
        / ".local/share/openhands-code-server"
        / str(port)
        / "User"
        / "settings.json"
    )


def _wait_for(path: Path, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists():
            return
        time.sleep(0.1)
    pytest.fail(f"{path} was not created within {timeout}s")


def _wait_until(predicate, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.1)
    pytest.fail(f"Condition not met within {timeout}s")


def test_seeds_default_when_no_settings_file(
    tmp_path, monkeypatch, fake_code_server_root
):
    """A fresh user-data-dir gets chat.disableAIFeatures=true."""
    port = _free_port()
    process = _run_proxy(monkeypatch, tmp_path, fake_code_server_root, port)
    try:
        settings_path = _settings_path(tmp_path, port)
        _wait_for(settings_path)
        assert json.loads(settings_path.read_text()) == {"chat.disableAIFeatures": True}
    finally:
        _stop_proxy(process)


def test_merges_into_existing_settings_without_the_key(
    tmp_path, monkeypatch, fake_code_server_root
):
    """Pre-existing settings are kept and only the AI key is added."""
    port = _free_port()
    settings_path = _settings_path(tmp_path, port)
    settings_path.parent.mkdir(parents=True)
    settings_path.write_text(json.dumps({"editor.formatOnSave": True}))
    process = _run_proxy(monkeypatch, tmp_path, fake_code_server_root, port)
    try:
        _wait_until(
            lambda: (
                settings_path.exists()
                and json.loads(settings_path.read_text()).get("chat.disableAIFeatures")
                is True
            )
        )
        assert json.loads(settings_path.read_text()) == {
            "editor.formatOnSave": True,
            "chat.disableAIFeatures": True,
        }
    finally:
        _stop_proxy(process)


def test_explicit_user_choice_is_not_overwritten(
    tmp_path, monkeypatch, fake_code_server_root
):
    """A chat.disableAIFeatures the user (or image) set explicitly wins."""
    port = _free_port()
    settings_path = _settings_path(tmp_path, port)
    settings_path.parent.mkdir(parents=True)
    original = json.dumps({"chat.disableAIFeatures": False})
    settings_path.write_text(original)
    process = _run_proxy(monkeypatch, tmp_path, fake_code_server_root, port)
    try:
        time.sleep(2)
        assert settings_path.read_text() == original
    finally:
        _stop_proxy(process)


def test_unparseable_settings_file_is_left_alone(
    tmp_path, monkeypatch, fake_code_server_root
):
    """VS Code settings.json may be JSONC with comments; never rewrite it."""
    port = _free_port()
    settings_path = _settings_path(tmp_path, port)
    settings_path.parent.mkdir(parents=True)
    original = '// my settings\n{\n  // keep me\n  "editor.formatOnSave": true\n}\n'
    settings_path.write_text(original)
    process = _run_proxy(monkeypatch, tmp_path, fake_code_server_root, port)
    try:
        time.sleep(2)
        assert settings_path.read_text() == original
    finally:
        _stop_proxy(process)
