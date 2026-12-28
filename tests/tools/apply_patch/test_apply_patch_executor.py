import os
from pathlib import Path

import pytest

from openhands.tools.apply_patch.definition import ApplyPatchAction, ApplyPatchExecutor


@pytest.fixture()
def tmp_ws(tmp_path: Path) -> Path:
    # match other tool tests: use pytest tmp_path as a workspace root
    return tmp_path


def run_exec(ws: Path, patch: str):
    ex = ApplyPatchExecutor(workspace_root=str(ws))
    return ex(ApplyPatchAction(patch=patch))


def test_create_modify_delete(tmp_ws: Path):
    # 1) create FACTS.txt
    patch1 = (
        "*** Begin Patch\n"
        "*** Add File: FACTS.txt\n"
        "+OpenHands SDK integrates tools.\n"
        "*** End Patch"
    )
    obs1 = run_exec(tmp_ws, patch1)
    assert not obs1.is_error
    fp = tmp_ws / "FACTS.txt"
    assert fp.exists()
    assert fp.read_text().rstrip("\n") == "OpenHands SDK integrates tools."

    # 2) append a second line
    patch2 = (
        "*** Begin Patch\n"
        "*** Update File: FACTS.txt\n"
        "@@\n"
        " OpenHands SDK integrates tools.\n"
        "+ApplyPatch works.\n"
        "*** End Patch"
    )
    obs2 = run_exec(tmp_ws, patch2)
    assert not obs2.is_error
    assert fp.read_text() == ("OpenHands SDK integrates tools.\nApplyPatch works.")

    # 3) delete
    patch3 = "*** Begin Patch\n*** Delete File: FACTS.txt\n*** End Patch"
    obs3 = run_exec(tmp_ws, patch3)
    assert not obs3.is_error
    assert not fp.exists()


def test_reject_absolute_path(tmp_ws: Path):
    # refuse escape/absolute paths
    patch = (
        "*** Begin Patch\n"
        f"*** Add File: {os.path.abspath('/etc/passwd')}\n"
        "+x\n"
        "*** End Patch"
    )
    obs = run_exec(tmp_ws, patch)
    assert obs.is_error
    assert "Absolute or escaping paths" in obs.text


def test_multi_hunk_success_single_file(tmp_ws: Path):
    fp = tmp_ws / "multi_success.txt"
    fp.write_text("a1\na2\na3\na4\na5\n")

    patch = (
        "*** Begin Patch\n"
        "*** Update File: multi_success.txt\n"
        "@@\n"
        " a1\n"
        "-a2\n"
        "+A2\n"
        " a3\n"
        " a4\n"
        "-a5\n"
        "+A5\n"
        "*** End Patch"
    )

    obs = run_exec(tmp_ws, patch)
    assert not obs.is_error
    assert fp.read_text() == "a1\nA2\na3\na4\nA5\n"


def test_multi_file_update_single_patch(tmp_ws: Path):
    fp1 = tmp_ws / "file1.txt"
    fp2 = tmp_ws / "file2.txt"
    fp1.write_text("x1\nx2\n")
    fp2.write_text("y1\ny2\n")

    patch = (
        "*** Begin Patch\n"
        "*** Update File: file1.txt\n"
        "@@\n"
        " x1\n"
        "-x2\n"
        "+X2\n"
        "*** Update File: file2.txt\n"
        "@@\n"
        " y1\n"
        "-y2\n"
        "+Y2\n"
        "*** End Patch"
    )

    obs = run_exec(tmp_ws, patch)
    assert not obs.is_error
    assert fp1.read_text() == "x1\nX2\n"
    assert fp2.read_text() == "y1\nY2\n"


def test_multi_file_add_update_delete_single_patch(tmp_ws: Path):
    existing = tmp_ws / "existing.txt"
    to_delete = tmp_ws / "delete_me.txt"
    existing.write_text("base\n")
    to_delete.write_text("gone soon\n")

    patch = (
        "*** Begin Patch\n"
        "*** Add File: added.txt\n"
        "+new content\n"
        "*** Update File: existing.txt\n"
        "@@\n"
        " base\n"
        "+more\n"
        "*** Delete File: delete_me.txt\n"
        "*** End Patch"
    )

    obs = run_exec(tmp_ws, patch)
    assert not obs.is_error

    added = tmp_ws / "added.txt"
    assert added.exists()
    assert added.read_text() == "new content"

    assert existing.read_text() == "base\nmore\n"
    assert not to_delete.exists()


