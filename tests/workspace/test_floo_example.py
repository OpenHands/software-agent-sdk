import importlib.util
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


pytest.importorskip("floo_sandbox")
EXAMPLE = (
    Path(__file__).parents[2]
    / "examples/02_remote_agent_server/20_convo_with_floo_sandbox.py"
)
spec = importlib.util.spec_from_file_location("floo_example", EXAMPLE)
assert spec and spec.loader
example = importlib.util.module_from_spec(spec)
spec.loader.exec_module(example)


def test_sandbox_is_terminated_if_setup_fails(monkeypatch):
    monkeypatch.setenv("LLM_API_KEY", "test")
    monkeypatch.setenv("LLM_MODEL", "test")
    monkeypatch.setenv("OPENHANDS_SERVER_IMAGE", "test")
    sandbox = SimpleNamespace(terminate=Mock())
    monkeypatch.setattr(example.floo.Image, "from_registry", lambda _: object())
    monkeypatch.setattr(example.floo.App, "lookup", lambda *a, **kw: object())
    monkeypatch.setattr(example.floo.Sandbox, "create", lambda **kw: sandbox)
    monkeypatch.setattr(
        example, "run_command", Mock(side_effect=RuntimeError("failed"))
    )

    with pytest.raises(RuntimeError, match="failed"):
        example.main()

    sandbox.terminate.assert_called_once_with(wait=True)


def test_server_exit_aborts_readiness():
    server = SimpleNamespace(poll=lambda: 1)
    with pytest.raises(RuntimeError, match="exited"):
        example.wait_for_server("https://example.invalid", "test", server)


def test_nonzero_command_reports_failure():
    process = SimpleNamespace(
        stdout=SimpleNamespace(read=lambda: ""),
        stderr=SimpleNamespace(read=lambda: "bad"),
        wait=lambda: 2,
    )
    sandbox = SimpleNamespace(exec=lambda *a, **kw: process)
    with pytest.raises(RuntimeError, match=r"Command failed \(2\): bad"):
        example.run_command(sandbox, "false")
