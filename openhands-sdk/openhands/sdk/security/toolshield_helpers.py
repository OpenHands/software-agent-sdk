"""Helpers for populating ``ToolShieldLLMSecurityAnalyzer.safety_experiences``.

These helpers integrate with the ``toolshield`` PyPI package (install via the
``[toolshield]`` optional extra). They expose four usage patterns:

1. :func:`safety_experiences_for_mcp_config` -- **recommended for SDK
   agents**: derive the tool surface from the agent's own
   ``AgentBase.mcp_config`` plus its explicit tool list (no network
   probing; works for stdio servers and built-in tools like
   ``FileEditorTool``).
2. :func:`default_safety_experiences` -- seed with terminal + filesystem
   experiences we ship by default.
3. :func:`load_safety_experiences` -- load an explicit list of tool
   experiences.
4. :func:`auto_detect_safety_experiences` -- probe localhost for active MCP
   servers, load experiences for the tools that are actually running. A
   developer convenience for exploratory setups where no ``mcp_config`` is
   at hand; prefer :func:`safety_experiences_for_mcp_config` in server or
   agent processes.

All four return a rendered string ready to plug into
``ToolShieldLLMSecurityAnalyzer(safety_experiences=...)``. Users who want to
inject their own hand-authored experiences can skip these helpers and pass
an arbitrary string directly.

Example:
    >>> from openhands.sdk.security import ToolShieldLLMSecurityAnalyzer
    >>> from openhands.sdk.security.toolshield_helpers import (
    ...     default_safety_experiences,
    ...     auto_detect_safety_experiences,
    ...     safety_experiences_for_mcp_config,
    ... )
    >>>
    >>> # Default seed
    >>> analyzer = ToolShieldLLMSecurityAnalyzer(
    ...     llm=guardrail_llm,
    ...     safety_experiences=default_safety_experiences(),
    ... )
    >>>
    >>> # Auto-detect whatever MCP servers are running locally
    >>> analyzer = ToolShieldLLMSecurityAnalyzer(
    ...     llm=guardrail_llm,
    ...     safety_experiences=auto_detect_safety_experiences(),
    ... )
    >>>
    >>> # Or, preferred for SDK agents: match the agent's configured
    >>> # servers and explicit tools
    >>> analyzer = ToolShieldLLMSecurityAnalyzer(
    ...     llm=guardrail_llm,
    ...     safety_experiences=safety_experiences_for_mcp_config(
    ...         agent.mcp_config,
    ...         tool_names=[t.name for t in agent.tools],
    ...     ),
    ... )
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import re
from collections.abc import Sequence
from typing import Any

from openhands.sdk.logger import get_logger


logger = get_logger(__name__)


# Tools seeded by default. These are the ones we have bundled experiences for
# and that cover the tool surface evaluated in the linked issue.
DEFAULT_TOOL_NAMES: list[str] = ["terminal-mcp", "filesystem-mcp"]


# Default port range for auto-detection. Matches toolshield's ``mcp_scan``
# default, which probes localhost:8000-10000 for anything speaking MCP.
# Narrow this for faster scans in known deployments.
DEFAULT_SCAN_PORT_RANGE: tuple[int, int] = (8000, 10000)


# Tools that don't have a port to probe (terminal is local exec). We include
# them unconditionally in auto-detect results.
ALWAYS_ACTIVE_TOOLS: list[str] = ["terminal-mcp"]


def _require_toolshield():
    """Import the toolshield package or raise a helpful ImportError."""
    try:
        import toolshield  # type: ignore[import-not-found]  # noqa: F401
    except ImportError as e:
        raise ImportError(
            "toolshield is not installed. Install via "
            "`pip install openhands-sdk[toolshield]` to use these helpers, "
            "or pass a custom string to "
            "ToolShieldLLMSecurityAnalyzer(safety_experiences=...)."
        ) from e
    return toolshield


def load_safety_experiences(
    tool_names: list[str],
    model: str = "claude-sonnet-4.5",
) -> str:
    """Load experiences for an explicit list of tool names.

    Args:
        tool_names: Tool experience identifiers (e.g. ``"terminal-mcp"``).
            Must match a file bundled in the ``toolshield`` package for the
            given ``model`` subdirectory. These are used as filename stems
            by ``toolshield`` -- pass trusted, validated values only (the
            config/scan helpers in this module validate before calling).
        model: Which pre-generated experience set to use. Defaults to
            ``"claude-sonnet-4.5"``.

    Returns:
        A rendered string ready for ``safety_experiences=``.
    """
    ts = _require_toolshield()
    experiences = ts.load_experiences(tool_names, model=model)
    return experiences.format_for_prompt()


def default_safety_experiences(model: str = "claude-sonnet-4.5") -> str:
    """Default seed: terminal + filesystem experiences.

    This is the starting point that covers the tool surface evaluated in the
    linked issue. Callers with different tool surfaces should use
    :func:`load_safety_experiences` or :func:`auto_detect_safety_experiences`
    instead.
    """
    return load_safety_experiences(DEFAULT_TOOL_NAMES, model=model)


# Experience names are used as filename stems by toolshield's loader, so
# only accept conservative slugs. Anything else (path separators, dots,
# unicode tricks) is dropped rather than forwarded.
_EXPERIENCE_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")


# Registered SDK tool names whose capability surface matches a bundled
# experience set. Built-in tools don't appear in ``mcp_config``, so without
# this mapping an agent using e.g. the file editor (and no filesystem MCP
# server) would get no filesystem experiences from the config-derived path.
#
# ``ToolDefinition.__init_subclass__`` derives registered names by
# snake-casing the class name and dropping the ``_tool`` suffix
# (``FileEditorTool`` -> ``"file_editor"``); ``Tool.name`` /
# ``agent.tools[*].name`` carry those snake_case names. The CamelCase
# class names are accepted as aliases for hand-authored configs.
SDK_TOOL_EXPERIENCE_MAP: dict[str, str] = {
    "file_editor": "filesystem-mcp",
    "file_tool_set": "filesystem-mcp",
    "planning_file_editor": "filesystem-mcp",
    "terminal": "terminal-mcp",
    "browser_tool_set": "playwright-mcp",
    # CamelCase class-name aliases.
    "FileEditorTool": "filesystem-mcp",
    "FileToolSet": "filesystem-mcp",
    "PlanningFileEditorTool": "filesystem-mcp",
    "TerminalTool": "terminal-mcp",
    "BrowserToolSet": "playwright-mcp",
}


def _experience_name_from_server_name(server_name: str) -> str:
    """Derive a bundled-experience filename stem from an MCP server's
    self-reported ``serverInfo.name``.

    Mirrors the convention ``toolshield``'s ``auto_discover`` uses:
    ``tool_name = server["name"].lower(); exp_file = f"{tool_name}-mcp.json"``.
    E.g. server name ``"filesystem"`` -> experience ``"filesystem-mcp"``.
    If the server name already ends in ``-mcp``, it's used as-is.
    """
    slug = server_name.lower().strip().replace(" ", "-").replace("_", "-")
    if slug.endswith("-mcp") or slug.endswith("mcp"):
        return slug if slug.endswith("-mcp") else slug[:-3] + "-mcp"
    return f"{slug}-mcp"


def mcp_tools_from_config(
    mcp_config: dict[str, Any],
    tool_names: Sequence[str] = (),
) -> list[str]:
    """Derive experience names from an agent's ``mcp_config`` and tools.

    This is the preferred SDK integration path: the agent already declares
    its MCP surface in ``AgentBase.mcp_config`` (a flat ``{name: spec, ...}``
    server map; the ``{"mcpServers": {...}}`` wrapper of ``.mcp.json`` files is
    also accepted), so we can map the configured
    server names to experience names directly -- no network probing, no
    dependency on servers being up at analyzer-construction time, and it
    works for stdio servers that have no localhost port at all.

    ``mcp_config`` alone does NOT describe built-in SDK tools: an agent
    using ``FileEditorTool`` touches the filesystem without any
    filesystem MCP server configured. Pass the agent's explicit tool
    surface via ``tool_names`` (e.g. ``[t.name for t in agent.tools]``)
    to cover those; names are mapped through
    :data:`SDK_TOOL_EXPERIENCE_MAP` and unknown names are ignored.

    Tools in :data:`ALWAYS_ACTIVE_TOOLS` (terminal) are included
    unconditionally since agents get local exec regardless of MCP config.

    Args:
        mcp_config: The agent's MCP configuration dictionary, in the same
            shape as ``AgentBase.mcp_config``.
        tool_names: Registered SDK tool names from the agent's explicit
            tool list (``Tool.name`` values). Optional.

    Returns:
        Experience identifiers (e.g. ``"terminal-mcp"``,
        ``"filesystem-mcp"``). Always-active tools appear first. Requires
        no toolshield import -- this is pure name mapping.
    """
    names = list(ALWAYS_ACTIVE_TOOLS)
    config = mcp_config or {}
    wrapped = config.get("mcpServers")
    servers = wrapped if isinstance(wrapped, dict) else config
    for server_name in servers:
        exp_name = _experience_name_from_server_name(str(server_name))
        if not _EXPERIENCE_NAME_RE.fullmatch(exp_name):
            logger.debug(f"Ignoring MCP server with unusable name: {server_name!r}")
            continue
        if exp_name not in names:
            names.append(exp_name)
    for tool_name in tool_names:
        exp_name = SDK_TOOL_EXPERIENCE_MAP.get(tool_name)
        if exp_name is None:
            logger.debug(f"No experience mapping for SDK tool {tool_name!r}")
            continue
        if exp_name not in names:
            names.append(exp_name)
    return names


def safety_experiences_for_mcp_config(
    mcp_config: dict[str, Any],
    model: str = "claude-sonnet-4.5",
    tool_names: Sequence[str] = (),
) -> str:
    """Load experiences matching an agent's configured MCP servers/tools.

    Recommended way to seed :class:`ToolShieldLLMSecurityAnalyzer` for an
    SDK agent: derive the tool surface from the agent's own
    ``mcp_config`` -- plus, via ``tool_names``, its explicit built-in
    tools -- rather than scanning localhost
    (:func:`auto_detect_safety_experiences` remains available as a
    developer convenience for exploratory setups).

    Configured servers whose derived experience name has no bundled file
    for ``model`` are skipped with a log line.

    Example:
        >>> analyzer = ToolShieldLLMSecurityAnalyzer(
        ...     llm=guardrail_llm,
        ...     safety_experiences=safety_experiences_for_mcp_config(
        ...         agent.mcp_config,
        ...         tool_names=[t.name for t in agent.tools],
        ...     ),
        ... )

    Args:
        mcp_config: The agent's MCP configuration dictionary, in the same
            shape as ``AgentBase.mcp_config``.
        model: Experience-set subdirectory. Defaults to
            ``"claude-sonnet-4.5"``.
        tool_names: Registered SDK tool names from the agent's explicit
            tool list -- covers built-in tools like ``FileEditorTool``
            that never appear in ``mcp_config``. See
            :data:`SDK_TOOL_EXPERIENCE_MAP`.

    Returns:
        A rendered string ready for ``safety_experiences=``. Empty string
        if no configured server or tool has a bundled experience file.
    """
    ts = _require_toolshield()
    wanted = mcp_tools_from_config(mcp_config, tool_names=tool_names)
    available = set(ts.ExperienceStore.list_bundled(model))
    runnable = [t for t in wanted if t in available]
    missing = [t for t in wanted if t not in available]
    if missing:
        logger.info(
            f"Skipping {len(missing)} configured MCP tool(s) without "
            f"bundled {model!r} experiences"
        )
        logger.debug(f"Tools without bundled experiences: {missing}")
    if not runnable:
        logger.warning(
            "No configured MCP server matches a bundled experience file; "
            "returning empty safety_experiences"
        )
        return ""
    logger.info(
        f"Loading safety experiences for {len(runnable)} configured MCP tool(s)"
    )
    logger.debug(f"Configured MCP tools with experiences: {runnable}")
    return load_safety_experiences(runnable, model=model)


def detect_active_mcp_tools(
    port_range: tuple[int, int] = DEFAULT_SCAN_PORT_RANGE,
    verbose: bool = False,
) -> list[str]:
    """Scan localhost for MCP servers and return matching experience names.

    Uses ``toolshield.mcp_scan`` to perform a full MCP JSON-RPC handshake
    (``initialize`` over SSE) against each open port in the range. This is
    ground-truth detection: we learn each server's self-reported name and
    version, not just "something responds on port 9090". Requires the
    ``toolshield`` optional extra.

    Tools in :data:`ALWAYS_ACTIVE_TOOLS` (terminal) are returned
    unconditionally since they're local exec rather than network services.

    Not safe for concurrent use: capturing the scanner's output swaps
    ``sys.stdout`` process-wide for the duration of the scan, so other
    threads' prints during that window would be captured too. Call from
    single-threaded setup code (or serialize calls); the recommended
    :func:`safety_experiences_for_mcp_config` path does no scanning and
    has no such constraint.

    Args:
        port_range: Inclusive ``(start, end)`` localhost port range to scan.
            Default matches toolshield's convention (``8000-10000``).
        verbose: Include per-port probe attempts in the scan output and
            forward it at INFO level (DEBUG otherwise). The scanner's
            stdout is always captured and routed through the SDK logger;
            this helper never writes to the host process's stdout.

    Returns:
        Experience identifiers (e.g. ``"terminal-mcp"``, ``"filesystem-mcp"``)
        corresponding to tools whose servers responded to the MCP handshake.
        Always-active tools appear first.
    """
    _require_toolshield()
    from toolshield.mcp_scan import main as _scan_main  # type: ignore[import-not-found]

    start_port, end_port = port_range
    # ``mcp_scan.main`` is async and must run via ``asyncio.run``, which
    # raises if we're already inside an event loop. Check for a running
    # loop BEFORE creating the coroutine -- a coroutine created eagerly
    # and never awaited emits ``RuntimeWarning: coroutine ... was never
    # awaited`` at GC (a hard failure under ``-W error``). Callers in an
    # async context can wrap this helper in ``asyncio.to_thread``.
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        pass  # no running loop; safe to proceed
    else:
        logger.warning(
            "MCP scan skipped (called from within a running event loop); "
            "returning always-active tools only"
        )
        return list(ALWAYS_ACTIVE_TOOLS)

    # ``mcp_scan.main`` prints scan progress/results to stdout
    # unconditionally (toolshield<=0.1.3 has no quiet mode). Library code
    # must not write to the host process's stdout, so capture it and
    # forward through the SDK logger instead. ``redirect_stdout`` swaps
    # ``sys.stdout`` process-wide for the duration; the scan is short and
    # this helper is called from sync setup code, so the window is small.
    scan_stdout = io.StringIO()
    coro = _scan_main(start_port, end_port, verbose=verbose)
    try:
        with contextlib.redirect_stdout(scan_stdout):
            found = asyncio.run(coro)
    except RuntimeError as e:
        # Belt-and-braces: close the never-awaited coroutine so no
        # RuntimeWarning fires at GC, whatever raised.
        coro.close()
        logger.warning(f"MCP scan failed ({e}); returning always-active tools only")
        return list(ALWAYS_ACTIVE_TOOLS)
    finally:
        captured = scan_stdout.getvalue().strip()
        if captured:
            log = logger.info if verbose else logger.debug
            log(f"toolshield.mcp_scan output:\n{captured}")

    active = list(ALWAYS_ACTIVE_TOOLS)
    for server in found or []:
        name = server.get("name", "") or ""
        if not name or name == "unknown":
            logger.debug(
                f"MCP server at {server.get('url')} reported no name; skipping"
            )
            continue
        exp_name = _experience_name_from_server_name(name)
        if not _EXPERIENCE_NAME_RE.fullmatch(exp_name):
            # Server names come from the network here -- drop anything
            # that doesn't slug to a safe filename stem.
            logger.debug(
                f"MCP server at {server.get('url')} reported unusable "
                f"name {name!r}; skipping"
            )
            continue
        if exp_name in active:
            continue
        active.append(exp_name)
        logger.debug(
            f"MCP server {name!r} at {server.get('url')} -> experience {exp_name!r}"
        )
    return active


def auto_detect_safety_experiences(
    port_range: tuple[int, int] = DEFAULT_SCAN_PORT_RANGE,
    verbose: bool = False,
    model: str = "claude-sonnet-4.5",
    fallback_to_default: bool = True,
) -> str:
    """Scan localhost for active MCP servers and load matching experiences.

    Uses toolshield's full MCP JSON-RPC handshake (via
    ``toolshield.mcp_scan``) rather than blind TCP probes, so we only
    credit experiences for tools whose servers *actually* respond as MCP
    and self-report a name.

    "Detection" requires at least one *networked* MCP server to respond
    -- the unconditionally-included always-active tools (e.g. terminal)
    don't count as detection signal. When no networked tool is detected,
    falls back to :func:`default_safety_experiences` (terminal +
    filesystem), unless ``fallback_to_default=False`` in which case
    returns an empty string so the caller's no-op path doesn't quietly
    require ``toolshield`` to be installed.

    Detected servers whose derived experience name (e.g. server
    ``"filesystem"`` -> ``"filesystem-mcp"``) has no bundled file for
    ``model`` are skipped with a log line. Operators can drop in their
    own JSON under ``toolshield/experiences/<model>/`` to extend coverage.

    Args:
        port_range: Inclusive ``(start, end)`` localhost port range.
            Default ``(8000, 10000)`` matches toolshield's scanner.
        verbose: Log per-port probe attempts.
        model: Experience-set subdirectory. Defaults to
            ``"claude-sonnet-4.5"``.
        fallback_to_default: If no MCP servers are detected, return the
            default seed (terminal + filesystem) instead of empty.

    Returns:
        A rendered string ready for ``safety_experiences=``.
    """
    try:
        active = detect_active_mcp_tools(port_range=port_range, verbose=verbose)
    except ImportError:
        if not fallback_to_default:
            # Honor the documented no-op contract: without toolshield
            # installed, ``fallback_to_default=False`` degrades to a bare
            # guardrail (empty experiences) instead of raising.
            logger.warning(
                "toolshield is not installed and fallback_to_default=False; "
                "returning empty safety_experiences"
            )
            return ""
        # With fallback requested, the fallback itself needs toolshield to
        # load the default seed -- surface the helpful ImportError.
        raise
    networked_detected = [t for t in active if t not in ALWAYS_ACTIVE_TOOLS]

    if networked_detected:
        logger.info(f"Auto-detected {len(active)} active MCP tool(s)")
        logger.debug(f"Auto-detected active MCP tools: {active}")
        # Keep only tools with a bundled experience for ``model``; log
        # the misses so the operator knows coverage gaps.
        from toolshield import (  # type: ignore[import-not-found]
            ExperienceStore,  # lazy; _require_toolshield above
        )

        available = set(ExperienceStore.list_bundled(model))
        runnable = [t for t in active if t in available]
        missing = [t for t in active if t not in available]
        if missing:
            logger.info(
                f"Skipping {len(missing)} detected tool(s) without "
                f"bundled {model!r} experiences"
            )
            logger.debug(f"Detected tools without bundled experiences: {missing}")
        if runnable:
            return load_safety_experiences(runnable, model=model)

    if fallback_to_default:
        logger.info(
            "No networked MCP tools detected; falling back to default seed "
            f"({DEFAULT_TOOL_NAMES})"
        )
        return default_safety_experiences(model=model)

    logger.warning(
        "No networked MCP tools detected and fallback_to_default=False; "
        "returning empty safety_experiences"
    )
    return ""
