"""Repository cloning and management utilities for RemoteWorkspace.

This module provides utilities for cloning git repositories and generating
context strings for cloned repositories when using RemoteWorkspace or its
subclasses.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import urllib.parse
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from openhands.sdk.logger import get_logger
from openhands.sdk.utils.path import to_posix_path
from openhands.sdk.utils.redact import (
    redact_url_credentials,
    redact_url_credentials_in_text,
)


logger = get_logger(__name__)


# Clone timeout in seconds (5 minutes per repo)
CLONE_TIMEOUT = 300


class GitProvider(str, Enum):
    """Supported git hosting providers."""

    GITHUB = "github"
    GITLAB = "gitlab"
    BITBUCKET = "bitbucket"
    AZURE_DEVOPS = "azure_devops"
    BITBUCKET_DATA_CENTER = "bitbucket_data_center"


# Mapping of provider to secret name used in sandbox settings
PROVIDER_TOKEN_NAMES: dict[GitProvider, str] = {
    GitProvider.GITHUB: "GITHUB_TOKEN",
    GitProvider.GITLAB: "GITLAB_TOKEN",
    GitProvider.BITBUCKET: "BITBUCKET_TOKEN",
    GitProvider.AZURE_DEVOPS: "azure_devops_token",
    GitProvider.BITBUCKET_DATA_CENTER: "bitbucket_data_center_token",
}

# Mapping of URL patterns to providers for auto-detection
PROVIDER_URL_PATTERNS: dict[str, GitProvider] = {
    "github.com": GitProvider.GITHUB,
    "gitlab.com": GitProvider.GITLAB,
    "bitbucket.org": GitProvider.BITBUCKET,
    "dev.azure.com": GitProvider.AZURE_DEVOPS,
}

# Host suffixes whose subdomains belong to a provider ({org}.visualstudio.com)
PROVIDER_URL_SUFFIXES: dict[str, GitProvider] = {
    ".visualstudio.com": GitProvider.AZURE_DEVOPS,
}


def _provider_for_host(hostname: str) -> GitProvider | None:
    """Return the provider whose own host this is, if any."""
    provider = PROVIDER_URL_PATTERNS.get(hostname)
    if provider is None:
        for suffix, suffix_provider in PROVIDER_URL_SUFFIXES.items():
            if hostname.endswith(suffix):
                return suffix_provider
    return provider


def _provider_hosts(provider: GitProvider) -> list[str]:
    """Public hosts of a provider, without any leading dot."""
    return [
        host.lstrip(".")
        for mapping in (PROVIDER_URL_PATTERNS, PROVIDER_URL_SUFFIXES)
        for host, host_provider in mapping.items()
        if host_provider == provider
    ]


def _detect_provider_from_url(url: str) -> GitProvider | None:
    """Detect git provider from URL patterns.

    Uses proper URL parsing to prevent false positives from malicious URLs
    like 'https://github.com.evil.com/repo'. User info is ignored, so the
    'https://org@dev.azure.com/...' form Azure DevOps shows is recognized.

    Args:
        url: Repository URL or owner/repo format

    Returns:
        Detected GitProvider or None if not recognized
    """
    try:
        parsed = urllib.parse.urlparse(url)
        hostname = (parsed.hostname or "").lower()
        # Handle git@ format: git@github.com:owner/repo
        if not hostname and url.startswith("git@"):
            hostname = url.split("@")[1].split(":")[0].lower()
        return _provider_for_host(hostname)
    except Exception:
        pass
    return None


def _is_short_url_format(url: str) -> bool:
    """Check if URL is the short 'owner/repo' format (no protocol)."""
    return "://" not in url and not url.startswith("git@")


class RepoSource(BaseModel):
    """Repository source specification for cloning.

    Repositories are cloned during automation setup and skills (AGENTS.md,
    .agents/skills/, etc.) are automatically loaded from each cloned repo.

    The provider field specifies which git hosting service the repo belongs to,
    which determines which authentication token to use for cloning.

    For full URLs (https://github.com/...), the provider is auto-detected.
    For short format (owner/repo), the provider field is required.

    Examples:
        >>> # Full URL - provider auto-detected
        >>> RepoSource(url="https://github.com/owner/repo")
        >>> RepoSource(url="https://gitlab.com/owner/repo", ref="main")

        >>> # Short format - provider required
        >>> RepoSource(url="owner/repo", provider="github")
        >>> RepoSource(url="owner/repo", provider="gitlab", ref="v1.0.0")
    """

    model_config = ConfigDict(extra="forbid")

    url: str = Field(
        ...,
        description=(
            "Repository URL. Can be a full URL (https://github.com/owner/repo) "
            "or short format (owner/repo). Short format requires 'provider' field."
        ),
    )
    ref: str | None = Field(
        default=None,
        description="Optional branch, tag, or commit SHA to checkout.",
    )
    provider: (
        Literal[
            "github", "gitlab", "bitbucket", "azure_devops", "bitbucket_data_center"
        ]
        | None
    ) = Field(
        default=None,
        description=(
            "Git hosting provider (github, gitlab, bitbucket, azure_devops, "
            "bitbucket_data_center). Required for short URL format (owner/repo) "
            "and for Bitbucket Data Center URLs. Auto-detected for other full URLs."
        ),
    )

    @model_validator(mode="before")
    @classmethod
    def normalize_string_input(cls, data: Any) -> Any:
        """Allow passing just a URL string instead of full object."""
        if isinstance(data, str):
            return {"url": data}
        return data

    @field_validator("url")
    @classmethod
    def validate_url(cls, v: str) -> str:
        """Validate URL format and normalize HTTP to HTTPS."""
        # Allow owner/repo format (e.g., "owner/repo", "my-org/my-repo.git")
        owner_repo_pattern = re.compile(r"^[\w-]+/[\w.-]+$")
        if owner_repo_pattern.match(v):
            return v
        # Normalize HTTP to HTTPS for security (token injection requires HTTPS)
        if v.startswith("http://"):
            logger.warning(
                "Converting HTTP URL to HTTPS for security: "
                f"{redact_url_credentials_in_text(v)}"
            )
            v = "https://" + v[7:]
        # Allow HTTPS, git@, and file:// URLs (file:// for testing)
        if v.startswith(("https://", "git@", "file://")):
            return v
        raise ValueError(
            "URL must be 'owner/repo' format or a valid git URL (https:// or git@)"
        )

    @model_validator(mode="after")
    def validate_provider_required_for_short_urls(self) -> RepoSource:
        """Require explicit provider for ambiguous short URL format."""
        if not _is_short_url_format(self.url):
            # Full URL - provider can be auto-detected
            return self

        # Short format - check if provider is specified or detectable
        if self.provider == GitProvider.AZURE_DEVOPS.value:
            raise ValueError(
                "Azure DevOps repositories need a full URL such as "
                "https://dev.azure.com/org/project/_git/repo"
            )
        if self.provider == GitProvider.BITBUCKET_DATA_CENTER.value:
            raise ValueError(
                "Bitbucket Data Center repositories need a full URL such as "
                "https://bitbucket.example.com/scm/PROJ/repo.git"
            )
        detected = _detect_provider_from_url(self.url)
        if not detected and not self.provider:
            raise ValueError(
                f"Short URL format '{self.url}' requires explicit 'provider' field. "
                'Use: {"url": "owner/repo", "provider": "github"} '
                "or provide a full URL like https://github.com/owner/repo"
            )
        return self

    def get_provider(self) -> GitProvider:
        """Get the git provider for this repo."""
        if self.provider:
            return GitProvider(self.provider)

        detected = _detect_provider_from_url(self.url)
        if detected:
            return detected

        # This shouldn't happen if validation passed
        raise ValueError(f"Cannot determine provider for URL: {self.url}")

    def get_token_name(self) -> str:
        """Get the secret name for this repo's authentication token."""
        return PROVIDER_TOKEN_NAMES[self.get_provider()]


@dataclass
class RepoMapping:
    """Mapping information for a cloned repository."""

    url: str
    dir_name: str
    local_path: str
    ref: str | None = None


@dataclass
class CloneResult:
    """Result of repository cloning operations."""

    success_count: int
    failed_repos: list[str]
    repo_mappings: dict[str, RepoMapping] = field(default_factory=dict)


def _is_commit_sha(ref: str | None) -> bool:
    """Check if ref looks like a git commit SHA."""
    if not ref:
        return False
    return bool(re.match(r"^[0-9a-f]{7,40}$", ref, re.IGNORECASE))


def _extract_repo_name(url: str) -> str:
    """Extract repository name from URL for use as directory name.

    Examples:
        >>> _extract_repo_name("owner/repo")
        'repo'
        >>> _extract_repo_name("https://github.com/owner/repo.git")
        'repo'
        >>> _extract_repo_name("git@github.com:owner/repo.git")
        'repo'
    """
    # Remove trailing .git (with or without trailing slash)
    url = re.sub(r"\.git/?$", "", url)

    # Handle git@host:owner/repo format
    if url.startswith("git@"):
        url = url.split(":")[-1]

    # Handle https://host/owner/repo format
    if "://" in url:
        url = url.split("://")[-1]

    # Windows file:// URLs often carry backslash-separated local paths.
    url = to_posix_path(url)

    # Get the last path component (repo name)
    parts = url.rstrip("/").split("/")
    return parts[-1] if parts else "repo"


def _sanitize_dir_name(name: str) -> str:
    """Sanitize a string for use as a directory name.

    Replaces invalid characters with underscores and ensures the name is safe.
    """
    # Replace characters that are problematic in file paths
    sanitized = re.sub(r"[<>:\"/\\|?*\x00-\x1f]", "_", name)
    # Remove leading/trailing dots and spaces
    sanitized = sanitized.strip(". ")
    # Ensure non-empty
    return sanitized if sanitized else "repo"


def _get_unique_dir_name(base_name: str, existing_dirs: set[str]) -> str:
    """Get a unique directory name, appending _N if needed.

    Args:
        base_name: The desired directory name
        existing_dirs: Set of already-used directory names

    Returns:
        A unique directory name (base_name or base_name_1, base_name_2, etc.)
    """
    if base_name not in existing_dirs:
        return base_name

    # Find next available suffix
    counter = 1
    while f"{base_name}_{counter}" in existing_dirs:
        counter += 1
    return f"{base_name}_{counter}"


# Provider configurations: (base_url, token_format)
# token_format uses {token} placeholder
_PROVIDER_CONFIG: dict[GitProvider, tuple[str, str]] = {
    GitProvider.GITHUB: ("github.com", "{token}@"),
    GitProvider.GITLAB: ("gitlab.com", "oauth2:{token}@"),
    GitProvider.BITBUCKET: ("bitbucket.org", "x-token-auth:{token}@"),
    # Azure DevOps ignores the user; PATs and Entra tokens both work as password.
    GitProvider.AZURE_DEVOPS: ("dev.azure.com", "oauth2:{token}@"),
}


def _build_clone_url(
    url: str,
    provider: GitProvider,
    token: str | None,
    *,
    explicit_provider: bool = False,
) -> str:
    """Build authenticated clone URL based on the repository URL and provider.

    The token is injected into the provider's public host, or into the URL's own
    host when the caller set `provider` explicitly (self-hosted instances).
    """
    config = _PROVIDER_CONFIG.get(provider)
    if not config:
        return url

    base_url, token_format = config
    auth_prefix = token_format.format(token=token) if token else ""

    # Handle owner/repo format - construct full URL
    is_short_format = "://" not in url and "/" in url and not url.startswith("git@")
    if is_short_format:
        return f"https://{auth_prefix}{base_url}/{url}.git"

    if not token:
        return url

    parsed = urllib.parse.urlparse(url)
    hostname = (parsed.hostname or "").lower()
    if parsed.scheme != "https" or parsed.password or not hostname:
        return url
    if _provider_for_host(hostname) != provider:
        # An auto-detected provider is derived from the URL, so it cannot
        # authorize another host - and never a lookalike of its public ones.
        lookalike = any(
            f".{host}." in f".{hostname}" for host in _provider_hosts(provider)
        )
        # Bitbucket Cloud has no self-hosted variant (that is Data Center),
        # so its token never leaves bitbucket.org.
        if not explicit_provider or lookalike or provider == GitProvider.BITBUCKET:
            return url
    if parsed.username:
        # Azure DevOps clone URLs name the organization as the user; keep it
        # and supply the token as its password.
        auth_prefix = f"{parsed.username}:{token}@"

    netloc = hostname if parsed.port is None else f"{hostname}:{parsed.port}"
    return urllib.parse.urlunparse(parsed._replace(netloc=f"{auth_prefix}{netloc}"))


def _bitbucket_dc_clone_url(url: str) -> str:
    """The `/scm/` clone URL of a Bitbucket Data Center repository.

    Browse URLs (`/projects/PROJ/repos/repo`, `/users/name/repos/repo`) are
    converted, keeping any context path; other URLs are used as given.
    """
    parsed = urllib.parse.urlparse(url)
    match = re.match(r"^(.*?)/(projects|users)/([^/]+)/repos/([^/]+)", parsed.path)
    if parsed.scheme != "https" or "/scm/" in parsed.path or not match:
        return url
    prefix, kind, owner, slug = match.groups()
    if kind == "users":
        owner = f"~{owner}"
    path = f"{prefix}/scm/{owner}/{slug.removesuffix('.git')}.git"
    return urllib.parse.urlunparse(parsed._replace(path=path, query="", fragment=""))


def _bitbucket_dc_clone(url: str, token: str | None) -> tuple[str, dict[str, str]]:
    """Clone URL and git config for a Bitbucket Data Center repository.

    A `username:token` credential goes in the URL as Basic auth. An access or
    OAuth token (bare, or stored as `x-token-auth:<token>`) is sent as a Bearer
    header, which Data Center accepts on every version. The header is scoped to
    the repository's host and passed through the environment, so it stays out
    of argv and the clone's .git/config.
    """
    clone_url = _bitbucket_dc_clone_url(url)
    parsed = urllib.parse.urlparse(clone_url)
    hostname = (parsed.hostname or "").lower()
    if not token or parsed.scheme != "https" or parsed.password or not hostname:
        return clone_url, {}

    username, _, secret = token.partition(":")
    if not secret or username == "x-token-auth":
        username, secret = "", secret or token
    host = hostname if parsed.port is None else f"{hostname}:{parsed.port}"
    if username:
        quote = urllib.parse.quote
        auth = f"{quote(username, safe='')}:{quote(secret, safe='')}@"
        return urllib.parse.urlunparse(parsed._replace(netloc=auth + host)), {}
    # A user the URL names (as Data Center's Clone dialog shows) stays.
    netloc = f"{parsed.username}@{host}" if parsed.username else host
    header = {f"http.https://{host}/.extraHeader": f"Authorization: Bearer {secret}"}
    return urllib.parse.urlunparse(parsed._replace(netloc=netloc)), header


def _git_config_env(config: dict[str, str]) -> dict[str, str] | None:
    """The environment that adds `config` to git's own, or None if empty."""
    if not config:
        return None
    env = dict(os.environ)
    count = int(env.get("GIT_CONFIG_COUNT") or 0)
    for index, (key, value) in enumerate(config.items(), start=count):
        env[f"GIT_CONFIG_KEY_{index}"] = key
        env[f"GIT_CONFIG_VALUE_{index}"] = value
    env["GIT_CONFIG_COUNT"] = str(count + len(config))
    return env


def _clone_source_url(repo: RepoSource) -> str:
    """The URL a repository is cloned from, before any credentials."""
    if repo.provider == GitProvider.BITBUCKET_DATA_CENTER.value:
        return _bitbucket_dc_clone_url(repo.url)
    return repo.url


# Type for functions that fetch tokens by name (e.g., "github_token" -> token value)
TokenFetcher = Callable[[str], str | None]


def _build_clone_command(clone_url: str, dest: Path, ref: str | None) -> list[str]:
    """Build the git clone command."""
    # SHA refs need full clone; branches/tags can use shallow clone
    if _is_commit_sha(ref):
        return ["git", "clone", clone_url, str(dest)]

    cmd = ["git", "clone", "--depth", "1"]
    if ref:
        cmd.extend(["--branch", ref])
    cmd.extend([clone_url, str(dest)])
    return cmd


def _checkout_sha(dest: Path, sha: str) -> bool:
    """Checkout a specific SHA after full clone. Returns True on success.

    On failure, cleans up the cloned directory to prevent orphaned directories
    that block retry attempts.

    Note: We don't use `--` separator because the sha parameter is validated
    by _is_commit_sha() to be 7+ hex characters, making flag injection impossible.
    """
    result = subprocess.run(
        ["git", "-C", str(dest), "checkout", sha],
        capture_output=True,
        text=True,
        timeout=30,
    )
    if result.returncode != 0:
        logger.warning(f"[clone] Failed to checkout {sha}: {result.stderr}")
        # Clean up to prevent orphaned directory blocking retry attempts
        shutil.rmtree(dest, ignore_errors=True)
        return False
    return True


def _has_checkout(dest: Path) -> bool:
    """Whether ``dest`` already holds a git checkout with a commit."""
    if not (dest / ".git").exists():
        return False
    result = subprocess.run(
        ["git", "-C", str(dest), "rev-parse", "--verify", "--quiet", "HEAD"],
        capture_output=True,
        text=True,
        timeout=30,
    )
    return result.returncode == 0


def _clone_single_repo(repo: RepoSource, dest: Path, token: str | None) -> bool:
    """Clone a single repository. Returns True on success.

    A destination that already holds a checkout counts as success and is left
    untouched, so cloning into a workspace that is reused does not fail.
    """
    git_config: dict[str, str] = {}
    try:
        provider = repo.get_provider()
        if provider == GitProvider.BITBUCKET_DATA_CENTER:
            clone_url, git_config = _bitbucket_dc_clone(repo.url, token)
        else:
            clone_url = _build_clone_url(
                repo.url, provider, token, explicit_provider=repo.provider is not None
            )
        provider_str = provider.value
    except ValueError:
        # No provider detected (e.g., file:// URLs) - use URL as-is
        clone_url = repo.url
        provider_str = "local"

    display_url = redact_url_credentials(repo.url)
    logger.info(f"[clone] Cloning {display_url} ({provider_str}) -> {dest.name}/")

    cmd = _build_clone_command(clone_url, dest, repo.ref)

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=CLONE_TIMEOUT,
            env=_git_config_env(git_config),
        )
    except subprocess.TimeoutExpired:
        logger.warning(f"[clone] Timed out: {display_url}")
        return False

    if result.returncode != 0:
        if _has_checkout(dest):
            # A workspace reused across runs already holds the repository.
            # Keep it as it is: its state is why the workspace is reused.
            logger.info(f"[clone] Using existing checkout: {dest.name}/")
            return True
        logger.warning(
            f"[clone] Failed: {redact_url_credentials_in_text(result.stderr)}"
        )
        return False

    # For SHA refs, we did a full clone and need to checkout the specific commit
    if _is_commit_sha(repo.ref) and repo.ref:
        if not _checkout_sha(dest, repo.ref):
            return False

    logger.info(f"[clone] Success: {display_url} -> {dest.name}/")
    return True


