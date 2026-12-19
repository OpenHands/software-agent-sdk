"""Tests for GrepExecutor implementation.

These tests verify that grep behaves like OpenHands:
- Case-insensitive search (rg -i)
- Returns file paths only (rg -l)
- Sorted by modification time (--sortr=modified)
"""

import tempfile
import time
from pathlib import Path

import pytest

import openhands.tools.grep.impl as grep_impl
from openhands.tools.grep import GrepAction
from openhands.tools.grep.impl import GrepExecutor
from openhands.tools.utils import _check_grep_available, _check_ripgrep_available


def test_grep_executor_initialization():
    """Test that GrepExecutor initializes correctly."""
    with tempfile.TemporaryDirectory() as temp_dir:
        executor = GrepExecutor(working_dir=temp_dir)
        assert executor.working_dir == Path(temp_dir).resolve()


@pytest.mark.parametrize(
    ("ripgrep_available", "grep_available", "expected_backend"),
    [
        pytest.param(True, True, "ripgrep", id="prefers_ripgrep"),
        pytest.param(False, True, "grep", id="falls_back_to_system_grep"),
        pytest.param(False, False, "python", id="falls_back_to_python"),
    ],
)
def test_grep_executor_selects_search_backend(
    monkeypatch, ripgrep_available, grep_available, expected_backend
):
    monkeypatch.setattr(
        grep_impl, "_check_ripgrep_available", lambda: ripgrep_available
    )
    monkeypatch.setattr(grep_impl, "_check_grep_available", lambda: grep_available)

    with tempfile.TemporaryDirectory() as temp_dir:
        executor = GrepExecutor(working_dir=temp_dir)

    assert executor._search_backend == expected_backend


def test_grep_executor_basic_search():
    """Test basic content search - returns file paths."""
    with tempfile.TemporaryDirectory() as temp_dir:
        # Create test files
        (Path(temp_dir) / "app.py").write_text("print('hello')\nreturn 0")
        (Path(temp_dir) / "utils.py").write_text(
            "def helper():\n    print('Helper')\n    return True"
        )

        executor = GrepExecutor(working_dir=temp_dir)
        action = GrepAction(pattern="print")
        observation = executor(action)

        assert observation.is_error is False
        assert len(observation.matches) == 2  # Two files containing "print"
        assert observation.pattern == "print"
        assert observation.search_path == str(Path(temp_dir).resolve())

        # Check that matches are file paths
        for file_path in observation.matches:
            assert isinstance(file_path, str)
            assert file_path.endswith(".py")
            assert Path(file_path).exists()


def test_grep_executor_case_insensitive():
    """Test that search is case-insensitive."""
    with tempfile.TemporaryDirectory() as temp_dir:
        content = "Print('uppercase')\nprint('lowercase')\nPRINT('allcaps')"
        (Path(temp_dir) / "case_test.py").write_text(content)

        executor = GrepExecutor(working_dir=temp_dir)
        action = GrepAction(pattern="print")
        observation = executor(action)

        assert observation.is_error is False
        assert len(observation.matches) == 1  # File contains pattern (case-insensitive)
        assert "case_test.py" in observation.matches[0]


def test_grep_executor_include_filter():
    """Test include pattern filtering."""
    with tempfile.TemporaryDirectory() as temp_dir:
        (Path(temp_dir) / "test.py").write_text("print('test')")
        (Path(temp_dir) / "test.js").write_text("console.log('test')")
        (Path(temp_dir) / "readme.md").write_text("# Test")

        executor = GrepExecutor(working_dir=temp_dir)
        action = GrepAction(pattern="test", include="*.py")
        observation = executor(action)

        assert observation.is_error is False
        assert len(observation.matches) == 1
        assert observation.matches[0].endswith(".py")


@pytest.fixture(params=["ripgrep", "grep", "python"])
def grep_executor(monkeypatch, tmp_path, request):
    backend = request.param
    available = {
        "ripgrep": _check_ripgrep_available(),
        "grep": _check_grep_available(),
        "python": True,
    }
    if not available[backend]:
        pytest.skip(f"{backend} backend not available")
    monkeypatch.setattr(
        grep_impl, "_check_ripgrep_available", lambda: backend == "ripgrep"
    )
    monkeypatch.setattr(grep_impl, "_check_grep_available", lambda: backend == "grep")
    return GrepExecutor(working_dir=str(tmp_path))


