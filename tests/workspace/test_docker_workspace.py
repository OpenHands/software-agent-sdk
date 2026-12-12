"""Test DockerWorkspace import and basic functionality."""

import gc
import logging
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, Mock, patch

import pytest
from pydantic import ValidationError

from openhands.sdk.utils.pydantic_secrets import REDACTED_SECRET_VALUE
from openhands.workspace import (
    ApptainerWorkspace,
    DockerDevWorkspace,
    DockerWorkspace,
)


@pytest.fixture
def mock_docker_workspace():
    """Fixture to create a mocked DockerWorkspace with minimal setup."""

    with (
        patch("openhands.workspace.docker.workspace.execute_command") as mock_exec,
        # `docker run` goes through the module's own runner to keep its keys.
        patch("openhands.workspace.docker.workspace._run_docker", mock_exec),
    ):
        # Mock execute_command to return success
        mock_exec.return_value = Mock(returncode=0, stdout="", stderr="")

        def _create_workspace(cleanup_image=False, network=None):
            # Create workspace without triggering initialization
            with patch.object(DockerWorkspace, "_start_container"):
                workspace = DockerWorkspace(
                    server_image="test:latest",
                    cleanup_image=cleanup_image,
                    network=network,
                )

            # Manually set up state that would normally be set during startup
            workspace._container_id = "container_id_123"
            workspace._image_name = "test:latest"
            workspace._stop_logs = MagicMock()
            workspace._logs_thread = None

            return workspace, mock_exec

        yield _create_workspace


def test_docker_workspace_import():
    """Test that DockerWorkspace can be imported from the new package."""

    assert DockerWorkspace is not None
    assert hasattr(DockerWorkspace, "__init__")


def test_docker_workspace_inheritance():
    """Test that DockerWorkspace inherits from RemoteWorkspace."""
    from openhands.sdk.workspace import RemoteWorkspace

    assert issubclass(DockerWorkspace, RemoteWorkspace)


def test_docker_dev_workspace_import():
    """Test that DockerDevWorkspace can be imported from the new package."""

    assert DockerDevWorkspace is not None
    assert hasattr(DockerDevWorkspace, "__init__")


def test_docker_dev_workspace_inheritance():
    """Test that DockerDevWorkspace inherits from DockerWorkspace."""

    assert issubclass(DockerDevWorkspace, DockerWorkspace)


def test_docker_workspace_no_build_import():
    """DockerWorkspace import should not pull in build-time dependencies."""
    code = (
        "import importlib, sys\n"
        "importlib.import_module('openhands.workspace')\n"
        "print('1' if 'openhands.agent_server.docker.build' in sys.modules else '0')\n"
    )

    env = os.environ.copy()
    root = Path(__file__).resolve().parents[2]
    pythonpath = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        str(root) if not pythonpath else f"{root}{os.pathsep}{pythonpath}"
    )

    result = subprocess.run(
        [sys.executable, "-c", code],
        check=True,
        capture_output=True,
        text=True,
        env=env,
        cwd=root,
    )
    assert result.stdout.strip() == "0"

    assert "server_image" in DockerWorkspace.model_fields
    assert "base_image" not in DockerWorkspace.model_fields


def test_docker_dev_workspace_has_build_fields():
    """Test that DockerDevWorkspace has both base_image and server_image fields."""

    # DockerDevWorkspace should have both fields for flexibility
    assert "server_image" in DockerDevWorkspace.model_fields
    assert "base_image" in DockerDevWorkspace.model_fields
    assert "target" in DockerDevWorkspace.model_fields


def test_removed_mount_dir_input_fails_loudly():
    with pytest.raises(ValidationError, match="mount_dir has been removed"):
        DockerWorkspace.model_validate(
            {"server_image": "test:latest", "mount_dir": "/tmp/old"}
        )


