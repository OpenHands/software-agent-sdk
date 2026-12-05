"""Test ApptainerWorkspace import and GPU passthrough behavior."""

import gc
import logging
import os
import subprocess
import sys
from unittest.mock import MagicMock, Mock, patch

import pytest


@pytest.fixture
def mock_apptainer_workspace(tmp_path):
    """Fixture to create a mocked ApptainerWorkspace with minimal setup."""
    from openhands.workspace import ApptainerWorkspace

    sif_path = tmp_path / "test.sif"
    sif_path.write_text("fake sif")

    with (
        patch("openhands.workspace.apptainer.workspace.execute_command") as mock_exec,
        patch(
            "openhands.workspace.apptainer.workspace.check_port_available",
            return_value=True,
        ),
    ):
        mock_exec.return_value = Mock(returncode=0, stdout="", stderr="")

        def _create_workspace(
            *,
            enable_gpu: bool = False,
            extra_bind_mounts: list[str] | None = None,
            **kwargs,
        ):
            with (
                patch.object(ApptainerWorkspace, "_start_container"),
                patch.object(ApptainerWorkspace, "_wait_for_health"),
            ):
                workspace = ApptainerWorkspace(
                    sif_file=str(sif_path),
                    host_port=8000,
                    detach_logs=False,
                    enable_gpu=enable_gpu,
                    extra_bind_mounts=extra_bind_mounts or [],
                    **kwargs,
                )

            return workspace, mock_exec

        yield _create_workspace


def test_apptainer_workspace_import():
    """Test that ApptainerWorkspace can be imported from the package."""
    from openhands.workspace import ApptainerWorkspace

    assert ApptainerWorkspace is not None
    assert hasattr(ApptainerWorkspace, "__init__")


def test_apptainer_workspace_inheritance():
    """Test that ApptainerWorkspace inherits from RemoteWorkspace."""
    from openhands.sdk.workspace import RemoteWorkspace
    from openhands.workspace import ApptainerWorkspace

    assert issubclass(ApptainerWorkspace, RemoteWorkspace)


def test_apptainer_workspace_has_gpu_field():
    """Test that ApptainerWorkspace exposes the GPU passthrough option."""
    from openhands.workspace import ApptainerWorkspace

    assert "enable_gpu" in ApptainerWorkspace.model_fields


@pytest.mark.parametrize("enable_gpu", [False, True])
def test_apptainer_workspace_gpu_passthrough_flag(
    mock_apptainer_workspace, enable_gpu: bool
):
    """Test that GPU passthrough toggles the Apptainer --nv flag."""
    workspace, _ = mock_apptainer_workspace(enable_gpu=enable_gpu)

    fake_process = Mock(stdout=None)
    with patch(
        "openhands.workspace.apptainer.workspace.subprocess.Popen",
        return_value=fake_process,
    ) as mock_popen:
        workspace._start_container()

    run_cmd = mock_popen.call_args.args[0]

    assert run_cmd[:2] == ["apptainer", "run"]
    assert ("--nv" in run_cmd) is enable_gpu
    assert workspace._sif_path in run_cmd

    workspace._process = None
    workspace._instance_name = None


def test_apptainer_workspace_extra_bind_mounts(mock_apptainer_workspace, monkeypatch):
    """Test that explicit and environment-provided bind mounts reach Apptainer."""
    monkeypatch.setenv("OPENHANDS_APPTAINER_EXTRA_BINDS", "/env/src:/env/dst:ro")
    workspace, _ = mock_apptainer_workspace(
        extra_bind_mounts=["/host/tokenizer:/host/tokenizer:ro"]
    )

    fake_process = Mock(stdout=None)
    with patch(
        "openhands.workspace.apptainer.workspace.subprocess.Popen",
        return_value=fake_process,
    ) as mock_popen:
        workspace._start_container()

    run_cmd = mock_popen.call_args.args[0]

    assert "--bind" in run_cmd
    assert "/host/tokenizer:/host/tokenizer:ro" in run_cmd
    assert "/env/src:/env/dst:ro" in run_cmd

    workspace._process = None
    workspace._instance_name = None