def test_grep_executor_brace_include_filter(grep_executor, tmp_path):
    for name in ("a.ts", "b.tsx", "c.py"):
        (tmp_path / name).write_text("needle\n")

    observation = grep_executor(GrepAction(pattern="needle", include="*.{ts,tsx}"))

    assert {Path(match).name for match in observation.matches} == {"a.ts", "b.tsx"}


@pytest.mark.parametrize("backend", ["ripgrep", "grep", "python"])
@pytest.mark.parametrize(
    ("include", "expected"),
    [
        pytest.param("sub/*.ts", {"sub/a.ts"}, id="one_level"),
        pytest.param(
            "**/*.ts", {"root.ts", "sub/a.ts", "sub/deep/a.ts"}, id="any_depth"
        ),
        pytest.param("sub/**/*.ts", {"sub/a.ts", "sub/deep/a.ts"}, id="subtree"),
        pytest.param("*.ts", {"root.ts", "sub/a.ts", "sub/deep/a.ts"}, id="basename"),
        pytest.param("*/a.ts", {"sub/a.ts"}, id="single_directory"),
        pytest.param("sub/*.{ts,py}", {"sub/a.ts", "sub/b.py"}, id="brace_path"),
        pytest.param(
            "sub/**", {"sub/a.ts", "sub/b.py", "sub/deep/a.ts"}, id="trailing_globstar"
        ),
        pytest.param("x/**", set(), id="trailing_globstar_not_prefix_file"),
    ],
)
def test_grep_executor_path_include_filter(
    monkeypatch, tmp_path, backend, include, expected
):
    available = {
        "ripgrep": _check_ripgrep_available(),
        "grep": _check_grep_available(),
        "python": True,
    }
    if not available[backend]:
        pytest.skip(f"{backend} backend not available")
    monkeypatch.setattr(
        grep_impl, "_check_ripgrep_available", lambda: backend == "ripgrep"
    )
    monkeypatch.setattr(grep_impl, "_check_grep_available", lambda: backend == "grep")

    (tmp_path / "root.ts").write_text("needle\n")
    (tmp_path / "x").write_text("needle\n")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "a.ts").write_text("needle\n")
    (tmp_path / "sub" / "b.py").write_text("needle\n")
    (tmp_path / "sub" / "deep").mkdir()
    (tmp_path / "sub" / "deep" / "a.ts").write_text("needle\n")

    executor = GrepExecutor(working_dir=str(tmp_path))
    observation = executor(GrepAction(pattern="needle", include=include))

    assert {
        Path(match).relative_to(tmp_path).as_posix() for match in observation.matches
    } == expected


def test_grep_executor_custom_path():
    """Test search in custom directory."""
    with tempfile.TemporaryDirectory() as temp_dir:
        sub_dir = Path(temp_dir) / "subdir"
        sub_dir.mkdir()
        (sub_dir / "file.py").write_text("print('test')")
        (Path(temp_dir) / "other.py").write_text("print('test')")

        executor = GrepExecutor(working_dir=temp_dir)
        action = GrepAction(pattern="print", path=str(sub_dir))
        observation = executor(action)

        assert observation.is_error is False
        assert len(observation.matches) == 1
        assert observation.search_path == str(sub_dir.resolve())
        assert str(sub_dir.resolve()) in str(observation.matches[0])


def test_grep_executor_file_path(grep_executor, tmp_path):
    target = tmp_path / "step-3-2.txt"
    target.write_text("GIT PUSH origin main\n")
    (tmp_path / "other.txt").write_text("git fetch origin\n")

    observation = grep_executor(
        GrepAction(pattern="git (push|clone|fetch)|https://github", path=str(target))
    )

    assert observation.is_error is False
    assert observation.matches == [str(target.resolve())]
    assert observation.search_path == str(target.resolve())
    assert not observation.truncated


