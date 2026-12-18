"""Apptainer-based remote workspace implementation."""

import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
from typing import Annotated, Any
from urllib.request import urlopen

from pydantic import Field, PrivateAttr

from openhands.sdk.logger import get_logger
from openhands.sdk.utils.command import execute_command
from openhands.sdk.utils.pydantic_secrets import SecretField
from openhands.sdk.workspace import PlatformType, RemoteWorkspace
from openhands.workspace.docker.workspace import (
    _SECRET_KEY_ENV,
    _SESSION_API_KEY_ENV,
    _is_session_api_key_env as _is_direct_session_api_key_env,
    check_port_available,
    find_available_tcp_port,
    select_session_api_key,
    session_api_key_enforced,
    warn_about_session_key_changes,
)


logger = get_logger(__name__)

_CONTAINER_ENV_PREFIXES = ("APPTAINERENV_", "SINGULARITYENV_")


def _is_session_api_key_env(name: str) -> bool:
    for prefix in _CONTAINER_ENV_PREFIXES:
        if name.startswith(prefix):
            name = name.removeprefix(prefix)
            break
    return _is_direct_session_api_key_env(name)


def _configured_secret_key() -> str | None:
    """Return OH_SECRET_KEY, or its Apptainer-prefixed form when only that is set."""
    for prefix in ("", *_CONTAINER_ENV_PREFIXES):
        value = os.environ.get(f"{prefix}{_SECRET_KEY_ENV}")
        if value:
            return value
    return None