NASTY_KEY = "selected key $HOME; 'quoted' \"double\" $(id) `id`"


def _start(workspace) -> tuple[list[str], dict[str, str]]:
    with patch(
        "openhands.workspace.apptainer.workspace.subprocess.Popen",
        return_value=Mock(stdout=None),
    ) as mock_popen:
        workspace._start_container()
    workspace._process = None
    workspace._instance_name = None
    return mock_popen.call_args.args[0], mock_popen.call_args.kwargs["env"]


@pytest.fixture
def no_session_key_env(monkeypatch):
    for name in list(os.environ):
        if "SESSION_API_KEY" in name or "OH_SECRET_KEY" in name:
            monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_apptainer_workspace_secures_default_launch(
    mock_apptainer_workspace, no_session_key_env
):
    from openhands.sdk.utils.pydantic_secrets import REDACTED_SECRET_VALUE

    workspace, _ = mock_apptainer_workspace()

    assert workspace.api_key
    assert workspace.api_key not in repr(workspace)
    assert workspace.model_dump()["api_key"] == REDACTED_SECRET_VALUE
    assert workspace.host == f"http://127.0.0.1:{workspace.host_port}"

    run_cmd, process_env = _start(workspace)

    assert run_cmd[run_cmd.index("--host") + 1] == "127.0.0.1"
    assert "--env-file" not in run_cmd
    assert all(workspace.api_key not in arg for arg in run_cmd)
    # The default launch uses --compat, which keeps only prefixed variables.
    assert process_env["APPTAINERENV_OH_SESSION_API_KEYS_0"] == workspace.api_key
    assert "OH_SESSION_API_KEYS_0" not in process_env


def test_public_apptainer_workspace_requires_key(
    mock_apptainer_workspace, no_session_key_env
):
    workspace, _ = mock_apptainer_workspace(public=True)

    run_cmd, process_env = _start(workspace)

    assert run_cmd[run_cmd.index("--host") + 1] == "0.0.0.0"
    assert workspace.api_key
    assert process_env["APPTAINERENV_OH_SESSION_API_KEYS_0"] == workspace.api_key


@pytest.mark.parametrize(
    ("environment", "expected"),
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
        (
            {"SESSION_API_KEY": "legacy-key", "OH_SESSION_API_KEYS_0": ""},
            "legacy-key",
        ),
    ],
)
def test_apptainer_workspace_reuses_operator_session_key(
    mock_apptainer_workspace, no_session_key_env, environment, expected
):
    for name, value in environment.items():
        no_session_key_env.setenv(name, value)

    workspace, _ = mock_apptainer_workspace()

    assert workspace.api_key == expected


def test_apptainer_workspace_explicit_key_wins(
    mock_apptainer_workspace, no_session_key_env
):
    no_session_key_env.setenv("OH_SESSION_API_KEYS_0", "current-key")

    workspace, _ = mock_apptainer_workspace(api_key="explicit-key")

    assert workspace.api_key == "explicit-key"


@pytest.mark.parametrize("enable_docker_compat", [False, True])
def test_apptainer_workspace_passes_key_unchanged_and_removes_overrides(
    mock_apptainer_workspace, monkeypatch, enable_docker_compat
):
    overrides = {
        "SESSION_API_KEY": "legacy-key",
        "OH_SESSION_API_KEYS": "[]",
        "OH_SESSION_API_KEYS_1": "other-key",
        "APPTAINERENV_OH_SESSION_API_KEYS": "[]",
        "APPTAINERENV_OH_SESSION_API_KEYS_0": "override-key",
        "SINGULARITYENV_SESSION_API_KEY": "override-key",
    }
    for name, value in overrides.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("DEBUG", "1")
    workspace, _ = mock_apptainer_workspace(
        api_key=NASTY_KEY,
        enable_docker_compat=enable_docker_compat,
        forward_env=["DEBUG", *overrides],
    )

    run_cmd, process_env = _start(workspace)

    # Apptainer shell-evaluates --env and --env-file values, so the key must
    # reach it only through the process environment.
    assert "--env-file" not in run_cmd
    assert "--env" not in run_cmd
    assert all(NASTY_KEY not in arg for arg in run_cmd)
    assert all(not any(name in arg for name in overrides) for arg in run_cmd)
    assert process_env["APPTAINERENV_DEBUG"] == "1"
    session_env = {
        name: value for name, value in process_env.items() if "SESSION_API_KEY" in name
    }
    # The image's own ENV beats a plain inherited variable, so the prefixed
    # form is used in both modes. Outside --compat Apptainer would
    # shell-evaluate it without --no-eval.
    assert session_env == {"APPTAINERENV_OH_SESSION_API_KEYS_0": NASTY_KEY}
    assert ("--compat" in run_cmd) is enable_docker_compat
    assert ("--no-eval" in run_cmd) is not enable_docker_compat