def test_multi_hunk_invalid_context_error(tmp_ws: Path):
    fp = tmp_ws / "multi.txt"
    fp.write_text("line1\nline2\nline3\nline4\n")

    patch = (
        "*** Begin Patch\n"
        "*** Update File: multi.txt\n"
        "@@\n"
        " line1\n"
        "-line2\n"
        "+line2a\n"
        " line3\n"
        "@@\n"
        " line3\n"
        "+line3a\n"
        " line4\n"
        "*** End Patch"
    )

    obs = run_exec(tmp_ws, patch)
    assert obs.is_error
    assert "Invalid Context" in obs.text


def test_fuzz_matching_trailing_spaces(tmp_ws: Path):
    fp = tmp_ws / "fuzz.txt"
    fp.write_text("a\ncontext line   \nend\n")

    patch = (
        "*** Begin Patch\n"
        "*** Update File: fuzz.txt\n"
        "@@\n"
        " context line\n"
        "-end\n"
        "+END\n"
        "*** End Patch"
    )

    obs = run_exec(tmp_ws, patch)
    assert not obs.is_error
    # fuzz should be > 0 because whitespace-stripped context is used
    assert obs.fuzz > 0
    assert fp.read_text() == "a\ncontext line   \nEND\n"


@pytest.mark.parametrize(
    ("patch", "expected_message"),
    [
        # The reference implementation bubbles a FileNotFoundError here; the SDK
        # converts it into a DiffError so the tool returns an error observation.
        pytest.param(
            "*** Begin Patch\n*** Delete File: missing.txt\n*** End Patch",
            "Missing File",
            id="delete_missing_file",
        ),
        pytest.param(
            "*** Begin Patch\n"
            "*** Add File: dup.txt\n"
            "+one\n"
            "*** Add File: dup.txt\n"
            "+two\n"
            "*** End Patch",
            "Add File Error: Duplicate Path",
            id="duplicate_add_file",
        ),
        pytest.param(
            "*** Begin Patch\n*** Add File: ../escape.txt\n+x\n*** End Patch",
            "Absolute or escaping paths",
            id="path_escape_with_parent_directory",
        ),
    ],
)
def test_invalid_patch_returns_error(tmp_ws: Path, patch: str, expected_message: str):
    obs = run_exec(tmp_ws, patch)
    assert obs.is_error
    assert expected_message in obs.text


def test_update_missing_file_error_names_update(tmp_ws: Path):
    patch = "*** Begin Patch\n*** Update File: missing.txt\n@@\n-a\n+b\n*** End Patch"
    obs = run_exec(tmp_ws, patch)

    assert obs.is_error
    assert "Missing File" in obs.text
    assert "Delete File" not in obs.text


def test_update_non_utf8_file_returns_error_observation(tmp_ws: Path):
    fp = tmp_ws / "latin1.txt"
    fp.write_bytes("café\n".encode("latin-1"))
    patch = "*** Begin Patch\n*** Update File: latin1.txt\n@@\n-caf\n+x\n*** End Patch"
    obs = run_exec(tmp_ws, patch)

    assert obs.is_error
    assert fp.read_bytes() == "café\n".encode("latin-1")


def test_update_directory_returns_error_observation(tmp_ws: Path):
    (tmp_ws / "sub").mkdir()
    patch = "*** Begin Patch\n*** Update File: sub\n@@\n-a\n+b\n*** End Patch"
    obs = run_exec(tmp_ws, patch)

    assert obs.is_error