class ApptainerWorkspace(RemoteWorkspace):
    """Remote workspace that sets up and manages an Apptainer container.

    This workspace creates an Apptainer container running a pre-built OpenHands
    agent server image, waits for it to become healthy, and then provides remote
    workspace operations through the container's HTTP API.

    Apptainer (formerly Singularity) is a container runtime that doesn't require
    root access, making it ideal for HPC and shared computing environments.

    Note: This class only works with pre-built images. It does not support
    building images on-the-fly from a base image.

    Example:
        with ApptainerWorkspace(
            server_image="ghcr.io/openhands/agent-server:latest-python"
        ) as workspace:
            result = workspace.execute_command("ls -la")
    """

    # Override parent fields with defaults
    working_dir: str = Field(
        default="/workspace",
        description="Working directory inside the container.",
    )
    host: str = Field(
        default="",
        description=("Remote host URL (set automatically during container startup)."),
    )
    api_key: Annotated[str | None, SecretField(redact_as_text=True)] = Field(
        default=None,
        repr=False,
        description="API key for authenticating with the agent server.",
    )

    # Apptainer-specific configuration
    server_image: str | None = Field(
        default=None,
        description="Pre-built agent server image to use.",
    )
    sif_file: str | None = Field(
        default=None,
        description=(
            "Path to existing Apptainer SIF file. If provided, skips image pull. "
            "Mutually exclusive with server_image."
        ),
    )
    host_port: int | None = Field(
        default=None,
        description="Port to bind the container to. If None, finds available port.",
    )
    forward_env: list[str] = Field(
        default_factory=lambda: ["DEBUG"],
        description="Environment variables to forward to the container.",
    )
    public: bool = Field(
        default=False,
        description=(
            "Whether to bind the agent server to all host interfaces instead of "
            "loopback. Authentication remains required."
        ),
    )
    mount_dir: str | None = Field(
        default=None,
        description="Optional host directory to mount into the container.",
    )
    extra_bind_mounts: list[str] = Field(
        default_factory=list,
        description=(
            "Additional Apptainer bind mount specs to pass as --bind values. "
            "Use src[:dest[:opts]] syntax. OPENHANDS_APPTAINER_EXTRA_BINDS can "
            "also provide comma-separated bind specs."
        ),
    )
    detach_logs: bool = Field(
        default=True, description="Whether to stream container logs in background."
    )
    platform: PlatformType = Field(
        default="linux/amd64", description="Platform for the Docker image."
    )
    extra_ports: bool = Field(
        default=False,
        description="Whether to expose the additional VSCode port.",
    )
    enable_gpu: bool = Field(
        default=False,
        description="Whether to enable GPU support with --nv.",
    )
    cache_dir: str | None = Field(
        default=None,
        description=(
            "Directory for Apptainer cache and SIF files. "
            "Defaults to ~/.apptainer_cache"
        ),
    )
    use_fakeroot: bool = Field(
        default=True,
        description=(
            "Whether to use --fakeroot for consistent file ownership. "
            "Set to False if fakeroot is not supported in your environment."
        ),
    )

    enable_docker_compat: bool = Field(
        default=True,
        description=(
            "Whether to use --compat for maximum Docker compatibility. "
            "Check this URL for documentation: "
            "https://apptainer.org/docs/user/main/docker_and_oci.html#docker-like-compat-flag"
            " Set to False if you want custom Apptainer behavior."
        ),
    )

    disable_mount_locations: list[str] = Field(
        default=["hostfs", "bind-paths"],
        description=(
            "List of locations to disable mounting for. "
            "Helpful for disabling system-level mounts/binds from apptainer.conf. "
            "Check this URL for documentation: "
            "https://apptainer.org/docs/user/main/bind_paths_and_mounts.html. "
            "Specify locations to disable mounts for custom Apptainer behavior."
        ),
    )
    health_check_timeout: float = Field(
        default=120.0,
        gt=0.0,
        description="Timeout in seconds to wait for container health check to pass.",
    )

    _instance_name: str | None = PrivateAttr(default=None)
    _logs_thread: threading.Thread | None = PrivateAttr(default=None)
    _stop_logs: threading.Event = PrivateAttr(default_factory=threading.Event)
    _sif_path: str = PrivateAttr()
    _process: subprocess.Popen[str] | None = PrivateAttr(default=None)

    def model_post_init(self, context: Any) -> None:
        """Set up the Apptainer container and initialize the remote workspace."""
        # Validate that exactly one of server_image or sif_file is provided
        # This must be done here (not in model_validator) because model_post_init
        # runs before model_validator in Pydantic
        sources = [self.server_image, self.sif_file]
        if sum(x is not None for x in sources) != 1:
            raise ValueError("Exactly one of 'server_image' or 'sif_file' must be set.")

        # Determine port
        if self.host_port is None:
            self.host_port = find_available_tcp_port()
        else:
            self.host_port = int(self.host_port)

        if not check_port_available(self.host_port):
            raise RuntimeError(f"Port {self.host_port} is not available")

        if self.extra_ports:
            if not check_port_available(self.host_port + 1):
                raise RuntimeError(
                    f"Port {self.host_port + 1} is not available for VSCode"
                )

        # Ensure apptainer is available
        apptainer_ver = execute_command(["apptainer", "version"]).returncode
        if apptainer_ver != 0:
            raise RuntimeError(
                "Apptainer is not available. Please install Apptainer from "
                "https://apptainer.org/docs/user/main/quick_start.html"
            )

        # Set up cache directory
        if self.cache_dir is None:
            self.cache_dir = str(Path.home() / ".apptainer_cache")
        os.makedirs(self.cache_dir, exist_ok=True)

        # Build or use existing SIF file
        if self.sif_file:
            if not Path(self.sif_file).exists():
                raise RuntimeError(f"SIF file not found: {self.sif_file}")
            self._sif_path = self.sif_file
            logger.info("Using existing SIF file: %s", self._sif_path)
        else:
            self._sif_path = self._prepare_sif_image()

        api_key, generated = select_session_api_key(self.api_key)
        object.__setattr__(self, "api_key", api_key)
        warn_about_session_key_changes(
            api_key=api_key,
            generated=generated,
            forward_env=self.forward_env,
            # Without --compat Apptainer mounts the home directory.
            persistent=not self.enable_docker_compat
            or bool(self.mount_dir or self.extra_bind_mounts)
            or bool(os.getenv("OPENHANDS_APPTAINER_EXTRA_BINDS", "").strip()),
            secret_key_set=_configured_secret_key() is not None,
            is_session_key=_is_session_api_key_env,
        )

        # Run container
        self._instance_name = f"agent-server-{uuid.uuid4()}"
        try:
            self._start_container()

            # Set host for RemoteWorkspace to use
            object.__setattr__(self, "host", f"http://127.0.0.1:{self.host_port}")

            # Wait for container to be healthy
            self._wait_for_health(timeout=self.health_check_timeout)
            logger.info("Apptainer workspace is ready at %s", self.host)

            # Now initialize the parent RemoteWorkspace with the container URL
            super().model_post_init(context)
        except BaseException:
            # A failed startup never returns a workspace to clean up, so stop
            # the `apptainer run` process that may already be running.
            self.cleanup()
            raise

    def _prepare_sif_image(self) -> str:
        """Prepare the SIF image file from server_image."""
        if self.server_image is None:
            raise RuntimeError("server_image must be set")

        docker_image = self.server_image

        # Convert Docker image to SIF
        assert self.cache_dir is not None, "cache_dir must be set in model_post_init"
        sif_name = docker_image.replace(":", "_").replace("/", "_") + ".sif"
        sif_path = os.path.join(self.cache_dir, sif_name)

        if Path(sif_path).exists():
            logger.info("Using cached SIF file: %s", sif_path)
            return sif_path

        logger.info("Pulling and converting Docker image to SIF: %s", docker_image)
        # Use apptainer pull to directly convert from Docker registry
        # This doesn't require Docker daemon
        pull_cmd = [
            "apptainer",
            "pull",
            sif_path,
            f"docker://{docker_image}",
        ]
        proc = execute_command(pull_cmd)
        if proc.returncode != 0:
            raise RuntimeError(
                f"Failed to pull and convert Docker image: {proc.stderr}"
            )

        logger.info("SIF file created: %s", sif_path)
        return sif_path

    def _start_container(self) -> None:
        """Start the Apptainer container instance."""
        # Pass every variable through the environment of the apptainer
        # process, so the values stay off the command line. Remove inherited
        # session-key and secret-key variables so they cannot override the
        # selected ones.
        assert self.api_key is not None
        secret_key_names = {
            f"{prefix}{_SECRET_KEY_ENV}" for prefix in ("", *_CONTAINER_ENV_PREFIXES)
        }
        process_env = {
            key: value
            for key, value in os.environ.items()
            if not _is_session_api_key_env(key) and key not in secret_key_names
        }
        container_env = {_SESSION_API_KEY_ENV: self.api_key}
        secret_key = _configured_secret_key()
        if secret_key:
            container_env[_SECRET_KEY_ENV] = secret_key
        for key in self.forward_env:
            if key in secret_key_names or _is_session_api_key_env(key):
                continue
            if os.environ.get(key):
                container_env[key] = os.environ[key]
        # Use the prefixed form in both modes. --compat drops the inherited
        # environment, and without --compat the image's own ENV wins over a
        # plain inherited variable but not over a prefixed one.
        for key, value in container_env.items():
            process_env[f"{_CONTAINER_ENV_PREFIXES[0]}{key}"] = value

        # Prepare bind mounts
        bind_args: list[str] = []
        if self.mount_dir:
            mount_path = "/workspace"
            bind_args += ["--bind", f"{self.mount_dir}:{mount_path}"]
            logger.info(
                "Mounting host dir %s to container path %s",
                self.mount_dir,
                mount_path,
            )
        env_extra_binds = [
            item.strip()
            for item in os.getenv("OPENHANDS_APPTAINER_EXTRA_BINDS", "").split(",")
            if item.strip()
        ]
        for bind_spec in [*self.extra_bind_mounts, *env_extra_binds]:
            bind_args += ["--bind", bind_spec]
            logger.info("Adding Apptainer bind mount: %s", bind_spec)

        # Build container options
        container_opts: list[str] = []

        # Add fakeroot for consistent file ownership (user appears as root)
        if self.use_fakeroot:
            container_opts.append("--fakeroot")
        if self.enable_docker_compat:
            container_opts.append("--compat")
        else:
            # Apptainer shell-evaluates prefixed variables unless told not to.
            # --compat already implies this.
            container_opts.append("--no-eval")
        if self.enable_gpu:
            container_opts.append("--nv")
        if self.disable_mount_locations:
            for loc in self.disable_mount_locations:
                container_opts += [
                    "--no-mount",
                    loc,
                ]  # Disable specified mount locations

        # Run the agent server using apptainer run to respect the image's entrypoint
        # This works with both 'source' and 'binary' build targets
        # Uses the pre-configured entrypoints from agent-server Dockerfile
        server_cmd = [
            "apptainer",
            "run",
            *container_opts,
            *bind_args,
            self._sif_path,
            "--host",
            "0.0.0.0" if self.public else "127.0.0.1",
            "--port",
            str(self.host_port),
        ]

        # Start the server process in the background in separate process group.
        # Without a log thread nothing reads a pipe, and a full pipe would block
        # the server, so its output is discarded instead.
        self._process = subprocess.Popen(
            server_cmd,
            stdout=subprocess.PIPE if self.detach_logs else subprocess.DEVNULL,
            stderr=subprocess.STDOUT,
            text=True,
            start_new_session=True,
            env=process_env,
        )

        # Optionally stream logs in background
        if self.detach_logs:
            self._logs_thread = threading.Thread(target=self._stream_logs, daemon=True)
            self._logs_thread.start()

    def _stream_logs(self) -> None:
        """Stream container logs to stdout in the background."""
        if not self._process or not self._process.stdout:
            return
        try:
            for line in iter(self._process.stdout.readline, ""):
                if self._stop_logs.is_set():
                    break
                if line:
                    sys.stdout.write(f"[APPTAINER] {line}")
                    sys.stdout.flush()
        except Exception as e:
            sys.stderr.write(f"Error streaming apptainer logs: {e}\n")
        finally:
            try:
                self._stop_logs.set()
            except Exception:
                pass

    def _wait_for_health(self, *, timeout: float) -> None:
        """Wait for the container to become healthy."""
        start = time.time()
        health_url = f"http://127.0.0.1:{self.host_port}/health"

        while time.time() - start < timeout:
            try:
                with urlopen(health_url, timeout=1.0) as resp:
                    healthy = 200 <= getattr(resp, "status", 200) < 300
            except Exception:
                healthy = False
            assert self.api_key is not None
            if healthy and session_api_key_enforced(
                f"http://127.0.0.1:{self.host_port}", self.api_key
            ):
                return

            # Check if process is still running
            if self._process and self._process.poll() is not None:
                # Process has terminated
                raise RuntimeError(
                    f"Container process stopped unexpectedly with "
                    f"exit code {self._process.returncode}"
                )

            time.sleep(1)
        raise RuntimeError("Container failed to become healthy in time")

    def __enter__(self) -> "ApptainerWorkspace":
        """Context manager entry - returns the workspace itself."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:  # type: ignore[no-untyped-def]
        """Send the completion callback, then clean up the Apptainer container."""
        try:
            super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            self.cleanup()

    def __del__(self) -> None:
        """Clean up the Apptainer container when the workspace is destroyed."""
        # Guard against accessing private attributes during interpreter shutdown
        if getattr(self, "__pydantic_private__", None) is not None:
            self.cleanup()

    def cleanup(self) -> None:
        """Stop and remove the Apptainer container."""
        if getattr(self, "_instance_name", None):
            # Stop logs streaming
            self._stop_logs.set()
            if self._logs_thread and self._logs_thread.is_alive():
                self._logs_thread.join(timeout=2)

            # Terminate the server process if running
            if self._process:
                try:
                    logger.info("Terminating Apptainer process...")
                    pgid = os.getpgid(self._process.pid)
                    os.killpg(pgid, signal.SIGTERM)
                    self._process.wait(timeout=5)
                except Exception as e:
                    logger.warning("Error terminating process: %s", e)
                    try:
                        pgid = os.getpgid(self._process.pid)
                        os.killpg(pgid, signal.SIGKILL)
                        self._process.wait(timeout=2)
                    except Exception:
                        pass

            self._process = None
            self._instance_name = None