@pytest.mark.parametrize("enable_docker_compat", [True, False])
def test_apptainer_workspace_forwards_secret_key_off_the_command_line(
    mock_apptainer_workspace, no_session_key_env, enable_docker_compat
):
    name = "APPTAINERENV_OH_SECRET_KEY"
    no_session_key_env.setenv("OH_SECRET_KEY", "stable secret $1")
    workspace, _ = mock_apptainer_workspace(
        enable_docker_compat=enable_docker_compat,
        forward_env=["DEBUG", "OH_SECRET_KEY"],
    )

    run_cmd, process_env = _start(workspace)

    assert process_env[name] == "stable secret $1"
    assert all("stable secret" not in arg for arg in run_cmd)


@pytest.mark.parametrize("enable_docker_compat", [False, True])
def test_apptainer_workspace_keeps_forwarded_values_off_the_command_line(
    mock_apptainer_workspace, no_session_key_env, enable_docker_compat
):
    """Apptainer shell-evaluates --env values, so none are passed that way."""
    no_session_key_env.setenv("MY_PROVIDER_TOKEN", "a$(echo PWNED)b")
    workspace, _ = mock_apptainer_workspace(
        enable_docker_compat=enable_docker_compat,
        forward_env=["DEBUG", "MY_PROVIDER_TOKEN"],
    )

    run_cmd, process_env = _start(workspace)

    assert process_env["APPTAINERENV_MY_PROVIDER_TOKEN"] == "a$(echo PWNED)b"
    assert "--env" not in run_cmd
    assert all("PWNED" not in arg for arg in run_cmd)


@pytest.mark.parametrize("enable_docker_compat", [False, True])
def test_apptainer_workspace_forwarded_value_beats_a_stale_prefixed_one(
    mock_apptainer_workspace, no_session_key_env, enable_docker_compat
):
    no_session_key_env.setenv("DEBUG", "1")
    no_session_key_env.setenv("APPTAINERENV_DEBUG", "0")
    workspace, _ = mock_apptainer_workspace(enable_docker_compat=enable_docker_compat)

    _, process_env = _start(workspace)

    assert process_env["APPTAINERENV_DEBUG"] == "1"


@pytest.mark.parametrize("enable_docker_compat", [False, True])
def test_apptainer_workspace_removes_leftover_prefixed_secret_key(
    mock_apptainer_workspace, no_session_key_env, enable_docker_compat
):
    """A prefixed variable overrides the plain one inside the container."""
    no_session_key_env.setenv("OH_SECRET_KEY", "current")
    no_session_key_env.setenv("APPTAINERENV_OH_SECRET_KEY", "leftover")
    no_session_key_env.setenv("SINGULARITYENV_OH_SECRET_KEY", "leftover")
    workspace, _ = mock_apptainer_workspace(enable_docker_compat=enable_docker_compat)

    _, process_env = _start(workspace)

    secret_env = {
        name: value for name, value in process_env.items() if "OH_SECRET_KEY" in name
    }
    assert secret_env == {"APPTAINERENV_OH_SECRET_KEY": "current"}


