"""Tests for edit tool."""

from pathlib import Path

from openhands.tools.gemini.edit.definition import EditAction, EditTool
from openhands.tools.gemini.edit.impl import EditExecutor


def test_edit_basic_replacement(tmp_path):
    """Test basic find/replace."""
    # Create a test file
    test_file = tmp_path / "test.py"
    test_file.write_text("def foo():\n    return 'old'\n")

    executor = EditExecutor(workspace_root=str(tmp_path))
    action = EditAction(file_path="test.py", old_string="'old'", new_string="'new'")
    obs = executor(action)

    assert not obs.is_error
    assert not obs.is_new_file
    assert obs.replacements_made == 1
    assert test_file.read_text() == "def foo():\n    return 'new'\n"


def test_edit_multiple_replacements(tmp_path):
    """Test replacing multiple occurrences."""
    test_file = tmp_path / "test.txt"
    test_file.write_text("foo bar foo baz foo\n")

    executor = EditExecutor(workspace_root=str(tmp_path))
    action = EditAction(
        file_path="test.txt",
        old_string="foo",
        new_string="qux",
        expected_replacements=3,
    )
    obs = executor(action)

    assert not obs.is_error
    assert obs.replacements_made == 3
    assert test_file.read_text() == "qux bar qux baz qux\n"


def test_edit_mismatch_expected_count(tmp_path):
    """Test error when replacement count doesn't match expected."""
    test_file = tmp_path / "test.txt"
    test_file.write_text("foo bar foo\n")

    executor = EditExecutor(workspace_root=str(tmp_path))
    action = EditAction(
        file_path="test.txt",
        old_string="foo",
        new_string="qux",
        expected_replacements=1,
    )
    obs = executor(action)

    assert obs.is_error
    assert "expected 1" in obs.text.lower()
    assert "found 2" in obs.text.lower()


def test_edit_create_new_file(tmp_path):
    """Test creating a new file with empty old_string."""
    executor = EditExecutor(workspace_root=str(tmp_path))
    action = EditAction(
        file_path="new.py", old_string="", new_string="print('hello')\n"
    )
    obs = executor(action)

    assert not obs.is_error
    assert obs.is_new_file
    assert obs.replacements_made == 1

    # Verify file was created
    test_file = tmp_path / "new.py"
    assert test_file.exists()
    assert test_file.read_text() == "print('hello')\n"


def test_edit_create_existing_file_error(tmp_path):
    """Test error when trying to create file that already exists."""
    # Create existing file
    test_file = tmp_path / "existing.py"
    test_file.write_text("old content\n")

    executor = EditExecutor(workspace_root=str(tmp_path))
    action = EditAction(
        file_path="existing.py", old_string="", new_string="new content\n"
    )
    obs = executor(action)

    assert obs.is_error
    assert "already exists" in obs.text.lower()


def test_edit_string_not_found(tmp_path):
    """Test error when old_string is not found."""
    test_file = tmp_path / "test.txt"
    test_file.write_text("hello world\n")

    executor = EditExecutor(workspace_root=str(tmp_path))
    action = EditAction(
        file_path="test.txt", old_string="goodbye", new_string="farewell"
    )
    obs = executor(action)

    assert obs.is_error
    assert "could not find" in obs.text.lower()
    assert "0 occurrences" in obs.text.lower()


def test_edit_identical_strings(tmp_path):
    """Test error when old_string and new_string are the same."""
    test_file = tmp_path / "test.txt"
    test_file.write_text("hello world\n")

    executor = EditExecutor(workspace_root=str(tmp_path))
    action = EditAction(file_path="test.txt", old_string="hello", new_string="hello")
    obs = executor(action)

    assert obs.is_error
    assert "no changes" in obs.text.lower()
    assert "identical" in obs.text.lower()


def test_edit_file_not_found(tmp_path):
    """Test error when file doesn't exist."""
    executor = EditExecutor(workspace_root=str(tmp_path))
    action = EditAction(file_path="nonexistent.txt", old_string="old", new_string="new")
    obs = executor(action)

    assert obs.is_error
    assert "not found" in obs.text.lower()


def test_edit_multiline_replacement(tmp_path):
    """Test replacing multiline text."""
    test_file = tmp_path / "test.py"
    test_file.write_text("def foo():\n    print('old')\n    return 1\n")

    executor = EditExecutor(workspace_root=str(tmp_path))
    action = EditAction(
        file_path="test.py",
        old_string="    print('old')\n    return 1",
        new_string="    print('new')\n    return 2",
    )
    obs = executor(action)

    assert not obs.is_error
    assert obs.replacements_made == 1
    assert test_file.read_text() == "def foo():\n    print('new')\n    return 2\n"


