"""Bridge GitHub events received by OpenHands Automation to the shared runner.

This entrypoint runs in the trusted local Agent Server runtime. Agent execution
still happens in the runner's isolated DockerWorkspace; publication credentials
are removed from the environment before the agent starts.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from pathlib import Path


SHARED_FLOW_LABEL = "agent:openhands-full-development"
DEFAULT_MODEL = "openai/us.openai.gpt-6-luna"
DEFAULT_BASE_URL = "https://litellm.shared.aily-app.com"


def _fail(message: str) -> int:
    print(f"Automation workflow stopped: {message}", file=sys.stderr)
    return 1


def _load_event() -> tuple[dict, str, str]:
    raw = os.environ.get("AUTOMATION_EVENT_PAYLOAD")
    if not raw:
        raise ValueError("Automation did not provide an event payload")
    context = json.loads(raw)
    event = context.get("event")
    if not isinstance(event, dict):
        raise ValueError("Automation event payload has no GitHub event")
    repository = event.get("repository") or {}
    full_name = repository.get("full_name")
    if not isinstance(full_name, str) or not re.fullmatch(
        r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", full_name
    ):
        raise ValueError("GitHub event has an invalid repository name")
    event_key = event.get("event_key")
    if not isinstance(event_key, str):
        action = event.get("action")
        event_key = (
            "issues.labeled"
            if action == "labeled"
            else "issue_comment.created"
            if action == "created" and isinstance(event.get("comment"), dict)
            else ""
        )
    return event, full_name, event_key


def _github_token() -> str:
    result = subprocess.run(
        ["gh", "auth", "token", "--hostname", "github.com"],
        check=False,
        capture_output=True,
        text=True,
        timeout=15,
    )
    token = result.stdout.strip()
    if result.returncode or not token:
        raise ValueError(
            "GitHub CLI is not authenticated for the Automation service account"
        )
    return token


def _clone_repository(repository: str, destination: Path, token: str) -> None:
    # Use gh's credential helper; do not put credentials in the clone URL.
    result = subprocess.run(
        ["gh", "repo", "clone", repository, str(destination)],
        check=False,
        capture_output=True,
        text=True,
        timeout=180,
        env={**os.environ, "GH_TOKEN": token},
    )
    if result.returncode:
        raise ValueError("Could not clone the target GitHub repository")


def _fetch_full_issue(repository: str, number: int, token: str) -> dict:
    """Restore GitHub Issue fields dropped by Automation's typed event schema."""
    result = subprocess.run(
        ["gh", "api", f"repos/{repository}/issues/{number}"],
        check=False,
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "GH_TOKEN": token},
    )
    if result.returncode:
        raise ValueError("Could not retrieve the complete GitHub Issue")
    try:
        full_issue = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ValueError("GitHub returned an invalid Issue response") from exc
    if (
        not isinstance(full_issue, dict)
        or full_issue.get("number") != number
        or full_issue.get("pull_request")
        or not isinstance(full_issue.get("title"), str)
    ):
        raise ValueError("GitHub returned a different or invalid Issue")
    return full_issue


def _notify_completion(
    callback_url: str | None, api_key: str, status: str, error: str = ""
) -> None:
    if not callback_url:
        return
    body = {"status": status, "run_id": os.environ.get("AUTOMATION_RUN_ID")}
    if error:
        body["error"] = error[:2000]
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(
        callback_url,
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=15) as response:
        if response.status != 200:
            raise RuntimeError("Automation completion callback was rejected")


def main() -> int:
    # The runner creates one or more SDK workspaces for agent/review steps.
    # Their context managers must not mark the whole Automation run complete
    # before Claude review and GitHub publication finish. The adapter owns the
    # single final callback for the entire workflow.
    callback_url = os.environ.pop("AUTOMATION_CALLBACK_URL", None)
    callback_api_key = os.environ.get("AUTOMATION_CALLBACK_API_KEY", "")
    try:
        event, repository, event_key = _load_event()
        issue = event.get("issue")
        if not isinstance(issue, dict) or issue.get("pull_request"):
            return _fail("only GitHub Issues are supported")

        owner = repository.split("/", 1)[0]
        if event_key == "issues.labeled":
            # Automation's GitHub event schema normalizes IssuesPayload and
            # drops the raw `label` field before persisting the run payload.
            # The active Automation trigger already filters this exact label;
            # keep the owner check here as a second authorization gate.
            if (event.get("sender") or {}).get("login", "").lower() != owner.lower():
                return _fail("only the repository owner can start this flow")
            phase = "proposal"
        elif event_key == "issue_comment.created":
            comment = event.get("comment") or {}
            if comment.get("user", {}).get("login", "").lower() != owner.lower():
                return _fail("only the repository owner can approve implementation")
            if (
                not str(comment.get("body", ""))
                .strip()
                .lower()
                .startswith("/openhands approve")
            ):
                return _fail("comment is not an OpenHands approval")
            phase = "implementation"
        else:
            return _fail("unsupported GitHub event")

        token = _github_token()
        # Automation stores a typed, normalized event which omits fields such
        # as issue.body. Rehydrate from GitHub so the shared workflow sees the
        # same title/body/labels that a direct GitHub Actions event provides.
        issue = _fetch_full_issue(repository, int(issue["number"]), token)
        event["issue"] = issue
        workspace_base = Path(os.environ.get("WORKSPACE_BASE", tempfile.gettempdir()))
        workspace_base.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix="openhands-automation-", dir=workspace_base
        ) as temp:
            root = Path(temp)
            checkout = root / "target"
            _clone_repository(repository, checkout, token)
            event_file = root / "github-event.json"
            event_file.write_text(json.dumps(event), encoding="utf-8")

            os.environ["GITHUB_EVENT_PATH"] = str(event_file)
            os.environ["GITHUB_REPOSITORY"] = repository
            os.environ["GITHUB_REPOSITORY_OWNER"] = owner
            os.environ["GITHUB_TOKEN"] = token
            os.environ["OPENHANDS_FLOW_LABEL"] = SHARED_FLOW_LABEL
            os.environ["OPENHANDS_WORKFLOW_PHASE"] = phase
            os.environ["TARGET_REPO_PATH"] = str(checkout)
            os.environ["OPENHANDS_LLM_API_KEY"] = os.environ.get("LLM_API_KEY", "")
            os.environ["OPENHANDS_LLM_MODEL"] = DEFAULT_MODEL
            os.environ["OPENHANDS_LLM_BASE_URL"] = os.environ.get(
                "LLM_BASE_URL", DEFAULT_BASE_URL
            )
            os.environ["OPENHANDS_LLM_REASONING_EFFORT"] = "medium"
            os.environ["AILY_CLI"] = "aily"
            from openhands_workflows.runner import main as run_shared_flow

            exit_code = run_shared_flow()
            status = "COMPLETED" if exit_code == 0 else "FAILED"
            error = (
                ""
                if exit_code == 0
                else f"Shared workflow exited with code {exit_code}."
            )
            _notify_completion(callback_url, callback_api_key, status, error)
            return exit_code
    except Exception as exc:
        message = type(exc).__name__
        try:
            _notify_completion(callback_url, callback_api_key, "FAILED", message)
        except (OSError, urllib.error.URLError):
            message += "; Automation completion callback failed"
        return _fail(message)


if __name__ == "__main__":
    raise SystemExit(main())
