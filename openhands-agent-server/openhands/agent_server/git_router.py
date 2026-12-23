"""Git router for OpenHands SDK."""

import asyncio
import functools
import logging
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Path as PathParam, Query

from openhands.agent_server.access import reads
from openhands.agent_server.auth import Principal, Role
from openhands.agent_server.dependencies import check_api_credential, get_secrets_store
from openhands.agent_server.errors import error_for_status, error_responses
from openhands.agent_server.file_access import file_access_policy
from openhands.agent_server.git_provider_service import (
    GitProviderAPIError,
    MissingGitProviderTokenError,
    UnsupportedGitProviderError,
    get_provider_pull_request,
    search_provider_repositories,
)
from openhands.agent_server.persistence import FileSecretsStore
from openhands.agent_server.server_context import ServerContext, get_server_context
from openhands.agent_server.server_details_router import update_last_execution_time
from openhands.sdk.errors import Conflict, Invalid, RateLimited, Unprocessable
from openhands.sdk.git.exceptions import GitError, GitRepositoryError
from openhands.sdk.git.git_changes import get_git_changes
from openhands.sdk.git.git_commits import (
    get_commit_changes,
    get_commit_file_diff,
    get_git_commits,
)
from openhands.sdk.git.git_diff import get_git_diff
from openhands.sdk.git.models import (
    GitChange,
    GitCommitsPage,
    GitDiff,
    GitProviderRepositoryPage,
    GitPullRequestStatus,
)
from openhands.sdk.workspace.repo import GitProvider


git_router = APIRouter(prefix="/git", tags=["Git"])
runtime_git_router = APIRouter(prefix="/git", tags=["Git"])
logger = logging.getLogger(__name__)


_REF_QUERY_DESCRIPTION = (
    "Optional git ref to diff against (e.g. 'HEAD' for git status-style "
    "changes, or a commit hash). When omitted, the upstream/default branch "
    "is auto-detected."
)

_COMMIT_QUERY_DESCRIPTION = (
    "Optional commit SHA. When set, the diff is the change that commit "
    "introduced (vs its first parent), read entirely from git objects so "
    "deleted files still render. Mutually exclusive with 'ref'."
)

# Hex-only so a path/query value can never reach git argv as an option
# (list-args protect against shell injection, not option injection).
_SHA_PATTERN = r"^[0-9a-fA-F]{4,64}$"


def _repo_path(path: str) -> Path:
    """Reject an empty path, which Path() would turn into the server's own cwd."""
    if not path:
        raise Invalid("'path' must not be empty")
    return Path(path)


async def _check_reader_path(
    principal: Principal, context: ServerContext, path: str
) -> None:
    """A reader gets Git data only inside the workspace root; otherwise 403."""
    if principal.role is Role.READ:
        await asyncio.to_thread(file_access_policy(context).check, _repo_path(path))


async def _get_git_changes(path: str, ref: str | None) -> list[GitChange]:
    """Internal helper to get git changes for a given path."""
    update_last_execution_time()
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(
            None, functools.partial(get_git_changes, _repo_path(path), ref=ref)
        )
    except GitRepositoryError:
        # A non-repo workspace has no git changes to report; respond with an
        # empty list so the Changes tab can render normally instead of 500ing.
        logger.debug("Path %s is not a git repository; returning no changes", path)
        return []


async def _get_git_diff(path: str, ref: str | None) -> GitDiff:
    """Internal helper to get git diff for a given path."""
    update_last_execution_time()
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(
            None, functools.partial(get_git_diff, _repo_path(path), ref=ref)
        )
    except GitRepositoryError:
        # Only collapse the not-a-repo case to an empty diff; file-level
        # GitPathError (missing/oversize/outside-repo) stays a 500 so
        # callers can distinguish it from "no changes".
        logger.debug("Path %s is not in a git repository; returning empty diff", path)
        return GitDiff(modified=None, original=None)