def test_apptainer_workspace_uses_prefixed_secret_key_when_it_is_the_only_one(
    mock_apptainer_workspace, no_session_key_env, caplog
):
    no_session_key_env.setenv("APPTAINERENV_OH_SECRET_KEY", "only-prefixed")

    with caplog.at_level(logging.WARNING):
        workspace, _ = mock_apptainer_workspace(mount_dir="/data")
    _, process_env = _start(workspace)

    assert process_env["APPTAINERENV_OH_SECRET_KEY"] == "only-prefixed"
    assert "OH_SECRET_KEY is not set" not in caplog.text


def test_apptainer_workspace_warns_about_dropped_prefixed_forwarded_key(
    mock_apptainer_workspace, no_session_key_env, caplog
):
    no_session_key_env.setenv("APPTAINERENV_OH_SESSION_API_KEYS_0", "client-key")

    with caplog.at_level(logging.WARNING):
        mock_apptainer_workspace(
            api_key="workspace-key",
            forward_env=["DEBUG", "APPTAINERENV_OH_SESSION_API_KEYS_0"],
        )

    warnings = [r.getMessage() for r in caplog.records]
    assert len(warnings) == 1
    assert "APPTAINERENV_OH_SESSION_API_KEYS_0 is listed in forward_env" in warnings[0]
    assert "client-key" not in caplog.text


def test_apptainer_workspace_warns_about_dropped_forwarded_key(
    mock_apptainer_workspace, no_session_key_env, caplog
):
    no_session_key_env.setenv("OH_SESSION_API_KEYS_0", "current-key")
    no_session_key_env.setenv("OH_SESSION_API_KEYS_1", "second-client-key")

    with caplog.at_level(logging.WARNING):
        mock_apptainer_workspace(
            forward_env=["DEBUG", "OH_SESSION_API_KEYS_0", "OH_SESSION_API_KEYS_1"]
        )

    warnings = [r.getMessage() for r in caplog.records]
    assert len(warnings) == 1
    assert "OH_SESSION_API_KEYS_1 is listed in forward_env" in warnings[0]
    assert "second-client-key" not in caplog.text


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        ({}, False),  # --compat without binds keeps nothing between launches
        ({"mount_dir": "/data"}, True),
        ({"enable_docker_compat": False}, True),  # home directory is mounted
    ],
)
def test_apptainer_workspace_warns_when_generated_key_meets_persistent_storage(
    mock_apptainer_workspace, no_session_key_env, caplog, kwargs, expected
):
    no_session_key_env.delenv("OPENHANDS_APPTAINER_EXTRA_BINDS", raising=False)

    with caplog.at_level(logging.WARNING):
        workspace, _ = mock_apptainer_workspace(**kwargs)

    assert ("OH_SECRET_KEY is not set" in caplog.text) is expected
    assert workspace.api_key not in caplog.text


def _response(status: int) -> MagicMock:
    response = MagicMock()
    response.status = status
    response.__enter__.return_value = response
    return response


@pytest.mark.parametrize(
    ("keyless_status", "keyed_status", "message"),
    [
        (200, 200, "accepted a request without the session key"),
        (401, 401, "rejected the session key"),
    ],
)
def test_apptainer_workspace_fails_when_server_does_not_enforce_the_key(
    mock_apptainer_workspace, keyless_status, keyed_status, message
):
    """A healthy server that ignores or lost the key must not be returned."""
    from urllib.error import HTTPError

    workspace, _ = mock_apptainer_workspace(api_key="selected-key")
    seen: list[str | None] = []

    def urlopen(request, timeout):
        if isinstance(request, str):
            return _response(200)  # /health
        key = request.get_header("X-session-api-key")
        seen.append(key)
        status = keyed_status if key else keyless_status
        if status >= 400:
            raise HTTPError(request.full_url, status, "", {}, None)  # type: ignore[arg-type]
        return _response(status)

    with (
        patch("openhands.workspace.apptainer.workspace.urlopen", urlopen),
        patch("openhands.workspace.docker.workspace.urlopen", urlopen),
        pytest.raises(RuntimeError, match=message) as error,
    ):
        workspace._wait_for_health(timeout=5)

    assert seen[0] is None
    assert "selected-key" not in str(error.value)