def _start_docker_workspace(
    **kwargs: Any,
) -> tuple[DockerWorkspace, list[str], dict[str, str]]:
    """Start a workspace against a fake docker CLI.

    Returns the workspace, the ``docker run`` arguments and the environment
    of the ``docker`` process.
    """
    process_env: dict[str, str] = {}

    def execute(cmd, env=None, **kwargs):
        if cmd[:2] == ["docker", "run"]:
            process_env.update(env or {})
        return Mock(returncode=0, stdout="container_123", stderr="")

    with (
        patch(
            "openhands.workspace.docker.workspace.check_port_available",
            return_value=True,
        ),
        patch(
            "openhands.workspace.docker.workspace.execute_command",
            side_effect=execute,
        ) as mock_exec,
        patch("openhands.workspace.docker.workspace._run_docker", mock_exec),
        patch.object(DockerWorkspace, "_wait_for_health"),
        patch("openhands.workspace.docker.workspace.RemoteWorkspace.model_post_init"),
    ):
        workspace = DockerWorkspace(
            server_image="test:latest",
            host_port=32100,
            detach_logs=False,
            **kwargs,
        )
        run_cmd = next(
            call.args[0]
            for call in mock_exec.call_args_list
            if call.args[0][:2] == ["docker", "run"]
        )
        workspace._container_id = None

    return workspace, run_cmd, process_env


def _container_env(run_cmd: list[str], process_env: dict[str, str]) -> dict[str, str]:
    """Resolve the ``-e`` flags the way docker does."""
    image = run_cmd.index("test:latest")
    result: dict[str, str] = {}
    for index, arg in enumerate(run_cmd[:image]):
        if arg != "-e":
            continue
        name, separator, value = run_cmd[index + 1].partition("=")
        if separator:
            result[name] = value
        elif name in process_env:
            result[name] = process_env[name]
    return result


def _session_env(env: dict[str, str]) -> dict[str, str]:
    return {
        name: value
        for name, value in env.items()
        if name == "SESSION_API_KEY" or name.startswith("OH_SESSION_API_KEYS")
    }


@pytest.fixture
def no_session_key_env(monkeypatch):
    for key in list(os.environ):
        if key == "SESSION_API_KEY" or key.startswith("OH_SESSION_API_KEYS"):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("OH_SECRET_KEY", raising=False)
    return monkeypatch


def test_exit_sends_completion_callback(mock_docker_workspace, monkeypatch):
    monkeypatch.setenv("AUTOMATION_CALLBACK_URL", "https://svc.test/complete")
    workspace, _ = mock_docker_workspace()

    with patch("httpx.Client") as MockClient:
        mock_client = MagicMock()
        mock_client.post.return_value.status_code = 200
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        MockClient.return_value = mock_client

        workspace.__exit__(None, None, None)

        mock_client.post.assert_called_once()
        assert mock_client.post.call_args.args[0] == "https://svc.test/complete"


def test_cleanup_without_image_deletion(mock_docker_workspace):
    """Test that cleanup with cleanup_image=False does not delete the image."""
    workspace, mock_exec = mock_docker_workspace(cleanup_image=False)

    # Call cleanup
    workspace.cleanup()

    # Verify docker rmi was NOT called
    calls = mock_exec.call_args_list
    rmi_calls = [c for c in calls if c[0] and "rmi" in str(c[0])]
    assert len(rmi_calls) == 0


def test_cleanup_with_image_deletion(mock_docker_workspace):
    """Test that cleanup with cleanup_image=True deletes the Docker image."""
    workspace, mock_exec = mock_docker_workspace(cleanup_image=True)

    # Call cleanup
    workspace.cleanup()

    # Verify docker rmi was called with correct arguments
    calls = mock_exec.call_args_list
    rmi_calls = [c for c in calls if c[0] and "rmi" in str(c[0])]
    assert len(rmi_calls) == 1

    # Verify the command includes -f flag and correct image name
    rmi_call_args = rmi_calls[0][0][0]
    assert "docker" in rmi_call_args
    assert "rmi" in rmi_call_args
    assert "-f" in rmi_call_args
    assert "test:latest" in rmi_call_args


