"""Docker-based remote workspace implementation."""

import os
import secrets
import shlex
import subprocess
import sys
import threading
import time
import uuid
from collections.abc import Callable
from http.client import HTTPException
from typing import Annotated, Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from pydantic import Field, PrivateAttr, model_validator

from openhands.sdk.logger import get_logger
from openhands.sdk.utils.command import execute_command, sanitized_env
from openhands.sdk.utils.pydantic_secrets import SecretField
from openhands.sdk.utils.redact import redact_text_secrets
from openhands.sdk.workspace import PlatformType, RemoteWorkspace


logger = get_logger(__name__)

_SESSION_API_KEY_ENV = "OH_SESSION_API_KEYS_0"
_LEGACY_SESSION_API_KEY_ENV = "SESSION_API_KEY"
_SESSION_API_KEYS_ENV = "OH_SESSION_API_KEYS"
_SECRET_KEY_ENV = "OH_SECRET_KEY"


def _is_session_api_key_env(name: str) -> bool:
    return (
        name == _LEGACY_SESSION_API_KEY_ENV
        or name == _SESSION_API_KEYS_ENV
        or name.startswith(f"{_SESSION_API_KEYS_ENV}_")
    )


def select_session_api_key(explicit: str | None) -> tuple[str, bool]:
    """Pick the session key for a launch and report whether it was generated.

    Order: the explicit ``api_key``, ``OH_SESSION_API_KEYS_0``,
    ``SESSION_API_KEY``, then a new random key.
    """
    configured = (
        explicit
        or os.environ.get(_SESSION_API_KEY_ENV)
        or os.environ.get(_LEGACY_SESSION_API_KEY_ENV)
    )
    if configured:
        return configured, False
    return secrets.token_urlsafe(32), True


def warn_about_session_key_changes(
    *,
    api_key: str,
    generated: bool,
    forward_env: list[str],
    persistent: bool,
    secret_key_set: bool,
    is_session_key: Callable[[str], bool] = _is_session_api_key_env,
) -> None:
    """Warn about setups that worked before the launcher owned the session key."""
    for name in forward_env:
        if is_session_key(name) and os.environ.get(name, api_key) != api_key:
            logger.warning(
                "%s is listed in forward_env but is not forwarded. The agent "
                "server accepts only the workspace session key, so a client "
                "that sends the value of %s gets HTTP 401.",
                name,
                name,
            )
    if not persistent or secret_key_set:
        return
    if generated:
        logger.warning(
            "A session key was generated for this launch and %s is not set. "
            "The agent server derives its secret-encryption key from the "
            "session key, so secrets saved on a mounted path cannot be read "
            "by the next launch. Set %s, or set %s to a fixed value.",
            _SECRET_KEY_ENV,
            _SECRET_KEY_ENV,
            _SESSION_API_KEY_ENV,
        )
        return
    # Without OH_SECRET_KEY the server derived its encryption key from
    # SESSION_API_KEY, or from OH_SESSION_API_KEYS_0 when that was unset.
    for name in (_LEGACY_SESSION_API_KEY_ENV, _SESSION_API_KEY_ENV):
        previous = os.environ.get(name)
        if not previous:
            continue
        if previous != api_key:
            logger.warning(
                "%s differs from the workspace session key and %s is not set. "
                "Secrets that an earlier launch saved on a mounted path were "
                "encrypted with the %s value. Set %s to that value to keep "
                "reading them.",
                name,
                _SECRET_KEY_ENV,
                name,
                _SECRET_KEY_ENV,
            )
        return


def _probe_status(url: str, headers: dict[str, str]) -> int | None:
    """Return the HTTP status, or None when the server gave no answer."""
    try:
        with urlopen(Request(url, headers=headers), timeout=10.0) as resp:
            return resp.status
    except HTTPError as e:
        return e.code
    except (URLError, OSError, HTTPException):
        return None


def session_api_key_enforced(base_url: str, api_key: str) -> bool:
    """Check that the agent server rejects a missing key and accepts ``api_key``.

    The launcher passes the key through the container runtime. This check
    catches a server that never received it, or received a different value.

    Returns False when a probe got no answer, so the caller can retry. Raises
    RuntimeError when the server answers a request without the key, or
    rejects the key. Any other status, such as the 503 of a server that waits
    for deferred initialization, is not treated as a failure.
    """
    url = f"{base_url.rstrip('/')}/api/bash/bash_events/search?limit=1"
    without_key = _probe_status(url, {})
    if without_key is None:
        return False
    if 200 <= without_key < 300:
        raise RuntimeError(
            "The agent server accepted a request without the session key."
        )
    with_key = _probe_status(url, {"X-Session-API-Key": api_key})
    if with_key is None:
        return False
    if with_key == 401:
        raise RuntimeError(
            "The agent server rejected the session key that the workspace gave it."
        )
    return True