def test_apptainer_workspace_health_passes_when_key_is_enforced(
    mock_apptainer_workspace, monkeypatch
):
    """The key check retries when a probe gets no answer."""
    from http.client import RemoteDisconnected
    from urllib.error import HTTPError

    workspace, _ = mock_apptainer_workspace(api_key="selected-key")
    failures: list[Exception] = [RemoteDisconnected("closed")]
    monkeypatch.setattr(
        "openhands.workspace.apptainer.workspace.time.sleep", lambda _: None
    )

    def urlopen(request, timeout):
        if isinstance(request, str):
            return _response(200)
        if failures:
            raise failures.pop(0)
        if request.get_header("X-session-api-key") == "selected-key":
            return _response(200)
        raise HTTPError(request.full_url, 401, "", {}, None)  # type: ignore[arg-type]

    with (
        patch("openhands.workspace.apptainer.workspace.urlopen", urlopen),
        patch("openhands.workspace.docker.workspace.urlopen", urlopen),
    ):
        workspace._wait_for_health(timeout=5)


def test_undrained_logs_do_not_block_server(mock_apptainer_workspace):
    """With detach_logs=False nothing reads the server's output, so no pipe."""
    workspace, _ = mock_apptainer_workspace()  # detach_logs=False

    with patch(
        "openhands.workspace.apptainer.workspace.subprocess.Popen",
        return_value=Mock(stdout=None),
    ) as mock_popen:
        workspace._start_container()

    assert mock_popen.call_args.kwargs["stdout"] is subprocess.DEVNULL

    workspace._process = None
    workspace._instance_name = None


def test_failed_health_check_terminates_server_process(monkeypatch, tmp_path):
    from openhands.workspace import ApptainerWorkspace

    monkeypatch.setattr(
        "openhands.workspace.apptainer.workspace.execute_command",
        Mock(return_value=Mock(returncode=0, stdout="", stderr="")),
    )
    monkeypatch.setattr(
        "openhands.workspace.apptainer.workspace.check_port_available", lambda p: True
    )
    monkeypatch.setattr(
        "openhands.workspace.apptainer.workspace.Path.home", lambda: tmp_path
    )

    # Run a real long-lived child in place of `apptainer run`.
    real_popen = subprocess.Popen
    procs: list[subprocess.Popen] = []

    def fake_popen(cmd, **kwargs):
        proc = real_popen(
            [sys.executable, "-I", "-S", "-c", "import time; time.sleep(30)"],
            **kwargs,
        )
        procs.append(proc)
        return proc

    monkeypatch.setattr(
        "openhands.workspace.apptainer.workspace.subprocess.Popen", fake_popen
    )
    sif = tmp_path / "img.sif"
    sif.write_text("fake sif")

    try:
        with (
            patch.object(
                ApptainerWorkspace,
                "_wait_for_health",
                side_effect=RuntimeError("Container failed to become healthy in time"),
            ),
            pytest.raises(RuntimeError, match="healthy") as excinfo,
        ):
            ApptainerWorkspace(sif_file=str(sif), host_port=8000, detach_logs=False)

        # excinfo keeps the half-built workspace alive, so __del__ has not run yet.
        alive_after_failure = procs[0].poll() is None
        del excinfo
        gc.collect()
        assert not alive_after_failure
    finally:
        for proc in procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            if proc.stdout:
                proc.stdout.close()


def test_exit_sends_completion_callback(mock_apptainer_workspace, monkeypatch):
    monkeypatch.setenv("AUTOMATION_CALLBACK_URL", "https://svc.test/complete")
    workspace, _ = mock_apptainer_workspace()

    with patch("httpx.Client") as MockClient:
        mock_client = MagicMock()
        mock_client.post.return_value.status_code = 200
        mock_client.__enter__ = MagicMock(return_value=mock_client)
        mock_client.__exit__ = MagicMock(return_value=False)
        MockClient.return_value = mock_client

        workspace.__exit__(None, None, None)

        mock_client.post.assert_called_once()
        assert mock_client.post.call_args.args[0] == "https://svc.test/complete"