def test_cleanup_from_log_thread_still_stops_container(mock_docker_workspace):
    """__del__ may run cleanup() on the logs thread when it drops the last ref."""
    workspace, mock_exec = mock_docker_workspace()
    workspace._stop_logs = threading.Event()
    errors: list[Exception] = []

    def run_cleanup():
        try:
            workspace.cleanup()
        except Exception as e:
            errors.append(e)

    workspace._logs_thread = threading.Thread(target=run_cleanup)
    workspace._logs_thread.start()
    workspace._logs_thread.join(timeout=5)

    assert errors == []
    stop_calls = [c.args[0] for c in mock_exec.call_args_list if "stop" in c.args[0]]
    assert stop_calls == [["docker", "stop", "container_id_123"]]


def test_docker_network(mock_docker_workspace):
    """Test that specifying `network` passes the value to Docker."""

    # We need to mock things that _start_container calls before and after docker run
    with (
        patch(
            "openhands.workspace.docker.workspace.check_port_available",
            return_value=True,
        ),
        patch(
            "openhands.workspace.docker.workspace.find_available_tcp_port",
            return_value=8000,
        ),
        patch.object(DockerWorkspace, "_wait_for_health"),
    ):
        # Use a custom network name
        network_name = "my-custom-network"
        workspace, mock_exec = mock_docker_workspace(network=network_name)

        # Clear mock_exec and ensure docker run returns a container ID
        mock_exec.reset_mock()
        mock_exec.return_value = Mock(returncode=0, stdout="container_123", stderr="")

        # Trigger the container startup (it's normally called in model_post_init
        # but the fixture mocks it out to allow manual testing)
        workspace._start_container("test:latest", None)

        # Verify docker run was called with --network
        all_calls = [call[0][0] for call in mock_exec.call_args_list]
        run_cmd = next(cmd for cmd in all_calls if "run" in cmd)

        assert "--network" in run_cmd
        network_index = run_cmd.index("--network")
        assert run_cmd[network_index + 1] == network_name


def test_docker_workspace_publishes_ports_on_loopback(mock_docker_workspace):
    with (
        patch(
            "openhands.workspace.docker.workspace.check_port_available",
            return_value=True,
        ),
        patch.object(DockerWorkspace, "_wait_for_health"),
    ):
        with patch.object(DockerWorkspace, "_start_container"):
            workspace = DockerWorkspace(
                server_image="test:latest",
                host_port=8010,
                extra_ports=True,
                detach_logs=False,
            )
        workspace, mock_exec = workspace, mock_docker_workspace()[1]
        mock_exec.reset_mock()
        mock_exec.return_value = Mock(returncode=0, stdout="container_123", stderr="")

        workspace._start_container("test:latest", None)

        run_cmd = next(
            call[0][0] for call in mock_exec.call_args_list if "run" in call[0][0]
        )
        assert "127.0.0.1:8010:8000" in run_cmd
        assert "127.0.0.1:8011:8001" in run_cmd
        assert run_cmd[run_cmd.index("--host") + 1] == "0.0.0.0"


@pytest.mark.parametrize(
    ("env", "expected"),
    [
        ({"SESSION_API_KEY": "legacy-key"}, "legacy-key"),
        ({"OH_SESSION_API_KEYS_0": "current-key"}, "current-key"),
        (
            {
                "SESSION_API_KEY": "legacy-key",
                "OH_SESSION_API_KEYS_0": "current-key",
            },
            "current-key",
        ),
    ],
)
def test_docker_workspace_reuses_session_key_environment(
    no_session_key_env, env, expected
):
    for key, value in env.items():
        no_session_key_env.setenv(key, value)

    workspace, run_cmd, process_env = _start_docker_workspace(
        forward_env=["DEBUG", "SESSION_API_KEY", "OH_SESSION_API_KEYS_0"]
    )

    assert workspace.api_key == expected
    assert _session_env(_container_env(run_cmd, process_env)) == {
        "OH_SESSION_API_KEYS_0": expected
    }
    assert all("-key" not in arg for arg in run_cmd)
    assert _session_env(process_env) == {"OH_SESSION_API_KEYS_0": expected}