async def _get_git_commits(path: str, limit: int) -> GitCommitsPage:
    """Internal helper to list commits for a given repo path."""
    update_last_execution_time()
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(
            None, functools.partial(get_git_commits, _repo_path(path), limit=limit)
        )
    except GitRepositoryError:
        # A non-repo workspace has no commits to report; respond with an
        # empty page so the commits section can render its empty state.
        logger.debug("Path %s is not a git repository; returning no commits", path)
        return GitCommitsPage(commits=[], has_more=False)


async def _get_commit_changes(path: str, sha: str) -> list[GitChange]:
    """Internal helper to get the files changed by one commit."""
    update_last_execution_time()
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(
            None, functools.partial(get_commit_changes, _repo_path(path), sha)
        )
    except GitRepositoryError:
        logger.debug("Path %s is not a git repository; returning no changes", path)
        return []


async def _get_commit_file_diff(path: str, commit: str) -> GitDiff:
    """Internal helper to get one file's diff as changed by one commit."""
    update_last_execution_time()
    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(
            None, functools.partial(get_commit_file_diff, _repo_path(path), commit)
        )
    except GitRepositoryError:
        logger.debug("Path %s is not in a git repository; returning empty diff", path)
        return GitDiff(modified=None, original=None)


# Not @reads: acts with the stored Git provider token.
@git_router.get("/repositories/search", response_model=GitProviderRepositoryPage)
async def git_repositories_search(
    provider: Annotated[GitProvider, Query(description="Git provider to search")],
    query: Annotated[
        str | None, Query(description="Optional repository name filter")
    ] = None,
    limit: Annotated[
        int, Query(ge=1, le=100, description="Maximum repositories to return")
    ] = 100,
    page_id: Annotated[
        str | None, Query(description="Provider-specific page cursor")
    ] = None,
    secrets_store: FileSecretsStore = Depends(get_secrets_store),
) -> GitProviderRepositoryPage:
    """List repositories accessible to a configured git provider token."""
    try:
        return await search_provider_repositories(
            secrets_store,
            provider,
            query=query,
            limit=limit,
            page_id=page_id,
        )
    except UnsupportedGitProviderError as e:
        raise Invalid(str(e)) from e
    except GitProviderAPIError as e:
        raise error_for_status(e.status_code, str(e)) from e


# One path segment of a GitHub owner or repository name. "." and ".." also
# match, and the handler refuses them so the provider URL cannot climb out of
# /repos/{owner}/{repo} (the pattern engine has no lookahead).
_OWNER_REPO_PATTERN = r"^[A-Za-z0-9_.-]+$"
_DOT_SEGMENTS = frozenset({".", ".."})
MISSING_PROVIDER_TOKEN_CODE = "missing_provider_token"


# Not @reads: acts with the stored Git provider token.
@git_router.get(
    "/repositories/{owner}/{repo}/pull-requests/{number}",
    response_model=GitPullRequestStatus,
    responses=error_responses(
        {
            Conflict: "No token is configured for the provider. The detail is "
            f'{{"code": "{MISSING_PROVIDER_TOKEN_CODE}", "message": ...}}, '
            "so a client can hide the status instead of showing an error.",
            RateLimited: "The provider's rate limit was reached.",
        }
    ),
)
async def git_pull_request_status(
    owner: Annotated[str, PathParam(pattern=_OWNER_REPO_PATTERN)],
    repo: Annotated[str, PathParam(pattern=_OWNER_REPO_PATTERN)],
    number: Annotated[int, PathParam(ge=1)],
    provider: Annotated[
        GitProvider, Query(description="Git provider hosting the repository")
    ],
    secrets_store: FileSecretsStore = Depends(get_secrets_store),
) -> GitPullRequestStatus:
    """Read a pull request's state and the combined CI result of its head commit."""
    if owner in _DOT_SEGMENTS or repo in _DOT_SEGMENTS:
        raise Unprocessable("'owner' and 'repo' must not be '.' or '..'")
    try:
        return await get_provider_pull_request(
            secrets_store, provider, owner, repo, number
        )
    except UnsupportedGitProviderError as e:
        raise Invalid(str(e)) from e
    except MissingGitProviderTokenError as e:
        raise Conflict({"code": MISSING_PROVIDER_TOKEN_CODE, "message": str(e)}) from e
    except GitProviderAPIError as e:
        raise error_for_status(e.status_code, str(e), retry_after=e.retry_after) from e


