"""Preserve shared-runner behavior without model calls or GitHub writes."""

import json
import subprocess
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from openhands_workflows import automation_adapter as adapter, runner


def test_verification_uses_repository_root_and_redacts_failure(monkeypatch):
    monkeypatch.setenv("OPENHANDS_CHECK_COMMAND", "make check")
    workspace = Mock()
    workspace.execute_command.return_value = SimpleNamespace(
        exit_code=1, stdout="Bearer " + "x" * 24, stderr="test failed"
    )
    with pytest.raises(runner.VerificationError) as error:
        runner._run_check(workspace)
    workspace.execute_command.assert_called_once_with(
        "make check", cwd="/workspace/project", timeout=1800
    )
    assert "test failed" in error.value.diagnostic
    assert "x" * 24 not in error.value.diagnostic


@pytest.mark.parametrize("proposal", [False, True])
def test_aily_review_keeps_entra_and_strips_publication_credentials(
    monkeypatch, proposal
):
    for key in ["CI", "GITHUB_ACTIONS", "GH_TOKEN", "OPENHANDS_PUBLISH_TOKEN"]:
        monkeypatch.setenv(key, "private-test-value")
    monkeypatch.setenv("AILY_ENTRA_TOKEN", "test-entra")
    report = json.dumps({"decision": "approve", "findings": []})
    call = Mock(
        return_value=subprocess.CompletedProcess(
            [], 0, json.dumps({"result": report}), ""
        )
    )
    monkeypatch.setattr(runner, "_run", call)
    args = {"issue": {}, "number": 1, "aily_cli": "aily"}
    if proposal:
        result = runner._review_proposal_with_claude(proposal="plan", **args)
    else:
        result = runner._review_with_claude(diff="diff", **args)
    assert result["decision"] == "approve"
    assert call.call_args.args[0][:3] == ["aily", "claude", "--entra"]
    environment = call.call_args.kwargs["env"]
    assert environment["AILY_ENTRA_TOKEN"] == "test-entra"
    assert not {"CI", "GITHUB_ACTIONS", "GH_TOKEN", "OPENHANDS_PUBLISH_TOKEN"} & (
        environment.keys()
    )


def test_aily_failure_redacts_actual_entra_token(monkeypatch):
    monkeypatch.setenv("AILY_ENTRA_TOKEN", "private-entra-value")
    monkeypatch.setattr(
        runner,
        "_run",
        Mock(
            return_value=(
                subprocess.CompletedProcess([], 1, "", "denied private-entra-value")
            )
        ),
    )
    with pytest.raises(runner.WorkflowError) as error:
        runner._review_with_claude(diff="diff", issue={}, number=1, aily_cli="aily")
    assert "private-entra-value" not in str(error.value)
    assert "REDACTED" in str(error.value)


def test_review_notes_remain_advisory_and_escape_untrusted_text():
    note = runner._format_pr_followup_comment(
        verification_passed=True,
        verification_notes=[],
        review_error=None,
        review_passes=2,
        review={
            "decision": "changes_requested",
            "findings": [
                {
                    "severity": "blocking",
                    "path": "a.py",
                    "problem": "<script>@owner</script>",
                    "suggestion": "fix it",
                }
            ],
        },
    )
    assert "advisory" in note
    assert "&lt;script&gt;&#64;owner" in note
    assert "<script>" not in note


def test_proposal_review_stops_after_bounded_failed_attempts(monkeypatch, tmp_path):
    monkeypatch.setattr(runner, "_find_saved_proposal", Mock(return_value=None))
    workspace, conversation = MagicMock(), Mock()
    monkeypatch.setattr(
        runner, "_start_openhands", Mock(return_value=(workspace, conversation))
    )
    monkeypatch.setattr(runner, "_last_agent_message", Mock(return_value="proposal"))
    monkeypatch.setattr(
        runner, "_openhands_proposal_correction", Mock(return_value="revised proposal")
    )
    review = Mock(return_value={"decision": "changes_requested", "findings": []})
    monkeypatch.setattr(runner, "_review_proposal_with_claude", review)
    comment = Mock()
    monkeypatch.setattr(runner, "_comment", comment)
    with pytest.raises(runner.WorkflowError, match="bounded"):
        runner._run_proposal_phase(
            repo_path=tmp_path,
            issue={},
            number=1,
            repository="owner/repo",
            check_command="make check",
            actions_token="test",
            api_key="test",
            model="test",
            base_url="https://example.test",
            image="test",
            aily_cli="aily",
        )
    assert review.call_count == 3
    comment.assert_not_called()