def test_docker_workspace_generates_and_hides_session_key(no_session_key_env):
    workspace, run_cmd, process_env = _start_docker_workspace()

    assert workspace.api_key
    assert _session_env(_container_env(run_cmd, process_env)) == {
        "OH_SESSION_API_KEYS_0": workspace.api_key
    }
    assert workspace._headers == {"X-Session-API-Key": workspace.api_key}
    assert workspace.api_key not in repr(workspace)
    assert workspace.model_dump()["api_key"] == REDACTED_SECRET_VALUE
    assert all(workspace.api_key not in arg for arg in run_cmd)
    # A snap-confined docker CLI cannot read files under the system /tmp.
    assert "--env-file" not in run_cmd


def test_docker_workspace_passes_key_unchanged_and_removes_overrides(
    no_session_key_env,
):
    explicit_key = "explicit key $HOME; 'quoted' \"double\" $(id)\nNEXT=1"
    conflicting_env = {
        "SESSION_API_KEY": "legacy-key",
        "OH_SESSION_API_KEYS": "[]",
        "OH_SESSION_API_KEYS_0": "current-key",
        "OH_SESSION_API_KEYS_1": "other-key",
    }
    for key, value in conflicting_env.items():
        no_session_key_env.setenv(key, value)

    workspace, run_cmd, process_env = _start_docker_workspace(
        api_key=explicit_key,
        forward_env=["DEBUG", *conflicting_env],
    )

    assert workspace.api_key == explicit_key
    assert _session_env(_container_env(run_cmd, process_env)) == {
        "OH_SESSION_API_KEYS_0": explicit_key
    }
    assert _session_env(process_env) == {"OH_SESSION_API_KEYS_0": explicit_key}
    assert all(explicit_key not in arg for arg in run_cmd)
    assert not any(value in run_cmd for value in conflicting_env.values())


def test_public_docker_workspace_publishes_ports_on_all_interfaces(
    no_session_key_env,
):
    workspace, run_cmd, process_env = _start_docker_workspace(
        public=True,
        extra_ports=True,
    )

    assert "0.0.0.0:32100:8000" in run_cmd
    assert "0.0.0.0:32101:8001" in run_cmd
    assert _session_env(_container_env(run_cmd, process_env)) == {
        "OH_SESSION_API_KEYS_0": workspace.api_key
    }


@pytest.mark.parametrize(
    ("public", "bind_host"), [(False, "127.0.0.1"), (True, "0.0.0.0")]
)
def test_host_network_docker_workspace_binds_the_server_itself(
    no_session_key_env, public, bind_host
):
    """--network host ignores -p, so the server takes the address and port."""
    workspace, run_cmd, process_env = _start_docker_workspace(
        network="host", public=public
    )

    assert run_cmd[run_cmd.index("--network") + 1] == "host"
    assert "-p" not in run_cmd
    assert run_cmd[run_cmd.index("test:latest") + 1 :] == [
        "--host",
        bind_host,
        "--port",
        "32100",
    ]
    assert _container_env(run_cmd, process_env)["OH_SESSION_API_KEYS_0"] == (
        workspace.api_key
    )


def test_docker_workspace_keeps_forwarded_values_off_the_command_line(
    no_session_key_env,
):
    no_session_key_env.setenv("MY_PROVIDER_TOKEN", "sk-secret $(id)")

    _, run_cmd, process_env = _start_docker_workspace(
        forward_env=["DEBUG", "MY_PROVIDER_TOKEN"]
    )

    assert _container_env(run_cmd, process_env)["MY_PROVIDER_TOKEN"] == (
        "sk-secret $(id)"
    )
    assert all("sk-secret" not in arg for arg in run_cmd)


def test_run_docker_keeps_the_given_environment(capsys):
    """execute_command would strip the keys docker has to pass on."""
    from openhands.workspace.docker.workspace import _run_docker

    env = {**os.environ, "OH_SESSION_API_KEYS_0": "kept", "OH_SECRET_KEY": "kept-too"}
    script = (
        "import os, sys; "
        "print(os.environ.get('OH_SESSION_API_KEYS_0'), end=' '); "
        "print(os.environ.get('OH_SECRET_KEY')); "
        "print('pulling layer', file=sys.stderr); sys.exit(3)"
    )

    proc = _run_docker([sys.executable, "-c", script], env)

    assert proc.stdout.strip() == "kept kept-too"
    assert proc.stderr == "pulling layer\n"
    assert proc.returncode == 3
    assert "pulling layer" in capsys.readouterr().err