def test_edit_preserves_crlf_line_endings(tmp_path):
    """Editing a CRLF file preserves CRLF line endings on every line (#7350)."""
    test_file = tmp_path / "script.bat"
    test_file.write_bytes(b"@echo off\r\nset A=1\r\necho %A%\r\n")

    executor = EditExecutor(workspace_root=str(tmp_path))
    obs = executor(
        EditAction(file_path="script.bat", old_string="set A=1", new_string="set A=2")
    )

    assert not obs.is_error
    assert obs.replacements_made == 1
    assert test_file.read_bytes() == b"@echo off\r\nset A=2\r\necho %A%\r\n"


def test_edit_multiline_lf_old_string_matches_crlf_and_preserves_crlf(tmp_path):
    """A multi-line old_string using \\n matches CRLF content and writes CRLF back."""
    test_file = tmp_path / "script.bat"
    test_file.write_bytes(b"@echo off\r\nset A=1\r\nset B=2\r\necho done\r\n")

    executor = EditExecutor(workspace_root=str(tmp_path))
    obs = executor(
        EditAction(
            file_path="script.bat",
            old_string="set A=1\nset B=2",
            new_string="set A=10\nset B=20",
        )
    )

    assert not obs.is_error
    assert obs.replacements_made == 1
    assert (
        test_file.read_bytes()
        == b"@echo off\r\nset A=10\r\nset B=20\r\necho done\r\n"
    )


def test_edit_preserves_lf_line_endings(tmp_path):
    """Editing an LF-only file keeps LF-only bytes."""
    test_file = tmp_path / "script.sh"
    test_file.write_bytes(b"#!/bin/sh\nA=1\necho $A\n")

    executor = EditExecutor(workspace_root=str(tmp_path))
    obs = executor(
        EditAction(file_path="script.sh", old_string="A=1", new_string="A=2")
    )

    assert not obs.is_error
    assert test_file.read_bytes() == b"#!/bin/sh\nA=2\necho $A\n"


def test_edit_crlf_failed_edit_leaves_bytes_untouched(tmp_path):
    """A failed edit on a CRLF file leaves its bytes completely untouched."""
    test_file = tmp_path / "script.bat"
    original = b"@echo off\r\nset A=1\r\necho %A%\r\n"
    test_file.write_bytes(original)

    executor = EditExecutor(workspace_root=str(tmp_path))
    obs = executor(
        EditAction(file_path="script.bat", old_string="missing", new_string="new")
    )

    assert obs.is_error
    assert test_file.read_bytes() == original


def test_edit_create_new_file_writes_content_as_is(tmp_path):
    """Creating a new file writes provided line endings verbatim without translation."""
    executor = EditExecutor(workspace_root=str(tmp_path))
    obs = executor(
        EditAction(
            file_path="new.bat",
            old_string="",
            new_string="@echo off\r\necho hi\r\n",
        )
    )

    assert not obs.is_error
    assert (tmp_path / "new.bat").read_bytes() == b"@echo off\r\necho hi\r\n"


def test_declared_resources_locks_on_file_path(fake_conv_state):
    """declared_resources returns a file-path key for per-file locking."""
    tool = EditTool.create(conv_state=fake_conv_state)[0]
    absolute_path = Path(fake_conv_state.workspace.working_dir) / "a" / "b.py"
    action = EditAction(file_path=str(absolute_path), old_string="x", new_string="y")
    resources = tool.declared_resources(action)
    assert resources.declared is True
    assert len(resources.keys) == 1
    assert resources.keys[0] == f"file:{absolute_path.resolve()}"


def test_declared_resources_different_files_different_keys(fake_conv_state):
    """Different file paths produce different resource keys."""
    tool = EditTool.create(conv_state=fake_conv_state)[0]
    a = tool.declared_resources(
        EditAction(file_path="/a.py", old_string="", new_string="x")
    )
    b = tool.declared_resources(
        EditAction(file_path="/b.py", old_string="", new_string="x")
    )
    assert a.keys != b.keys


def test_declared_resources_relative_path_resolves_against_workspace(fake_conv_state):
    """Relative paths must resolve against workspace_root, not process CWD."""
    tool = EditTool.create(conv_state=fake_conv_state)[0]
    workspace = fake_conv_state.workspace.working_dir
    resources = tool.declared_resources(
        EditAction(file_path="src/foo.py", old_string="", new_string="x")
    )
    assert resources.keys[0] == f"file:{(Path(workspace) / 'src' / 'foo.py').resolve()}"