def test_reject_sibling_prefix_path_escape(tmp_path: Path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "workspace-escape" / "owned.txt"

    patch = (
        "*** Begin Patch\n"
        "*** Add File: ../workspace-escape/owned.txt\n"
        "+x\n"
        "*** End Patch"
    )
    obs = run_exec(workspace, patch)

    assert obs.is_error
    assert "Absolute or escaping paths" in obs.text
    assert not outside.exists()


def test_malformed_patch_header_returns_differror(tmp_ws: Path):
    """A patch missing '*** Begin Patch' must return a structured error, not crash.

    Before the assert→DiffError fix, process_patch() used assert to validate
    the header. Python disables assert with -O (optimized mode, used in Docker
    production images), so a bad header would silently pass and corrupt state.
    Now it raises DiffError which is caught and returned as is_error=True.
    """
    obs = run_exec(tmp_ws, "INVALID HEADER\n*** End Patch")
    assert obs.is_error
    assert "Begin Patch" in obs.text


def test_invalid_move_to_path_returns_differror(tmp_ws: Path):
    """A '*** Move to:' with '..' components must be rejected as a structured error.

    The original Parser.parse() had a TODO acknowledging this check was missing.
    An unvalidated move_to path could allow the agent to move files outside the
    workspace.
    """
    fp = tmp_ws / "source.txt"
    fp.write_text("hello\n")
    patch = (
        "*** Begin Patch\n"
        "*** Update File: source.txt\n"
        "*** Move to: ../outside.txt\n"
        "@@\n"
        " hello\n"
        "*** End Patch"
    )
    obs = run_exec(tmp_ws, patch)
    assert obs.is_error
    assert "Invalid move path" in obs.text


def test_rejected_patch_does_not_apply_earlier_files(tmp_ws: Path):
    patch = (
        "*** Begin Patch\n"
        "*** Add File: ok.txt\n"
        "+x\n"
        "*** Add File: ../escape.txt\n"
        "+y\n"
        "*** End Patch"
    )
    obs = run_exec(tmp_ws, patch)

    assert obs.is_error
    assert not (tmp_ws / "ok.txt").exists()
    assert not (tmp_ws.parent / "escape.txt").exists()


@pytest.mark.skipif(
    os.name == "nt", reason="text-mode writes emit CRLF natively on Windows"
)
def test_update_preserves_crlf_line_endings(tmp_ws: Path):
    fp = tmp_ws / "crlf.txt"
    fp.write_bytes(b"a\r\nb\r\n")
    patch = "*** Begin Patch\n*** Update File: crlf.txt\n@@\n a\n-b\n+B\n*** End Patch"
    obs = run_exec(tmp_ws, patch)

    assert not obs.is_error
    assert fp.read_bytes() == b"a\r\nB\r\n"


def test_apply_patch_tool_responses_schema_accepts_add_summary(tmp_ws: Path):
    import uuid

    from openhands.sdk import LLM, Agent
    from openhands.sdk.conversation.state import ConversationState
    from openhands.sdk.workspace import LocalWorkspace
    from openhands.tools.apply_patch.definition import ApplyPatchTool

    state = ConversationState.create(
        id=uuid.uuid4(),
        agent=Agent(llm=LLM(model="test-model", usage_id="test"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(tmp_ws)),
    )
    tool = ApplyPatchTool.create(state)[0]
    spec = tool.to_responses_tool(add_security_risk_prediction=False, add_summary=False)
    assert spec["name"] == ApplyPatchTool.name


@pytest.mark.parametrize(
    "move_to",
    [
        "source.txt",
        "./source.txt",
        pytest.param(
            "source-link.txt",
            marks=pytest.mark.skipif(os.name == "nt", reason="requires POSIX symlinks"),
        ),
    ],
)
def test_move_to_same_resolved_path_rejects_whole_patch(tmp_ws: Path, move_to: str):
    source = tmp_ws / "source.txt"
    source.write_text("before\n")
    if move_to == "source-link.txt":
        (tmp_ws / move_to).symlink_to("source.txt")
    patch = (
        "*** Begin Patch\n"
        "*** Add File: earlier.txt\n"
        "+queued\n"
        "*** Update File: source.txt\n"
        f"*** Move to: {move_to}\n"
        "@@\n"
        "-before\n"
        "+after\n"
        "*** End Patch"
    )

    obs = run_exec(tmp_ws, patch)

    assert obs.is_error
    assert "different paths" in obs.text
    assert source.read_text() == "before\n"
    assert not (tmp_ws / "earlier.txt").exists()
    if move_to == "source-link.txt":
        assert (tmp_ws / move_to).is_symlink()


def test_move_to_distinct_path_preserves_updated_content(tmp_ws: Path):
    source = tmp_ws / "source.txt"
    source.write_text("before\n")
    patch = (
        "*** Begin Patch\n"
        "*** Update File: source.txt\n"
        "*** Move to: nested/renamed.txt\n"
        "@@\n"
        "-before\n"
        "+after\n"
        "*** End Patch"
    )

    obs = run_exec(tmp_ws, patch)

    assert not obs.is_error
    assert not source.exists()
    assert (tmp_ws / "nested/renamed.txt").read_text() == "after\n"