def test_docker_workspace_forwards_secret_key_off_the_command_line(
    no_session_key_env,
):
    no_session_key_env.setenv("OH_SECRET_KEY", "stable secret $1")

    _, run_cmd, process_env = _start_docker_workspace(
        forward_env=["DEBUG", "OH_SECRET_KEY"]
    )

    assert _container_env(run_cmd, process_env)["OH_SECRET_KEY"] == "stable secret $1"
    assert all("stable secret" not in arg for arg in run_cmd)


def test_docker_workspace_warns_about_dropped_forwarded_key(no_session_key_env, caplog):
    no_session_key_env.setenv("OH_SESSION_API_KEYS_0", "current-key")
    no_session_key_env.setenv("OH_SESSION_API_KEYS_1", "second-client-key")

    with caplog.at_level(logging.WARNING):
        _start_docker_workspace(
            forward_env=["DEBUG", "OH_SESSION_API_KEYS_0", "OH_SESSION_API_KEYS_1"]
        )

    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1
    assert "OH_SESSION_API_KEYS_1 is listed in forward_env" in warnings[0]
    assert "second-client-key" not in caplog.text


@pytest.mark.parametrize(
    ("environment", "volumes", "expected"),
    [
        ({}, [], None),
        ({}, ["/data:/home/openhands/.openhands"], "A session key was generated"),
        (
            {"OH_SECRET_KEY": "stable"},
            ["/data:/home/openhands/.openhands"],
            None,
        ),
        (
            {"SESSION_API_KEY": "legacy-key", "OH_SESSION_API_KEYS_0": "current-key"},
            ["/data:/home/openhands/.openhands"],
            "SESSION_API_KEY differs from the workspace session key",
        ),
        (
            {"SESSION_API_KEY": "same-key", "OH_SESSION_API_KEYS_0": "same-key"},
            ["/data:/home/openhands/.openhands"],
            None,
        ),
    ],
)
def test_docker_workspace_warns_when_stored_secrets_would_become_unreadable(
    no_session_key_env, caplog, environment, volumes, expected
):
    """The server derives its secret-encryption key from the session key."""
    for name, value in environment.items():
        no_session_key_env.setenv(name, value)

    with caplog.at_level(logging.WARNING):
        workspace, _, _ = _start_docker_workspace(volumes=volumes)

    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    if expected is None:
        assert warnings == []
    else:
        assert len(warnings) == 1
        assert expected in warnings[0]
    assert workspace.api_key not in caplog.text


@pytest.mark.parametrize(
    ("environment", "expected"),
    [
        (
            {"OH_SESSION_API_KEYS_0": "env-key"},
            "OH_SESSION_API_KEYS_0 differs from the workspace session key",
        ),
        ({"OH_SESSION_API_KEYS_0": "env-key", "OH_SECRET_KEY": "stable"}, None),
        ({}, None),
    ],
)
def test_docker_workspace_warns_when_explicit_key_replaces_the_environment_key(
    no_session_key_env, caplog, environment, expected
):
    """An explicit api_key changes the key the server derives its secret from."""
    for name, value in environment.items():
        no_session_key_env.setenv(name, value)

    with caplog.at_level(logging.WARNING):
        workspace, _, _ = _start_docker_workspace(
            api_key="explicit-key", volumes=["/data:/home/openhands/.openhands"]
        )

    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    if expected is None:
        assert warnings == []
    else:
        assert len(warnings) == 1
        assert expected in warnings[0]
    assert workspace.api_key not in caplog.text