class _TokenCache:
    """Simple cache for provider tokens to avoid repeated API calls."""

    def __init__(self, fetcher: TokenFetcher | None):
        self._fetcher = fetcher
        self._cache: dict[str, str | None] = {}

    def get_provider_token(self, token_name: str) -> str | None:
        # Older app servers serve provider tokens under lowercase names.
        return self.get(token_name) or self.get(token_name.lower())

    def get(self, token_name: str) -> str | None:
        if token_name not in self._cache:
            try:
                self._cache[token_name] = (
                    self._fetcher(token_name) if self._fetcher else None
                )
            except Exception as e:
                logger.warning(f"Failed to fetch token '{token_name}': {e}")
                self._cache[token_name] = None
        return self._cache[token_name]


def clone_repos(
    repos: list[RepoSource],
    target_dir: Path,
    token_fetcher: TokenFetcher | None = None,
) -> CloneResult:
    """Clone repositories to the target directory.

    Args:
        repos: List of RepoSource configurations (each specifies provider)
        target_dir: Directory to clone repositories into
        token_fetcher: Callable that takes a token name (e.g., 'GITHUB_TOKEN')
            and returns the token value, or None if not available

    Returns:
        CloneResult with success count, failed repos, and repo mapping
    """
    if not repos:
        logger.info("[clone] No repositories to clone")
        return CloneResult(success_count=0, failed_repos=[], repo_mappings={})

    # Deduplicate repos by URL to prevent orphaned directories
    seen_urls: set[str] = set()
    unique_repos: list[RepoSource] = []
    for repo in repos:
        if repo.url and repo.url not in seen_urls:
            seen_urls.add(repo.url)
            unique_repos.append(repo)
        elif repo.url:
            logger.warning(
                f"[clone] Skipping duplicate URL: {redact_url_credentials(repo.url)}"
            )

    if not unique_repos:
        logger.info("[clone] No repositories to clone after deduplication")
        return CloneResult(success_count=0, failed_repos=[], repo_mappings={})

    logger.info(f"[clone] Cloning {len(unique_repos)} repository(ies)...")
    target_dir.mkdir(parents=True, exist_ok=True)

    tokens = _TokenCache(token_fetcher)
    used_dirs: set[str] = set()
    failed: list[str] = []
    mappings: dict[str, RepoMapping] = {}

    for repo in unique_repos:
        try:
            if not repo.url:
                logger.warning("[clone] Skipping repo with empty URL")
                continue

            # Determine unique directory name
            base_name = _sanitize_dir_name(_extract_repo_name(_clone_source_url(repo)))
            dir_name = _get_unique_dir_name(base_name, used_dirs)
            used_dirs.add(dir_name)
            dest = target_dir / dir_name

            # Clone with provider-specific token (None if provider unknown)
            try:
                token = tokens.get_provider_token(repo.get_token_name())
            except ValueError:
                # No provider (e.g., file:// URLs) - proceed without token
                token = None
            success = _clone_single_repo(repo, dest, token)

            if success:
                mappings[repo.url] = RepoMapping(
                    url=repo.url,
                    dir_name=dir_name,
                    local_path=str(dest),
                    ref=repo.ref,
                )
            else:
                failed.append(redact_url_credentials(repo.url))
        except Exception as e:
            # Don't let one bad repo stop the entire batch
            display_url = redact_url_credentials(repo.url) if repo.url else "<unknown>"
            logger.warning(f"[clone] Error processing {display_url}: {e}")
            failed.append(display_url)

    logger.info(f"[clone] Cloned {len(mappings)}/{len(unique_repos)} repositories")
    if failed:
        logger.warning(f"[clone] Failed: {', '.join(failed)}")

    return CloneResult(
        success_count=len(mappings),
        failed_repos=failed,
        repo_mappings=mappings,
    )


def get_repos_context(repo_mappings: dict[str, RepoMapping]) -> str:
    """Generate a context string describing cloned repositories for the agent.

    Args:
        repo_mappings: Dictionary mapping URLs to RepoMapping objects

    Returns:
        Markdown-formatted string with repository mapping, or empty string if no repos.
    """
    if not repo_mappings:
        return ""

    lines = [
        "## Cloned Repositories",
        "",
        "The following repositories have been cloned to your workspace:",
        "",
    ]

    for url, mapping in repo_mappings.items():
        ref_str = f" (ref: {mapping.ref})" if mapping.ref else ""
        lines.append(f"- `{url}`{ref_str} → `{mapping.local_path}/`")

    lines.append("")
    return "\n".join(lines)