@git_router.get("/changes")
@runtime_git_router.get("/changes")
@reads
async def git_changes_query(
    path: str = Query(..., description="The git repository path"),
    ref: str | None = Query(None, description=_REF_QUERY_DESCRIPTION),
    principal: Principal = Depends(check_api_credential),
    context: ServerContext = Depends(get_server_context),
) -> list[GitChange]:
    """Get git changes using query parameter (preferred method)."""
    await _check_reader_path(principal, context, path)
    try:
        return await _get_git_changes(path, ref)
    except GitError as e:
        # GitRepositoryError is already handled in the helper (returns []).
        # Any remaining GitError subclass (e.g. GitCommandError) surfaces as
        # 400 so the client can show an actionable error instead of an
        # opaque 500.
        raise Invalid(str(e))


@git_router.get("/diff")
@runtime_git_router.get("/diff")
@reads
async def git_diff_query(
    path: str = Query(..., description="The file path to get diff for"),
    ref: str | None = Query(None, description=_REF_QUERY_DESCRIPTION),
    commit: str | None = Query(
        None, pattern=_SHA_PATTERN, description=_COMMIT_QUERY_DESCRIPTION
    ),
    principal: Principal = Depends(check_api_credential),
    context: ServerContext = Depends(get_server_context),
) -> GitDiff:
    """Get git diff using query parameter (preferred method)."""
    await _check_reader_path(principal, context, path)
    if ref is not None and commit is not None:
        raise Invalid("'ref' and 'commit' are mutually exclusive")
    try:
        if commit is not None:
            return await _get_commit_file_diff(path, commit)
        return await _get_git_diff(path, ref)
    except GitError as e:
        # GitRepositoryError is already handled in the helpers (returns an
        # empty diff). Any remaining GitError subclass (e.g. GitCommandError,
        # GitPathError) surfaces as 400 so the client can show an actionable
        # error instead of an opaque 500.
        raise Invalid(str(e))


@git_router.get("/commits")
@runtime_git_router.get("/commits")
@reads
async def git_commits_query(
    path: str = Query(..., description="The git repository path"),
    limit: int = Query(50, ge=1, le=200, description="Maximum commits to return"),
    principal: Principal = Depends(check_api_credential),
    context: ServerContext = Depends(get_server_context),
) -> GitCommitsPage:
    """List the repository's most recent commits, newest first."""
    await _check_reader_path(principal, context, path)
    try:
        return await _get_git_commits(path, limit)
    except GitError as e:
        # GitRepositoryError is already handled in the helper (returns an
        # empty page). Any remaining GitError subclass surfaces as 400.
        raise Invalid(str(e))


@git_router.get("/commits/{sha}/changes")
@runtime_git_router.get("/commits/{sha}/changes")
@reads
async def git_commit_changes_query(
    sha: str = PathParam(..., pattern=_SHA_PATTERN, description="Commit SHA"),
    path: str = Query(..., description="The git repository path"),
    principal: Principal = Depends(check_api_credential),
    context: ServerContext = Depends(get_server_context),
) -> list[GitChange]:
    """Get the files changed by a single commit (vs its first parent)."""
    await _check_reader_path(principal, context, path)
    try:
        return await _get_commit_changes(path, sha)
    except GitError as e:
        # GitRepositoryError is already handled in the helper (returns []).
        # An unknown/unresolvable sha raises GitCommandError -> 400.
        raise Invalid(str(e))