def test_docker_workspace_health_retries_when_the_key_check_gets_no_answer(
    no_session_key_env, monkeypatch
):
    """A dropped connection after /health must not end the startup."""
    from http.client import RemoteDisconnected
    from urllib.error import HTTPError, URLError

    workspace, _, _ = _start_docker_workspace(api_key="selected-key")
    failures = [RemoteDisconnected("closed"), URLError("reset"), TimeoutError()]
    health_checks = 0

    def urlopen(request, timeout):
        nonlocal health_checks
        if isinstance(request, str):
            health_checks += 1
            return _response(200)
        if failures:
            raise failures.pop(0)
        if request.get_header("X-session-api-key") == "selected-key":
            return _response(200)
        raise HTTPError(request.full_url, 401, "", {}, None)  # type: ignore[arg-type]

    monkeypatch.setattr(
        "openhands.workspace.docker.workspace.time.sleep", lambda _: None
    )
    with patch("openhands.workspace.docker.workspace.urlopen", urlopen):
        workspace._wait_for_health(timeout=30)

    assert failures == []
    assert health_checks == 4


def _response(status: int) -> MagicMock:
    response = MagicMock()
    response.status = status
    response.__enter__.return_value = response
    return response


@pytest.mark.parametrize(
    ("keyless_status", "keyed_status", "message"),
    [
        (200, 200, "accepted a request without the session key"),
        (204, 204, "accepted a request without the session key"),
        (401, 401, "rejected the session key"),
        (401, 200, None),
        (401, 422, None),
        # A server that waits for deferred initialization answers 503 before
        # it checks the key.
        (503, 503, None),
    ],
)
def test_docker_workspace_health_requires_the_server_to_enforce_the_key(
    no_session_key_env, keyless_status, keyed_status, message
):
    """A healthy server that ignores or lost the key must not be returned."""
    from urllib.error import HTTPError

    workspace, _, _ = _start_docker_workspace(api_key="selected-key")
    probes: list[tuple[str, str | None]] = []

    def urlopen(request, timeout):
        if isinstance(request, str):
            return _response(200)  # /health
        key = request.get_header("X-session-api-key")
        probes.append((request.full_url, key))
        status = keyed_status if key else keyless_status
        if status >= 400:
            raise HTTPError(request.full_url, status, "", {}, None)  # type: ignore[arg-type]
        return _response(status)

    with patch("openhands.workspace.docker.workspace.urlopen", urlopen):
        if message is None:
            workspace._wait_for_health(timeout=5)
        else:
            with pytest.raises(RuntimeError, match=message) as error:
                workspace._wait_for_health(timeout=5)
            assert "selected-key" not in str(error.value)

    assert probes[0] == (
        "http://127.0.0.1:32100/api/bash/bash_events/search?limit=1",
        None,
    )


# ===========================================================================
# health_check_timeout tests for DockerWorkspace and ApptainerWorkspace
# ===========================================================================


@pytest.mark.parametrize("cls", [DockerWorkspace, ApptainerWorkspace])
def test_health_check_timeout_default(cls):
    """Test that health_check_timeout defaults to 120.0 seconds."""
    assert cls.model_fields["health_check_timeout"].default == 120.0


@pytest.mark.parametrize("cls", [DockerWorkspace, ApptainerWorkspace])
def test_health_check_timeout_rejects_non_positive(cls):
    """Test that health_check_timeout rejects zero and negative values."""
    with pytest.raises(ValidationError, match="greater than 0"):
        # Attempt to create with invalid timeout - we need to mock startup
        with patch.object(cls, "model_post_init"):
            cls.model_validate(
                {"server_image": "test:latest", "health_check_timeout": 0}
            )

    with pytest.raises(ValidationError, match="greater than 0"):
        with patch.object(cls, "model_post_init"):
            cls.model_validate(
                {"server_image": "test:latest", "health_check_timeout": -10.0}
            )


def test_docker_workspace_startup_uses_health_check_timeout():
    """Test that _start_container passes health_check_timeout to _wait_for_health."""
    with (
        patch(
            "openhands.workspace.docker.workspace.check_port_available",
            return_value=True,
        ),
        patch(
            "openhands.workspace.docker.workspace.find_available_tcp_port",
            return_value=8000,
        ),
        patch("openhands.workspace.docker.workspace.execute_command") as mock_exec,
        patch("openhands.workspace.docker.workspace._run_docker", mock_exec),
        patch.object(DockerWorkspace, "_wait_for_health") as mock_wait,
        patch("openhands.workspace.docker.workspace.RemoteWorkspace.model_post_init"),
    ):
        mock_exec.return_value = Mock(returncode=0, stdout="container_123", stderr="")
        DockerWorkspace(server_image="test:latest", health_check_timeout=60.0)
        mock_wait.assert_called_once_with(timeout=60.0)


