import argparse
import atexit
import faulthandler
import importlib
import ipaddress
import os
import signal
import sys
from types import FrameType

import uvicorn
from uvicorn import Config

from openhands.agent_server.auth import auth_enabled
from openhands.agent_server.canvas_extensions.windows_launcher import (
    LAUNCHER_FLAG,
    run_backend,
)
from openhands.agent_server.logging_config import LOGGING_CONFIG
from openhands.sdk.logger import DEBUG, get_logger


logger = get_logger(__name__)


_INTERNAL_SERVER_URL_ENV = "OH_INTERNAL_SERVER_URL"
_EXTRA_PYTHON_PATH_ENV = "OH_EXTRA_PYTHON_PATH"

# Hosts that bind to every network interface. Binding to one of these without
# authentication exposes the (otherwise unauthenticated) agent server to the
# network — see the session-api-key bind guard below.
_WILDCARD_HOSTS = frozenset({"0.0.0.0", "::", "[::]"})
_LOOPBACK_HOST = "127.0.0.1"


def _load_server_config():
    """Resolve the effective agent-server config, or ``None`` if it fails.

    Settings may come from environment variables or from the agent-server
    config file, so we resolve the effective config rather than checking a
    single source.
    """
    from openhands.agent_server.config import load_config

    try:
        return load_config()
    except Exception:
        logger.warning(
            "Failed to load agent-server config while resolving server "
            "startup options; using safe defaults.",
            exc_info=True,
        )
        return None


def _auth_enabled() -> bool:
    """Return True when at least one credential method is configured.

    Session API keys may come from the ``SESSION_API_KEY`` /
    ``OH_SESSION_API_KEYS_0`` environment variables or from the agent-server
    config file.
    """
    config = _load_server_config()
    return bool(config and auth_enabled(config))


def _auth_opted_out() -> bool:
    config = _load_server_config()
    return bool(config and config.auth_disabled)


