import sys
from contextlib import nullcontext
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from openhands.sdk.utils.pydantic_secrets import client_context
from openhands.workspace import AmberWorkspace


def _fake_sandbox():
    sandbox = MagicMock()
    sandbox.lease_heartbeat.return_value = nullcontext()
    sandbox.exec = AsyncMock(
        return_value=SimpleNamespace(ok=True, stdout_text="/tmp/agent-server")
    )
    sandbox.exec_detached = AsyncMock()
    sandbox.delete = AsyncMock()
    return sandbox


def _fake_client(sandbox):
    client = MagicMock()
    client.__aenter__.return_value = client
    client.create = AsyncMock(return_value=sandbox)
    client.list = AsyncMock(return_value=[])
    client.delete = AsyncMock()
    return client


@pytest.fixture
def amber(monkeypatch: pytest.MonkeyPatch):
    sandbox = _fake_sandbox()
    client = _fake_client(sandbox)
    sdk = ModuleType("amber_sdk")
    factory = MagicMock(return_value=client)
    monkeypatch.setitem(sdk.__dict__, "AsyncAmberClient", factory)
    monkeypatch.setitem(sys.modules, "amber_sdk", sdk)
    monkeypatch.setattr(
        httpx.Client,
        "get",
        lambda self, *args, **kwargs: httpx.Response(
            200, request=httpx.Request("GET", str(self.base_url))
        ),
    )
    return factory, client, sandbox


def test_optional_dependency_is_needed_only_on_construction(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setitem(sys.modules, "amber_sdk", None)
    with pytest.raises(ImportError, match=r"amber-sandbox>=0\.2\.0"):
        AmberWorkspace()


def test_context_deletes_box_and_excludes_credentials(amber):
    factory, client, sandbox = amber
    secret = "amber-test-secret"
    with AmberWorkspace(amber_api_key=secret) as workspace:
        assert workspace.host.startswith("http://127.0.0.1:")
        assert workspace.api_key and workspace.api_key != secret
        assert secret not in repr(workspace)
        assert workspace.api_key not in repr(workspace)
        dumped = workspace.model_dump(context=client_context("plaintext"))
        assert "amber_api_key" not in dumped
        assert "api_key" not in dumped

        factory.assert_called_once_with(api_key=secret, browser_login=False)
        sandbox.lease_heartbeat.assert_called_once_with(ttl_seconds=600)
        assert client.create.call_args.kwargs["ttl_seconds"] == 600
        assert sandbox.exec_detached.call_args.kwargs["env"]["SESSION_API_KEY"] == (
            workspace.api_key
        )

    workspace.cleanup()
    with pytest.raises(RuntimeError, match="closed"):
        workspace.execute_command("pwd")
    sandbox.delete.assert_awaited_once()
    client.__aexit__.assert_awaited_once()


def test_failed_create_reconciles_only_its_unique_token(amber, caplog):
    _, client, sandbox = amber
    infra_details = "transport failure on 192.0.2.9 with private-pin"
    client.create.side_effect = RuntimeError(infra_details)
    client.list.return_value = [SimpleNamespace(id="created-before-error")]

    with pytest.raises(
        RuntimeError, match="Could not start the Amber workspace"
    ) as exc:
        AmberWorkspace()

    create = client.create.call_args.kwargs
    assert create["name"].startswith("openhands-")
    assert create["name"] == create["idempotency_key"]
    client.list.assert_awaited_once_with(name=create["name"])
    client.delete.assert_awaited_once_with("created-before-error")
    client.__aexit__.assert_awaited_once()
    sandbox.delete.assert_not_awaited()
    assert exc.value.__cause__ is None
    assert exc.value.__context__ is None
    assert infra_details not in caplog.text


def test_failed_bootstrap_releases_the_returned_box(amber):
    _, client, sandbox = amber
    sandbox.exec.return_value = SimpleNamespace(ok=False)

    with pytest.raises(RuntimeError, match="Could not start the Amber workspace"):
        AmberWorkspace()

    sandbox.delete.assert_awaited_once()
    client.list.assert_not_awaited()
    client.__aexit__.assert_awaited_once()


def test_each_workspace_owns_a_distinct_client(amber):
    factory, first_client, sandbox = amber
    second_box = _fake_sandbox()
    second_client = _fake_client(second_box)
    factory.side_effect = [first_client, second_client]

    with AmberWorkspace() as first, AmberWorkspace() as second:
        assert first.host != second.host
        assert first.api_key != second.api_key
        assert (
            first_client.create.call_args.kwargs["name"]
            != (second_client.create.call_args.kwargs["name"])
        )

    sandbox.delete.assert_awaited_once()
    second_box.delete.assert_awaited_once()
    first_client.__aexit__.assert_awaited_once()
    second_client.__aexit__.assert_awaited_once()


def test_close_reconciles_a_failed_delete(amber):
    _, client, sandbox = amber
    workspace = AmberWorkspace()
    create_name = client.create.call_args.kwargs["name"]
    sandbox.delete.side_effect = RuntimeError("ambiguous delete result")
    client.list.return_value = [SimpleNamespace(id="still-present")]

    workspace.close()

    client.list.assert_awaited_once_with(name=create_name)
    client.delete.assert_awaited_once_with("still-present")
    client.__aexit__.assert_awaited_once()