def test_docker_workspace_resume_uses_health_check_timeout():
    """Test that resume() passes health_check_timeout to _wait_for_health."""
    with patch.object(DockerWorkspace, "_start_container"):
        with patch("openhands.workspace.docker.workspace.execute_command") as mock_exec:
            mock_exec.return_value = Mock(returncode=0, stdout="", stderr="")
            workspace = DockerWorkspace(
                server_image="test:latest", health_check_timeout=30.0
            )

    workspace._container_id = "container_id_123"

    with (
        patch("openhands.workspace.docker.workspace.execute_command") as mock_exec,
        patch.object(workspace, "_wait_for_health") as mock_wait,
    ):
        mock_exec.return_value = Mock(returncode=0, stdout="", stderr="")
        workspace.resume()
        mock_wait.assert_called_once_with(timeout=30.0)


def test_apptainer_workspace_startup_uses_health_check_timeout():
    """Test that model_post_init passes health_check_timeout to _wait_for_health."""
    with (
        patch("openhands.workspace.apptainer.workspace.execute_command") as mock_exec,
        patch(
            "openhands.workspace.apptainer.workspace.check_port_available",
            return_value=True,
        ),
        patch(
            "openhands.workspace.apptainer.workspace.find_available_tcp_port",
            return_value=8000,
        ),
        patch.object(
            ApptainerWorkspace, "_prepare_sif_image", return_value="/fake/image.sif"
        ),
        patch.object(ApptainerWorkspace, "_start_container"),
        patch.object(ApptainerWorkspace, "_wait_for_health") as mock_wait,
        patch(
            "openhands.workspace.apptainer.workspace.RemoteWorkspace.model_post_init"
        ),
    ):
        mock_exec.return_value = Mock(returncode=0, stdout="", stderr="")
        ApptainerWorkspace(server_image="test:latest", health_check_timeout=45.0)
        mock_wait.assert_called_once_with(timeout=45.0)


def test_failed_health_check_stops_container(monkeypatch):
    calls: list[list[str]] = []

    def fake_execute_command(cmd, *args, **kwargs):
        calls.append(cmd)
        return Mock(returncode=0, stdout="cid-123\n", stderr="")

    monkeypatch.setattr(
        "openhands.workspace.docker.workspace.execute_command", fake_execute_command
    )
    monkeypatch.setattr(
        "openhands.workspace.docker.workspace._run_docker", fake_execute_command
    )
    monkeypatch.setattr(
        "openhands.workspace.docker.workspace.check_port_available", lambda p: True
    )

    with (
        patch.object(
            DockerWorkspace,
            "_wait_for_health",
            side_effect=RuntimeError("Container failed to become healthy in time"),
        ),
        pytest.raises(RuntimeError, match="healthy") as excinfo,
    ):
        DockerWorkspace(server_image="test:latest", host_port=8123, detach_logs=False)

    # excinfo keeps the half-built workspace alive, so __del__ has not run yet
    # and cannot stand in for a rollback inside the constructor.
    stopped_during_startup = ["docker", "stop", "cid-123"] in calls
    del excinfo
    gc.collect()  # let __del__ run while execute_command is still faked
    assert stopped_during_startup


def test_no_free_port_raises_runtime_error(monkeypatch):
    """find_available_tcp_port() returns -1 when no port in range is free."""
    monkeypatch.setattr(
        "openhands.workspace.docker.workspace.find_available_tcp_port", lambda: -1
    )
    execute_command = MagicMock()
    monkeypatch.setattr(
        "openhands.workspace.docker.workspace.execute_command", execute_command
    )

    with pytest.raises(RuntimeError, match="Port -1 is not available"):
        DockerWorkspace(server_image="test:latest")

    execute_command.assert_not_called()