def _run_docker(
    cmd: list[str], env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run a docker command with ``env`` exactly as given.

    ``execute_command`` removes the session and secret keys from the child
    environment, and docker has to pass them on. Like that helper, this logs
    the command and echoes docker's progress output, such as an image pull.
    """
    logger.info("$ %s", redact_text_secrets(shlex.join(cmd)))
    with subprocess.Popen(
        cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
    ) as proc:
        assert proc.stdout is not None and proc.stderr is not None
        stderr_lines: list[str] = []
        for line in proc.stderr:
            sys.stderr.write(line)
            sys.stderr.flush()
            stderr_lines.append(line)
        stdout = proc.stdout.read()
    return subprocess.CompletedProcess(
        cmd, proc.returncode, stdout, "".join(stderr_lines)
    )


def check_port_available(port: int) -> bool:
    """Check if a port is available for binding."""
    import socket

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("0.0.0.0", port))
        return True
    except (OSError, OverflowError):  # OverflowError: port outside 0-65535
        time.sleep(0.1)
        return False
    finally:
        sock.close()


def find_available_tcp_port(
    min_port: int = 30000, max_port: int = 39999, max_attempts: int = 50
) -> int:
    """Find an available TCP port in a specified range."""
    import random

    rng = random.SystemRandom()
    ports = list(range(min_port, max_port + 1))
    rng.shuffle(ports)

    for port in ports[:max_attempts]:
        if check_port_available(port):
            return port
    return -1


class DockerWorkspace(RemoteWorkspace):
    """Remote workspace that sets up and manages a Docker container.

    This workspace creates a Docker container running a pre-built OpenHands agent
    server image, waits for it to become healthy, and then provides remote workspace
    operations through the container's HTTP API.

    Note: This class only works with pre-built images. To build images on-the-fly
    from a base image, use DockerDevWorkspace instead.

    Example:
        with DockerWorkspace(
            server_image="ghcr.io/openhands/agent-server:latest"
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
        description=(
            "Session API key used by the container and workspace connections. "
            "Defaults to OH_SESSION_API_KEYS_0 or SESSION_API_KEY from the "
            "environment. A key is generated when neither variable is set."
        ),
    )

    # Docker-specific configuration
    server_image: str | None = Field(
        default="ghcr.io/openhands/agent-server:latest-python",
        description="Pre-built agent server image to use.",
    )
    host_port: int | None = Field(
        default=None,
        description="Port to bind the container to. If None, finds available port.",
    )
    public: bool = Field(
        default=False,
        description="Whether to publish container ports on all host interfaces.",
    )
    forward_env: list[str] = Field(
        default_factory=lambda: ["DEBUG"],
        description="Environment variables to forward to the container.",
    )
    volumes: list[str] = Field(
        default_factory=list,
        description="Additional volume mounts for the Docker container.",
    )
    detach_logs: bool = Field(
        default=True, description="Whether to stream Docker logs in background."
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
        description="Whether to enable GPU support with --gpus all.",
    )
    cleanup_image: bool = Field(
        default=False,
        description="Whether to delete the Docker image when cleaning up workspace.",
    )
    network: str | None = Field(
        default=None,
        description="Connect a container to the specified Docker network.",
    )
    health_check_timeout: float = Field(
        default=120.0,
        gt=0.0,
        description="Timeout in seconds to wait for container health check to pass.",
    )

    _container_id: str | None = PrivateAttr(default=None)
    _image_name: str | None = PrivateAttr(default=None)
    _logs_thread: threading.Thread | None = PrivateAttr(default=None)
    _stop_logs: threading.Event = PrivateAttr(default_factory=threading.Event)

    @model_validator(mode="before")
    @classmethod
    def _reject_removed_mount_dir(cls, data: Any) -> Any:
        if isinstance(data, dict) and "mount_dir" in data:
            raise ValueError(
                "DockerWorkspace.mount_dir has been removed; use "
                "volumes=['/host/dir:/workspace'] instead."
            )
        return data

    @model_validator(mode="after")
    def _validate_server_image(self):
        """Ensure server_image is set when using DockerWorkspace directly."""
        if self.__class__ is DockerWorkspace and self.server_image is None:
            raise ValueError("server_image must be provided")
        return self

    def model_post_init(self, context: Any) -> None:
        """Set up the Docker container and initialize the remote workspace."""
        api_key, generated = select_session_api_key(self.api_key)
        object.__setattr__(self, "api_key", api_key)
        warn_about_session_key_changes(
            api_key=api_key,
            generated=generated,
            forward_env=self.forward_env,
            persistent=bool(self.volumes),
            secret_key_set=bool(os.environ.get(_SECRET_KEY_ENV)),
        )

        # Subclasses should call get_image() to get the image to use
        # This allows them to build or prepare the image before container startup
        image = self.get_image()
        try:
            self._start_container(image, context)
        except BaseException:
            # A failed startup never returns a workspace to clean up, so stop
            # the container `docker run` may already have started.
            self.cleanup()
            raise

    def get_image(self) -> str:
        """Get the Docker image to use for the container.

        Subclasses can override this to provide custom image resolution logic
        (e.g., building images on-the-fly).

        Returns:
            The Docker image tag to use.
        """
        if self.server_image is None:
            raise ValueError("server_image must be set")
        return self.server_image

    def _start_container(self, image: str, context: Any) -> None:
        """Start the Docker container with the given image.

        This method handles all container lifecycle: port allocation, Docker
        validation, container creation, health checks, and RemoteWorkspace
        initialization.

        Args:
            image: The Docker image tag to use.
            context: The Pydantic context from model_post_init.
        """
        # Store the image name for cleanup
        self._image_name = image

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

        # Ensure docker is available
        docker_ver = execute_command(["docker", "version"]).returncode
        if docker_ver != 0:
            raise RuntimeError(
                "Docker is not available. Please install and start "
                "Docker Desktop/daemon."
            )

        # Prepare Docker run flags
        # Every variable is passed by name. Docker reads the values from its
        # own environment, so they stay off the command line and arrive
        # unchanged.
        assert self.api_key is not None
        process_env = {
            key: value
            for key, value in sanitized_env().items()
            if not _is_session_api_key_env(key)
        }
        container_env = {_SESSION_API_KEY_ENV: self.api_key}
        for key in (_SECRET_KEY_ENV, *self.forward_env):
            if not _is_session_api_key_env(key) and os.environ.get(key):
                container_env[key] = os.environ[key]
        process_env.update(container_env)
        flags: list[str] = []
        for key in container_env:
            flags += ["-e", key]

        for volume in self.volumes:
            flags += ["-v", volume]
            logger.info(f"Adding volume mount: {volume}")

        # Host networking ignores published ports, so the server binds the
        # chosen address and port itself.
        bind_host = "0.0.0.0" if self.public else "127.0.0.1"
        if self.network == "host":
            server_args = ["--host", bind_host, "--port", str(self.host_port)]
        else:
            server_args = ["--host", "0.0.0.0", "--port", "8000"]
            flags += ["-p", f"{bind_host}:{self.host_port}:8000"]
            if self.extra_ports:
                flags += ["-p", f"{bind_host}:{self.host_port + 1}:8001"]  # VSCode

        # Add GPU support if enabled
        if self.enable_gpu:
            flags += ["--gpus", "all"]

        # Connect container to the specified Docker network
        if self.network:
            flags += ["--network", self.network]

        # Run container
        run_cmd = [
            "docker",
            "run",
            "-d",
            "--platform",
            self.platform,
            "--rm",
            "--ulimit",
            "nofile=65536:65536",  # prevent "too many open files" errors
            "--name",
            f"agent-server-{uuid.uuid4()}",
            *flags,
            image,
            *server_args,
        ]
        proc = _run_docker(run_cmd, process_env)
        if proc.returncode != 0:
            raise RuntimeError(f"Failed to run docker container: {proc.stderr}")

        self._container_id = proc.stdout.strip()
        logger.info(f"Started container: {self._container_id}")

        # Optionally stream logs in background
        if self.detach_logs:
            self._logs_thread = threading.Thread(
                target=self._stream_docker_logs, daemon=True
            )
            self._logs_thread.start()

        # Set host for RemoteWorkspace to use
        # The container exposes port 8000, mapped to self.host_port
        # Override parent's host initialization
        if not self.host:
            object.__setattr__(self, "host", f"http://127.0.0.1:{self.host_port}")
        # Wait for container to be healthy
        self._wait_for_health(timeout=self.health_check_timeout)
        logger.info(f"Docker workspace is ready at {self.host}")

        # Now initialize the parent RemoteWorkspace with the container URL
        super().model_post_init(context)

    def _stream_docker_logs(self) -> None:
        """Stream Docker logs to stdout in the background."""
        if not self._container_id:
            return
        try:
            p = subprocess.Popen(
                ["docker", "logs", "-f", self._container_id],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            if p.stdout is None:
                return
            for line in iter(p.stdout.readline, ""):
                if self._stop_logs.is_set():
                    break
                if line:
                    sys.stdout.write(f"[DOCKER] {line}")
                    sys.stdout.flush()
        except Exception as e:
            sys.stderr.write(f"Error streaming docker logs: {e}\n")
        finally:
            try:
                self._stop_logs.set()
            except Exception:
                pass

    def _wait_for_health(self, *, timeout: float) -> None:
        """Wait for the Docker container to become healthy."""
        start = time.time()
        # We can construct the health URL based on self.host if available,
        # or fallback to localhost
        base_url = self.host.rstrip("/")
        health_url = f"{base_url}/health"

        while time.time() - start < timeout:
            try:
                with urlopen(health_url, timeout=1.0) as resp:
                    healthy = 200 <= getattr(resp, "status", 200) < 300
            except Exception:
                healthy = False
            assert self.api_key is not None
            if healthy and session_api_key_enforced(base_url, self.api_key):
                return

            # Check if container is still running
            if self._container_id:
                ps = execute_command(
                    [
                        "docker",
                        "inspect",
                        "-f",
                        "{{.State.Running}}",
                        self._container_id,
                    ]
                )
                if ps.stdout.strip() != "true":
                    logs = execute_command(["docker", "logs", self._container_id])
                    msg = (
                        "Container stopped unexpectedly. Logs:\n"
                        f"{logs.stdout}\n{logs.stderr}"
                    )
                    raise RuntimeError(msg)
            time.sleep(1)
        raise RuntimeError("Container failed to become healthy in time")

    def __enter__(self) -> "DockerWorkspace":
        """Context manager entry - returns the workspace itself."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:  # type: ignore[no-untyped-def]
        """Send the completion callback, then clean up the Docker container."""
        try:
            super().__exit__(exc_type, exc_val, exc_tb)
        finally:
            self.cleanup()

    def __del__(self) -> None:
        """Clean up the Docker container when the workspace is destroyed."""
        try:
            object.__getattribute__(self, "__pydantic_private__")
        except AttributeError:
            return
        self.cleanup()

    def cleanup(self) -> None:
        """Stop and remove the Docker container."""
        if self._container_id:
            # Stop logs streaming
            self._stop_logs.set()
            # __del__ can run on the logs thread itself, which cannot join itself.
            if (
                self._logs_thread
                and self._logs_thread.is_alive()
                and self._logs_thread is not threading.current_thread()
            ):
                self._logs_thread.join(timeout=2)

            # Stop and remove the container
            logger.info(f"Stopping container: {self._container_id}")
            execute_command(["docker", "stop", self._container_id])
            self._container_id = None

        # Optionally delete the Docker image
        if self.cleanup_image and self._image_name:
            logger.info(f"Deleting Docker image: {self._image_name}")
            result = execute_command(["docker", "rmi", "-f", self._image_name])
            if result.returncode == 0:
                logger.info(f"Successfully deleted image: {self._image_name}")
            else:
                logger.warning(
                    f"Failed to delete image {self._image_name}: {result.stderr}"
                )
            self._image_name = None

    def pause(self) -> None:
        """Pause the Docker container to conserve resources.

        Uses `docker pause` to freeze all processes in the container without
        stopping it. The container can be resumed later with `resume()`.

        Raises:
            RuntimeError: If the container is not running or pause fails.
        """
        if not self._container_id:
            raise RuntimeError("Cannot pause: container is not running")

        logger.info(f"Pausing container: {self._container_id}")
        result = execute_command(["docker", "pause", self._container_id])
        if result.returncode != 0:
            raise RuntimeError(f"Failed to pause container: {result.stderr}")
        logger.info(f"Container paused: {self._container_id}")

    def resume(self) -> None:
        """Resume a paused Docker container.

        Uses `docker unpause` to resume all processes in the container.

        Raises:
            RuntimeError: If the container is not running or resume fails.
        """
        if not self._container_id:
            raise RuntimeError("Cannot resume: container is not running")

        logger.info(f"Resuming container: {self._container_id}")
        result = execute_command(["docker", "unpause", self._container_id])
        if result.returncode != 0:
            raise RuntimeError(f"Failed to resume container: {result.stderr}")

        # Wait for container to be healthy
        self._wait_for_health(timeout=self.health_check_timeout)
        logger.info(f"Container resumed: {self._container_id}")