def _is_loopback_host(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def _trust_forwarded_headers() -> bool:
    """Return True when the operator opted into trusting forwarded headers.

    uvicorn's ``proxy_headers`` rewrites the request scheme and client address
    from ``X-Forwarded-Proto``/``X-Forwarded-For`` sent by any peer in
    ``FORWARDED_ALLOW_IPS`` (loopback by default). Tying it to
    ``trust_forwarded_headers`` keeps a client from changing the origin the
    server derives while that setting is off.
    """
    config = _load_server_config()
    return bool(config and config.trust_forwarded_headers)


def _get_internal_server_url(host: str, port: int) -> str:
    """Build the current agent-server URL for local secret lookups.

    Wildcard binds are rewritten to loopback so in-process callers can connect
    back to the current server instance, and IPv6 literals are bracketed to
    produce a valid URL.

    Examples:
        >>> _get_internal_server_url("0.0.0.0", 8000)
        'http://127.0.0.1:8000'
        >>> _get_internal_server_url("::", 8000)
        'http://127.0.0.1:8000'
        >>> _get_internal_server_url("fe80::1", 8000)
        'http://[fe80::1]:8000'
    """
    resolved_host = host
    if host in _WILDCARD_HOSTS:
        resolved_host = "127.0.0.1"
    elif ":" in host and not host.startswith("["):
        resolved_host = f"[{host}]"
    return f"http://{resolved_host}:{port}"


def extend_python_path(extra_paths: str | None) -> None:
    """Add directories to ``sys.path`` so ``importlib.import_module`` can find
    external custom-tool modules — even when running from a PyInstaller binary.

    Paths are read from *extra_paths* (``--extra-python-path`` CLI arg) **and**
    the ``OH_EXTRA_PYTHON_PATH`` environment variable.  Both use the
    platform path separator (``':'`` on POSIX, ``';'`` on Windows).

    Non-existent directories are skipped with a warning; duplicates and paths
    already on ``sys.path`` are silently ignored.
    """
    raw_parts: list[str] = []
    for source in (extra_paths, os.environ.get(_EXTRA_PYTHON_PATH_ENV)):
        if source:
            raw_parts.extend(source.split(os.pathsep))

    added = 0
    for part in raw_parts:
        part = part.strip()
        if not part:
            continue
        resolved = os.path.abspath(part)
        if not os.path.isdir(resolved):
            logger.warning(
                "Ignoring non-existent --extra-python-path entry: %s", resolved
            )
            continue
        if resolved not in sys.path:
            sys.path.insert(0, resolved)
            logger.info("Added to sys.path: %s", resolved)
            added += 1

    if added:
        logger.info(
            "Extended sys.path with %d director%s for custom tool imports",
            added,
            "y" if added == 1 else "ies",
        )


def preload_modules(modules_arg: str | None) -> None:
    """Import user-specified modules so their top-level side effects run.

    Used to register custom tools before any conversation is created, avoiding
    a race with dynamic `tool_module_qualnames` import in conversation_service.
    """
    if not modules_arg:
        return
    for module_name in modules_arg.split(","):
        module_name = module_name.strip()
        if not module_name:
            continue
        try:
            importlib.import_module(module_name)
            logger.info("Imported module: %s", module_name)
        except ImportError as e:
            logger.error(
                "Failed to import module '%s' specified in --import-modules: %s",
                module_name,
                e,
            )
            raise


def check_browser():
    """Check if browser functionality can render about:blank."""
    executor = None
    try:
        # Register tools to ensure browser tools are available
        from openhands.tools.preset.default import register_default_tools

        register_default_tools(enable_browser=True)

        # Import browser components
        from openhands.tools.browser_use.definition import BrowserNavigateAction
        from openhands.tools.browser_use.impl import BrowserToolExecutor

        # Create executor
        executor = BrowserToolExecutor(headless=True, session_timeout_minutes=2)

        # Try to navigate to about:blank
        action = BrowserNavigateAction(url="about:blank")
        result = executor(action)

        # Check if the operation was successful
        if result.is_error:
            print(f"Browser check failed: {str(result.content)}")
            return False

        print("Browser check passed: Successfully rendered about:blank")
        return True

    except Exception as e:
        print(f"Browser check failed: {e}")
        return False
    finally:
        # Ensure cleanup happens even if an error occurs
        if executor is not None:
            executor.close()


class LoggingServer(uvicorn.Server):
    """Custom uvicorn Server that logs signal handling events.

    This subclass overrides handle_exit to add structured logging when
    termination signals are received, ensuring visibility into why the
    server is shutting down.
    """

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        """Handle exit signals with logging before delegating to parent."""
        sig_name = signal.Signals(sig).name
        logger.info(
            "Received signal %s (%d), shutting down...",
            sig_name,
            sig,
        )
        super().handle_exit(sig, frame)


def _setup_crash_diagnostics() -> None:
    """Enable crash diagnostics for debugging unexpected terminations.

    Note: faulthandler outputs tracebacks to stderr in plain text format,
    not through the structured JSON logger. This is unavoidable because
    during a segfault, Python's normal logging infrastructure is not
    available. The plain text traceback is still valuable for debugging.
    """
    faulthandler.enable()

    # Register atexit handler to log normal exits
    @atexit.register
    def _log_exit() -> None:
        logger.info("Process exiting via atexit handler")


def main() -> None:
    if sys.argv[1:2] == [LAUNCHER_FLAG]:
        raise SystemExit(run_backend(sys.argv[2:]))

    # Fast-path for frozen PyInstaller binaries spawning the built-in MCP
    # stdio proxy subprocess (before crash diagnostics or uvicorn setup, since
    # stdio MCP owns stdout).
    if "--mcp-stdio-proxy" in sys.argv[1:]:
        from openhands.sdk.mcp.stdio_proxy import run_stdio_proxy_from_env

        run_stdio_proxy_from_env()
        return

    # Set up crash diagnostics early, before any other initialization
    _setup_crash_diagnostics()

    parser = argparse.ArgumentParser(description="OpenHands Agent Server App")
    parser.add_argument(
        "--host",
        default=None,
        help=(
            "Host to bind to. Defaults to 127.0.0.1 (loopback) when no session "
            "API key is configured, or 0.0.0.0 when authentication is enabled via "
            "SESSION_API_KEY / OH_SESSION_API_KEYS_0."
        ),
    )
    parser.add_argument(
        "--port", type=int, default=8000, help="Port to bind to (default: 8000)"
    )
    parser.add_argument(
        "--reload",
        dest="reload",
        default=False,
        action="store_true",
        help="Enable auto-reload (disabled by default)",
    )
    parser.add_argument(
        "--check-browser",
        action="store_true",
        help="Check if browser functionality works and exit",
    )
    parser.add_argument(
        "--import-modules",
        type=str,
        default=None,
        help=(
            "Comma-separated list of modules to import at startup "
            "(e.g. 'myapp.tools,myapp.plugins')"
        ),
    )
    parser.add_argument(
        "--extra-python-path",
        type=str,
        default=None,
        help=(
            "Additional directories to add to sys.path for custom tool imports "
            f"('{os.pathsep}'-separated).  Also reads from the "
            f"{_EXTRA_PYTHON_PATH_ENV} environment variable."
        ),
    )

    args = parser.parse_args()

    # Handle browser check (should run without importing user modules)
    if args.check_browser:
        if check_browser():
            sys.exit(0)
        else:
            sys.exit(1)

    # Extend sys.path before importing user modules so external .py files
    # are reachable — critical for PyInstaller binary builds.
    extend_python_path(args.extra_python_path)

    # Import user modules after early-exit checks
    preload_modules(args.import_modules)

    # Resolve the bind host. When the operator does not pass --host we pick a
    # safe default: loopback unless a credential is configured, in which case
    # binding all interfaces is intentional. Without a credential the server
    # only starts on loopback, unless the operator opts out explicitly with
    # OH_AUTH_DISABLED=true.
    host = args.host
    credentials_configured = _auth_enabled()
    if host is None:
        host = "0.0.0.0" if credentials_configured else _LOOPBACK_HOST
    if not credentials_configured:
        if _auth_opted_out():
            logger.warning(
                "OH_AUTH_DISABLED is set and no credential is configured: the "
                "agent server on %s is unauthenticated.",
                host,
            )
        elif not _is_loopback_host(host):
            sys.exit(
                f"Refusing to start on {host} without a credential: the agent "
                "server would be unauthenticated and reachable from the network. "
                "Set SESSION_API_KEY (or OH_SESSION_API_KEYS_0, or "
                "OH_SESSION_API_KEY_HASHES_0), bind to a "
                "loopback address with --host, or set OH_AUTH_DISABLED=true to "
                "run unauthenticated deliberately."
            )

    os.environ[_INTERNAL_SERVER_URL_ENV] = _get_internal_server_url(host, args.port)

    print(f"Starting OpenHands Agent Server on {host}:{args.port}")
    print(f"API docs will be available at http://{host}:{args.port}/docs")
    print(f"Auto-reload: {'enabled' if args.reload else 'disabled'}")

    # Show debug mode status
    if DEBUG:
        print("DEBUG mode: ENABLED (stack traces will be shown)")
    else:
        print("DEBUG mode: DISABLED")
    print()

    # Configure uvicorn logging based on DEBUG environment variable
    log_level = "debug" if DEBUG else "info"

    # Create uvicorn config
    config = Config(
        "openhands.agent_server.api:api",
        host=host,
        port=args.port,
        reload=args.reload,
        reload_includes=[
            "openhands-agent-server",
            "openhands-sdk",
            "openhands-tools",
        ],
        log_level=log_level,
        log_config=LOGGING_CONFIG,
        ws="wsproto",  # Use wsproto instead of deprecated websockets implementation
        proxy_headers=_trust_forwarded_headers(),
    )

    # Use custom LoggingServer to capture signal handling events
    server = LoggingServer(config)

    try:
        server.run()
    except Exception:
        logger.error("Server crashed with unexpected exception", exc_info=True)
        raise
    except BaseException as e:
        # Catch SystemExit, KeyboardInterrupt, etc. - these are normal termination paths
        logger.info("Server terminated: %s: %s", type(e).__name__, e)
        raise


if __name__ == "__main__":
    main()