@pytest.mark.parametrize("raw", [None, "{}", '{"event":{}}'])
def test_adapter_rejects_missing_or_invalid_event(monkeypatch, raw):
    if raw is None:
        monkeypatch.delenv("AUTOMATION_EVENT_PAYLOAD", raising=False)
    else:
        monkeypatch.setenv("AUTOMATION_EVENT_PAYLOAD", raw)
    with pytest.raises(ValueError):
        adapter._load_event()


def test_adapter_normalizes_event_and_refuses_foreign_issue(monkeypatch):
    monkeypatch.setenv(
        "AUTOMATION_EVENT_PAYLOAD",
        json.dumps(
            {
                "event": {
                    "repository": {"full_name": "owner/repo"},
                    "action": "created",
                    "comment": {},
                }
            }
        ),
    )
    _, repository, key = adapter._load_event()
    assert (repository, key) == ("owner/repo", "issue_comment.created")
    monkeypatch.setattr(
        adapter.subprocess,
        "run",
        Mock(
            return_value=(
                subprocess.CompletedProcess([], 0, '{"number":2,"title":"other"}', "")
            )
        ),
    )
    with pytest.raises(ValueError, match="different or invalid"):
        adapter._fetch_full_issue(repository, 1, "test-token")


def test_adapter_callback_remains_owned_by_outer_workflow(monkeypatch):
    monkeypatch.setenv("AUTOMATION_CALLBACK_URL", "https://example.test/callback")
    monkeypatch.setenv("AUTOMATION_CALLBACK_API_KEY", "test-callback-key")
    monkeypatch.setattr(adapter, "_load_event", Mock(side_effect=ValueError("bad")))
    notify = Mock()
    monkeypatch.setattr(adapter, "_notify_completion", notify)
    assert adapter.main() == 1
    notify.assert_called_once_with(
        "https://example.test/callback", "test-callback-key", "FAILED", "ValueError"
    )
    assert "AUTOMATION_CALLBACK_URL" not in adapter.os.environ


def test_terminal_timeout_is_capped_and_environment_restored(monkeypatch, tmp_path):
    monkeypatch.setenv(runner.TERMINAL_TIMEOUT_ENV, "1000")
    captured = []

    def construct_workspace(**kwargs):
        captured.append(float(runner.os.environ[runner.TERMINAL_TIMEOUT_ENV]))
        raise RuntimeError("stop before starting Docker")

    monkeypatch.setattr(runner, "DockerWorkspace", construct_workspace)
    with pytest.raises(RuntimeError, match="before starting"):
        runner._start_openhands(
            tmp_path,
            {},
            1,
            "quick-fix",
            "owner/repo",
            "make check",
            phase="implementation",
            api_key="test",
            model="test",
            base_url="https://example.test",
            image="test",
        )
    assert captured[0] * 0.9 == pytest.approx(300)
    assert runner.os.environ[runner.TERMINAL_TIMEOUT_ENV] == "1000"


def test_failed_final_verification_prevents_publication(monkeypatch, tmp_path):
    (tmp_path / ".git").mkdir()
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"issue": {"number": 1, "title": "Fix"}}))
    environment = {
        "GITHUB_EVENT_PATH": str(event),
        "GITHUB_REPOSITORY": "owner/repo",
        "GITHUB_REPOSITORY_OWNER": "owner",
        "TARGET_REPO_PATH": str(tmp_path),
        "OPENHANDS_FLOW_LABEL": "agent:openhands-quick-fix",
        "OPENHANDS_LLM_API_KEY": "test-key",
        "GITHUB_TOKEN": "test-token",
    }
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    for name in [
        "_assert_clean_checkout",
        "_ensure_no_pull_request",
        "_check_remote_branch",
        "_git",
    ]:
        monkeypatch.setattr(runner, name, Mock())
    workspace, conversation = MagicMock(), Mock()
    monkeypatch.setattr(
        runner, "_start_openhands", Mock(return_value=(workspace, conversation))
    )
    monkeypatch.setattr(
        runner,
        "_run_check",
        Mock(side_effect=runner.VerificationError("check failed", "assertion failed")),
    )
    publish = Mock()
    monkeypatch.setattr(runner, "_publish", publish)
    assert runner.main() == 1
    conversation.run.assert_called_once()
    publish.assert_not_called()
    workspace.__exit__.assert_called_once()