@pytest.mark.parametrize(
    ("pattern", "include", "matched"),
    [("needle", None, True), ("needle", "*.py", False), ("missing", None, False)],
)
def test_grep_executor_explicit_hidden_file(
    grep_executor, tmp_path, pattern, include, matched
):
    target = tmp_path / ".hidden.txt"
    target.write_text("needle\n")

    observation = grep_executor(
        GrepAction(pattern=pattern, path=str(target), include=include)
    )

    assert observation.is_error is False
    assert observation.matches == ([str(target.resolve())] if matched else [])
    if not matched:
        assert f"in file '{target.resolve()}'" in observation.text


def test_grep_executor_invalid_path():
    with tempfile.TemporaryDirectory() as temp_dir:
        executor = GrepExecutor(working_dir=temp_dir)
        action = GrepAction(pattern="test", path="/nonexistent/path")
        observation = executor(action)

        assert observation.is_error is True
        assert "not a valid file or directory" in observation.text


def test_grep_executor_no_matches():
    """Test when no files match the pattern."""
    with tempfile.TemporaryDirectory() as temp_dir:
        (Path(temp_dir) / "test.py").write_text("def main():\n    return 0")

        executor = GrepExecutor(working_dir=temp_dir)
        action = GrepAction(pattern="nonexistent")
        observation = executor(action)

        assert observation.is_error is False
        assert len(observation.matches) == 0


def test_grep_executor_hidden_files_excluded():
    """Test that hidden files are excluded."""
    with tempfile.TemporaryDirectory() as temp_dir:
        (Path(temp_dir) / "visible.py").write_text("test")
        (Path(temp_dir) / ".hidden.py").write_text("test")

        executor = GrepExecutor(working_dir=temp_dir)
        action = GrepAction(pattern="test")
        observation = executor(action)

        assert observation.is_error is False
        assert len(observation.matches) == 1
        assert ".hidden" not in observation.matches[0]


def test_grep_executor_include_filter_still_skips_hidden_directories():
    """Test that include globs do not recurse into hidden directories."""
    with tempfile.TemporaryDirectory() as temp_dir:
        visible = Path(temp_dir) / "visible.py"
        visible.write_text("test")
        hidden_dir = Path(temp_dir) / ".hidden"
        hidden_dir.mkdir()
        (hidden_dir / "secret.py").write_text("test")

        executor = GrepExecutor(working_dir=temp_dir)
        action = GrepAction(pattern="test", include="*.py")
        observation = executor._execute_with_python_search(action, Path(temp_dir))

        assert observation.is_error is False
        assert observation.matches == [str(visible.resolve())]


@pytest.mark.skipif(not _check_grep_available(), reason="grep not available")
def test_grep_executor_system_grep_matches_python_fallback_for_hidden_include():
    with tempfile.TemporaryDirectory() as temp_dir:
        visible = Path(temp_dir) / "visible.py"
        visible.write_text("test")
        hidden_file = Path(temp_dir) / ".env"
        hidden_file.write_text("test")
        hidden_dir = Path(temp_dir) / ".hidden"
        hidden_dir.mkdir()
        (hidden_dir / ".env").write_text("test")

        executor = GrepExecutor(working_dir=temp_dir)
        action = GrepAction(pattern="test", include=".env")

        grep_observation = executor._execute_with_system_grep(action, Path(temp_dir))
        python_observation = executor._execute_with_python_search(
            action,
            Path(temp_dir),
        )

        assert grep_observation.matches == python_observation.matches
        assert grep_observation.matches == [str(hidden_file.resolve())]


def test_grep_executor_sorting():
    """Test that files are sorted by modification time (newest first)."""
    with tempfile.TemporaryDirectory() as temp_dir:
        old_file = Path(temp_dir) / "old.py"
        new_file = Path(temp_dir) / "new.py"

        old_file.write_text("test")
        time.sleep(0.01)
        new_file.write_text("test")

        executor = GrepExecutor(working_dir=temp_dir)
        action = GrepAction(pattern="test")
        observation = executor(action)

        assert observation.is_error is False
        assert len(observation.matches) == 2
        # Newest file should be first
        assert "new.py" in observation.matches[0]
        assert "old.py" in observation.matches[1]


