"""Exercise the advisory workflow's actual inline Python with a fake GitHub API."""

import base64
import copy
import io
import json
import os
import sys
import textwrap
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import urlsplit


GITHUB = Path(__file__).resolve().parents[2]
WORKFLOW = (GITHUB / "workflows/pr-description-feedback.yml").read_text()
SCRIPT = textwrap.dedent(
    WORKFLOW.split("python3 -I - <<'PY'\n", 1)[1].rsplit("PY", 1)[0]
)
REPO = "OpenHands/software-agent-sdk"
BASE = "a" * 40
HEAD = "b" * 40
VALID = """HUMAN:
A sufficiently long note in a synthetic fixture.
AGENT:
## Why
Useful explanation
## Summary
Useful summary
## How to Test
Run the regression tests
## Issue Number
Refs #123
"""


class FeedbackTests(unittest.TestCase):
    def run_feedback(
        self,
        *,
        draft=False,
        ready=True,
        body=VALID,
        fork=False,
        stale=None,
        changed_after=False,
        moved_base=False,
        tamper=False,
        missing_metadata=False,
    ):
        pr = {
            "number": 42,
            "state": "open",
            "body": body,
            "draft": draft,
            "user": {"login": "contributor"},
            "base": {"sha": BASE, "ref": "stack/base", "repo": {"full_name": REPO}},
            "head": {
                "sha": HEAD,
                "ref": "feature",
                "repo": {"full_name": "contributor/sdk" if fork else REPO},
            },
        }
        live = copy.deepcopy(pr)
        if stale == "head":
            live["head"]["sha"] = "c" * 40
        if stale == "body":
            live["body"] += "\nAn edit."
        if missing_metadata:
            del live["body"]
        urls = []

        def get(request, timeout):
            self.assertGreater(timeout, 0)
            url = urlsplit(request.full_url)
            self.assertEqual(url.netloc, "api.github.com")
            self.assertEqual(request.get_method(), "GET")
            path = url.path.removeprefix(f"/repos/{REPO}/")
            urls.append(path)
            if path == "pulls/42":
                result = copy.deepcopy(live)
                if changed_after and urls.count(path) > 1:
                    result["draft"] = not draft
            elif path == "git/ref/heads/stack%2Fbase":
                result = {
                    "ref": "refs/heads/stack/base",
                    "object": {"sha": HEAD if moved_base else BASE},
                }
            elif path.startswith("contents/.github/scripts/"):
                self.assertEqual(url.query, f"ref={BASE}")
                name = Path(path).name
                source = (GITHUB / "scripts" / name).read_bytes()
                if tamper and name == "markdown_sections.py":
                    source += b'\nraise AssertionError("Unreviewed code executed")\n'
                result = {
                    "type": "file",
                    "encoding": "base64",
                    "content": base64.b64encode(source).decode(),
                }
            elif path == "issues/123":
                result = {
                    "created_at": "2026-12-01",
                    "labels": [{"name": "ready-for-dev"}] if ready else [],
                }
            else:
                self.fail(f"Unexpected API path: {path}")
            return io.BytesIO(json.dumps(result).encode())

        with TemporaryDirectory() as directory:
            event = Path(directory) / "event.json"
            event.write_text(json.dumps({"number": 42, "pull_request": pr}))
            env = {
                "GITHUB_EVENT_PATH": str(event),
                "GITHUB_REPOSITORY": REPO,
                "GITHUB_TOKEN": "mock-token",
            }
            with (
                patch.dict(os.environ, env, clear=True),
                patch.object(sys, "path", sys.path.copy()),
                patch.dict(sys.modules),
                patch("urllib.request.urlopen", side_effect=get),
                patch("sys.stdout", new_callable=io.StringIO) as output,
            ):
                for name in ("check_pr_description", "markdown_sections"):
                    sys.modules.pop(name, None)
                try:
                    exec(compile(SCRIPT, "workflow", "exec"), {})
                    status = 0
                except SystemExit as exit:
                    status = exit.code
                return status, output.getvalue(), urls

    def test_same_repo_and_fork_stacked(self):
        for fork in (False, True):
            with self.subTest(fork=fork):
                status, output, urls = self.run_feedback(fork=fork)
                self.assertEqual(status, 0)
                self.assertIn("not trusted enforcement", output)
                self.assertEqual(urls.count("pulls/42"), 2)

    def test_invalid_description_and_unready_issue(self):
        status, output, _ = self.run_feedback(
            body="AGENT:\n## Issue Number\nRefs #123", ready=False
        )
        self.assertEqual(status, 1)
        for text in ("human-written note", "How to Test", "neither `ready-for-dev`"):
            self.assertIn(text, output)

    def test_draft_and_ready_transition(self):
        self.assertEqual(
            self.run_feedback(draft=True, body="")[2],
            ["pulls/42", "git/ref/heads/stack%2Fbase"],
        )
        self.assertEqual(self.run_feedback(draft=False, body="")[0], 1)

    def test_stale_events_fail_closed(self):
        for kwargs in (
            {"stale": "head"},
            {"stale": "body"},
            {"changed_after": True},
            {"moved_base": True},
        ):
            with (
                self.subTest(kwargs=kwargs),
                self.assertRaisesRegex(ValueError, "fresh run"),
            ):
                self.run_feedback(**kwargs)

    def test_missing_metadata_fails_closed(self):
        with self.assertRaises(KeyError):
            self.run_feedback(missing_metadata=True)

    def test_unreviewed_validator_is_not_executed(self):
        with self.assertRaisesRegex(ValueError, "reviewed version"):
            self.run_feedback(tamper=True)


if __name__ == "__main__":
    unittest.main()