def test_grep_executor_truncation():
    """Test that results are truncated to 100 files."""
    with tempfile.TemporaryDirectory() as temp_dir:
        # Create 150 files
        for i in range(150):
            (Path(temp_dir) / f"file{i}.py").write_text("test")

        executor = GrepExecutor(working_dir=temp_dir)
        action = GrepAction(pattern="test")
        observation = executor(action)

        assert observation.is_error is False
        assert len(observation.matches) == 100
        assert observation.truncated is True


def test_grep_executor_invalid_regex():
    """Test handling of invalid regex patterns."""
    with tempfile.TemporaryDirectory() as temp_dir:
        executor = GrepExecutor(working_dir=temp_dir)
        action = GrepAction(pattern="[invalid")
        observation = executor(action)

        assert observation.is_error is True
        assert "Invalid regex pattern" in observation.text


@pytest.mark.skipif(not _check_ripgrep_available(), reason="ripgrep not available")
def test_pattern_starting_with_dash(grep_executor, tmp_path):
    (tmp_path / "flags.txt").write_text("run with -foo enabled\n")
    (tmp_path / "other.txt").write_text("nothing here\n")

    observation = grep_executor(GrepAction(pattern="-foo"))

    assert observation.is_error is False
    assert [Path(match).name for match in observation.matches] == ["flags.txt"]


@pytest.mark.skipif(not _check_ripgrep_available(), reason="ripgrep not available")
def test_ripgrep_pattern_cannot_inject_flags(tmp_path):
    (tmp_path / "a.txt").write_text("alpha\n")
    (tmp_path / "b.txt").write_text("beta\n")

    observation = GrepExecutor(working_dir=str(tmp_path))(GrepAction(pattern="--files"))

    assert observation.matches == []


@pytest.mark.skipif(not _check_ripgrep_available(), reason="ripgrep not available")
def test_ripgrep_regex_error_is_not_reported_as_no_match(tmp_path):
    # Python's re accepts look-ahead, so the pattern passes validation, but
    # ripgrep's default engine rejects it and exits with status 2.
    (tmp_path / "a.txt").write_text("foobar\n")

    observation = GrepExecutor(working_dir=str(tmp_path))(
        GrepAction(pattern="foo(?=bar)")
    )

    assert [Path(m).name for m in observation.matches] == ["a.txt"]


def test_grep_executor_concurrent():
    """Test that concurrent grep calls return correct results.

    All grep backends are stateless, so concurrent calls are inherently
    thread-safe.
    """
    import threading

    with tempfile.TemporaryDirectory() as temp_dir:
        dir_a = Path(temp_dir) / "dir_a"
        dir_a.mkdir()
        for i in range(5):
            (dir_a / f"alpha_{i}.py").write_text(f"hello_alpha {i}")

        dir_b = Path(temp_dir) / "dir_b"
        dir_b.mkdir()
        for i in range(5):
            (dir_b / f"beta_{i}.txt").write_text(f"hello_beta {i}")

        executor = GrepExecutor(working_dir=temp_dir)

        results: list[tuple[str, list[str]]] = []
        results_lock = threading.Lock()
        errors: list[Exception] = []

        def search_dir(name: str, path: str, pattern: str):
            try:
                action = GrepAction(pattern=pattern, path=path)
                obs = executor(action)
                with results_lock:
                    results.append((name, obs.matches))
            except Exception as e:
                errors.append(e)

        threads = []
        for _ in range(4):
            t_a = threading.Thread(
                target=search_dir, args=("a", str(dir_a), "hello_alpha")
            )
            t_b = threading.Thread(
                target=search_dir, args=("b", str(dir_b), "hello_beta")
            )
            threads.extend([t_a, t_b])

        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors, f"Concurrent grep calls raised errors: {errors}"
        assert len(results) == 8, f"Expected 8 results, got {len(results)}"
        results_a = [matches for name, matches in results if name == "a"]
        results_b = [matches for name, matches in results if name == "b"]
        assert len(results_a) == 4
        assert len(results_b) == 4
        assert all(len(matches) == 5 for matches in results_a)
        assert all(len(matches) == 5 for matches in results_b)
        assert all(
            all("alpha_" in Path(f).name for f in matches) for matches in results_a
        )
        assert all(
            all("beta_" in Path(f).name for f in matches) for matches in results_b
        )
