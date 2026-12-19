"""Tests for file_router.py endpoints."""

import asyncio
import io
import json
import os
import shutil
import stat
import subprocess
import tarfile
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote, unquote
from uuid import UUID, uuid4

import pytest
from fastapi import UploadFile
from fastapi.testclient import TestClient
from starlette.responses import FileResponse
from starlette.types import Message

from openhands.agent_server import file_router as file_router_module
from openhands.agent_server.api import create_app
from openhands.agent_server.config import Config
from openhands.agent_server.file_router import ARCHIVE_MANIFEST_NAME, _upload_file
from openhands.agent_server.server_context import server_context_of
from openhands.sdk.errors import OperationFailed
from openhands.sdk.utils.pydantic_secrets import REDACTED_SECRET_VALUE
from tests.agent_server.conftest import client_context, update_test_context


@pytest.fixture
def client():
    """Create a test client for the FastAPI app without authentication."""
    config = Config(session_api_keys=[])  # Disable authentication
    return TestClient(create_app(config), raise_server_exceptions=False)


@pytest.fixture
def temp_file(tmp_path):
    """Create a temporary file for download tests."""
    test_file = tmp_path / "test_download.txt"
    test_file.write_text("test file content")
    return test_file


# =============================================================================
# Upload Tests - Query Parameter (Preferred Method)
# =============================================================================


def test_upload_file_query_param_success(client, tmp_path):
    """Test successful file upload with query parameter."""
    target_path = tmp_path / "uploaded_file.txt"
    file_content = b"test content for upload"

    response = client.post(
        "/api/file/upload",
        params={"path": str(target_path)},
        files={"file": ("test.txt", io.BytesIO(file_content), "text/plain")},
    )

    assert response.status_code == 200
    assert response.json() == {"success": True, "file_size": len(file_content)}
    assert target_path.exists()
    assert target_path.read_bytes() == file_content


def test_upload_file_query_param_creates_parent_dirs(client, tmp_path):
    """Test that upload creates parent directories if they don't exist."""
    target_path = tmp_path / "nested" / "dirs" / "file.txt"
    file_content = b"nested file content"

    response = client.post(
        "/api/file/upload",
        params={"path": str(target_path)},
        files={"file": ("test.txt", io.BytesIO(file_content), "text/plain")},
    )

    assert response.status_code == 200
    assert target_path.exists()
    assert target_path.read_bytes() == file_content


def test_upload_file_query_param_relative_path_fails(client):
    """Test that upload with relative path returns 400."""
    response = client.post(
        "/api/file/upload",
        params={"path": "relative/path/file.txt"},
        files={"file": ("test.txt", io.BytesIO(b"content"), "text/plain")},
    )

    assert response.status_code == 400
    assert "must be absolute" in response.json()["detail"]


@pytest.mark.parametrize(
    ("relative_target", "detail"),
    [
        ("is-a-dir", "Path is a directory"),
        ("a-file.txt/child.txt", "A parent of the path is not a directory"),
        ("a-file.txt/nested/child.txt", "A parent of the path is not a directory"),
    ],
)
def test_upload_onto_directory_or_under_file_is_400(
    client, tmp_path, relative_target, detail
):
    """Uploading onto a directory, or below a file, is the caller's path error."""
    (tmp_path / "is-a-dir").mkdir()
    (tmp_path / "a-file.txt").write_bytes(b"keep me")

    response = client.post(
        "/api/file/upload",
        params={"path": str(tmp_path / relative_target)},
        files={"file": ("test.txt", io.BytesIO(b"content"), "text/plain")},
    )

    assert response.status_code == 400
    assert response.json()["detail"] == detail
    assert (tmp_path / "is-a-dir").is_dir()
    assert (tmp_path / "a-file.txt").read_bytes() == b"keep me"


def test_upload_file_query_param_missing_path(client):
    """Test that upload without path parameter returns 422."""
    response = client.post(
        "/api/file/upload",
        files={"file": ("test.txt", io.BytesIO(b"content"), "text/plain")},
    )

    assert response.status_code == 422


def test_upload_file_query_param_missing_file(client, tmp_path):
    """Test that upload without file returns 422."""
    target_path = tmp_path / "missing_file.txt"

    response = client.post(
        "/api/file/upload",
        params={"path": str(target_path)},
    )

    assert response.status_code == 422


# =============================================================================
# Download Tests - Query Parameter (Preferred Method)
# =============================================================================


def test_download_file_query_param_success(client, temp_file):
    """Test successful file download with query parameter."""
    response = client.get(
        "/api/file/download",
        params={"path": str(temp_file)},
    )

    assert response.status_code == 200
    assert response.content == b"test file content"
    assert response.headers["content-type"] == "application/octet-stream"


def test_download_file_query_param_not_found(client, tmp_path):
    """Test download returns 404 when file doesn't exist."""
    nonexistent_path = tmp_path / "nonexistent.txt"

    response = client.get(
        "/api/file/download",
        params={"path": str(nonexistent_path)},
    )

    assert response.status_code == 404
    assert "not found" in response.json()["detail"].lower()


def test_download_file_query_param_relative_path_fails(client):
    """Test that download with relative path returns 400."""
    response = client.get(
        "/api/file/download",
        params={"path": "relative/path/file.txt"},
    )

    assert response.status_code == 400
    assert "must be absolute" in response.json()["detail"]


def test_download_file_query_param_directory_fails(client, tmp_path):
    """Test that download of directory returns 400."""
    response = client.get(
        "/api/file/download",
        params={"path": str(tmp_path)},
    )

    assert response.status_code == 400
    assert "not a file" in response.json()["detail"]


def test_download_file_query_param_missing_path(client):
    """Test that download without path parameter returns 422."""
    response = client.get("/api/file/download")

    assert response.status_code == 422


# =============================================================================
# Create Directory Tests - POST /api/file/create_directory
# =============================================================================


def test_create_directory_success(client, tmp_path):
    """Test successful directory creation."""
    target_path = tmp_path / "new_directory"

    response = client.post(
        "/api/file/create_directory",
        params={"path": str(target_path)},
    )

    assert response.status_code == 200
    assert response.json() == {"success": True}
    assert target_path.is_dir()


def test_create_directory_creates_missing_parents(client, tmp_path):
    """Test that intermediate directories are created."""
    target_path = tmp_path / "parent" / "child" / "grandchild"

    response = client.post(
        "/api/file/create_directory",
        params={"path": str(target_path)},
    )

    assert response.status_code == 200
    assert target_path.is_dir()


def test_create_directory_existing_directory_succeeds(client, tmp_path):
    """Test that creating an existing directory is idempotent."""
    target_path = tmp_path / "already_here"
    target_path.mkdir()
    (target_path / "keep.txt").write_text("untouched")

    response = client.post(
        "/api/file/create_directory",
        params={"path": str(target_path)},
    )

    assert response.status_code == 200
    assert response.json() == {"success": True}
    assert (target_path / "keep.txt").read_text() == "untouched"


def test_create_directory_relative_path_fails(client):
    """Test that creating with a relative path returns 400."""
    response = client.post(
        "/api/file/create_directory",
        params={"path": "relative/path/dir"},
    )

    assert response.status_code == 400
    assert "must be absolute" in response.json()["detail"]


def test_create_directory_existing_file_fails(client, tmp_path):
    """Test that creating over an existing file returns 400, not 500."""
    target_path = tmp_path / "a_file.txt"
    target_path.write_text("do not clobber me")

    response = client.post(
        "/api/file/create_directory",
        params={"path": str(target_path)},
    )

    assert response.status_code == 400
    assert "not a directory" in response.json()["detail"].lower()
    assert target_path.read_text() == "do not clobber me"


@pytest.mark.skipif(
    getattr(os, "geteuid", lambda: -1)() == 0,
    reason="root bypasses directory write permissions",
)
def test_create_directory_permission_denied(client, tmp_path):
    """Test that an unwritable parent returns 403."""
    parent = tmp_path / "readonly"
    parent.mkdir()
    parent.chmod(0o500)
    try:
        response = client.post(
            "/api/file/create_directory",
            params={"path": str(parent / "child")},
        )

        assert response.status_code == 403
        assert "permission denied" in response.json()["detail"].lower()
    finally:
        parent.chmod(0o700)


def test_create_directory_missing_path(client):
    """Test that creating without a path parameter returns 422."""
    response = client.post("/api/file/create_directory")

    assert response.status_code == 422


# =============================================================================
# Edge Case Tests
# =============================================================================


def test_upload_large_file_chunked(client, tmp_path):
    """Test that large files are uploaded correctly (chunked reading)."""
    target_path = tmp_path / "large_file.bin"
    # Create a file larger than the 8KB chunk size
    large_content = b"x" * (8192 * 3 + 100)  # About 24.5KB

    response = client.post(
        "/api/file/upload",
        params={"path": str(target_path)},
        files={
            "file": ("large.bin", io.BytesIO(large_content), "application/octet-stream")
        },
    )

    assert response.status_code == 200
    assert response.json()["file_size"] == len(large_content)
    assert target_path.exists()
    assert target_path.read_bytes() == large_content


@pytest.mark.parametrize("has_chown", [True, False])
def test_upload_overwrites_existing_file(client, tmp_path, monkeypatch, has_chown):
    """Test that uploading to existing path overwrites the file."""
    target_path = tmp_path / "existing.txt"
    target_path.write_text("original content")
    if not has_chown:
        monkeypatch.delattr(os, "chown", raising=False)

    new_content = b"new content"
    response = client.post(
        "/api/file/upload",
        params={"path": str(target_path)},
        files={"file": ("test.txt", io.BytesIO(new_content), "text/plain")},
    )

    assert response.status_code == 200
    assert response.json()["file_size"] == len(new_content)
    assert target_path.read_bytes() == new_content


def test_upload_overwrites_long_filename(client, tmp_path):
    target = tmp_path / ("x" * 220)
    target.write_bytes(b"old")
    response = client.post(
        "/api/file/upload",
        params={"path": str(target)},
        files={"file": ("file.txt", b"updated")},
    )
    assert response.status_code == 200
    assert target.read_bytes() == b"updated"
    assert list(tmp_path.iterdir()) == [target]


async def test_private_upload_stays_private_during_write(tmp_path, monkeypatch):
    target_path = tmp_path / "private.txt"
    target_path.write_bytes(b"original")
    target_path.chmod(0o600)
    upload = UploadFile(file=io.BytesIO(b"private content"), filename="private.txt")
    original_read = upload.read

    async def inspect_read(size: int = -1) -> bytes:
        temporary = list(tmp_path.glob(".*.tmp"))
        assert len(temporary) == 1
        assert stat.S_IMODE(temporary[0].stat().st_mode) == 0o600
        return await original_read(size)

    monkeypatch.setattr(upload, "read", inspect_read)
    result = await _upload_file(str(target_path), upload)

    assert result.file_size == len(b"private content")
    assert target_path.read_bytes() == b"private content"
    assert stat.S_IMODE(target_path.stat().st_mode) == 0o600


class _FailingUpload:
    """An upload whose stream fails after the first chunk, like a full disk."""

    filename = "big.bin"

    def __init__(self):
        self._chunks = [b"x" * 8192]

    async def read(self, size: int = -1) -> bytes:
        if self._chunks:
            return self._chunks.pop()
        raise OSError(27, "File too large")


async def test_failed_overwrite_keeps_previous_file(tmp_path):
    """A failed overwrite leaves the previous file intact and no temp file behind."""
    target_path = tmp_path / "existing.txt"
    target_path.write_bytes(b"original content")

    with pytest.raises(OperationFailed, match="File too large"):
        await _upload_file(str(target_path), _FailingUpload())  # pyright: ignore[reportArgumentType]

    assert target_path.read_bytes() == b"original content"
    assert os.listdir(tmp_path) == ["existing.txt"]


async def test_cancelled_overwrite_keeps_previous_file(tmp_path):
    target_path = tmp_path / "existing.txt"
    target_path.write_bytes(b"original content")
    reading = asyncio.Event()
    upload = UploadFile(file=io.BytesIO(b"partial"), filename="existing.txt")
    original_read = upload.read

    async def read(size: int = -1) -> bytes:
        chunk = await original_read(size)
        if chunk:
            return chunk
        reading.set()
        await asyncio.Event().wait()
        return b""

    upload.read = read
    task = asyncio.create_task(_upload_file(str(target_path), upload))
    await asyncio.wait_for(reading.wait(), timeout=5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert target_path.read_bytes() == b"original content"
    assert os.listdir(tmp_path) == ["existing.txt"]


def test_upload_overwrite_keeps_file_mode(client, tmp_path):
    """Overwriting a file keeps its permissions."""
    target_path = tmp_path / "script.sh"
    target_path.write_text("echo old")
    target_path.chmod(0o750)

    response = client.post(
        "/api/file/upload",
        params={"path": str(target_path)},
        files={"file": ("script.sh", io.BytesIO(b"echo new"), "text/plain")},
    )

    assert response.status_code == 200
    assert target_path.read_bytes() == b"echo new"
    assert stat.S_IMODE(target_path.stat().st_mode) == 0o750


@pytest.mark.skipif(
    getattr(os, "geteuid", lambda: -1)() == 0,
    reason="root can write read-only files",
)
def test_upload_does_not_overwrite_read_only_file(client, tmp_path):
    """A read-only file is refused, as writing it in place was."""
    target_path = tmp_path / "locked.txt"
    target_path.write_text("keep me")
    target_path.chmod(0o444)

    response = client.post(
        "/api/file/upload",
        params={"path": str(target_path)},
        files={"file": ("locked.txt", io.BytesIO(b"new"), "text/plain")},
    )

    assert response.status_code == 500
    assert target_path.read_text() == "keep me"
    assert os.listdir(tmp_path) == ["locked.txt"]


def test_upload_through_symlink_replaces_link_target(client, tmp_path):
    """Uploading to a symlink writes the file it points to, as before."""
    real = tmp_path / "real.txt"
    real.write_text("old")
    link = tmp_path / "link.txt"
    link.symlink_to(real)

    response = client.post(
        "/api/file/upload",
        params={"path": str(link)},
        files={"file": ("link.txt", io.BytesIO(b"new"), "text/plain")},
    )

    assert response.status_code == 200
    assert link.is_symlink()
    assert real.read_bytes() == b"new"


def test_download_preserves_filename(client, tmp_path):
    """Test that download response includes correct filename."""
    test_file = tmp_path / "my_document.pdf"
    test_file.write_bytes(b"pdf content")

    response = client.get(
        "/api/file/download",
        params={"path": str(test_file)},
    )

    assert response.status_code == 200
    assert "my_document.pdf" in response.headers.get("content-disposition", "")


def test_upload_file_with_special_characters_in_path(client, tmp_path):
    """Test upload with special characters in path (via query param)."""
    target_path = tmp_path / "file with spaces.txt"
    file_content = b"content with special path"

    response = client.post(
        "/api/file/upload",
        params={"path": str(target_path)},
        files={"file": ("test.txt", io.BytesIO(file_content), "text/plain")},
    )

    assert response.status_code == 200
    assert target_path.exists()
    assert target_path.read_bytes() == file_content


def _use_conversations_path(client, conversations_path: Path) -> None:
    """Point the app's request-time config at ``conversations_path``.

    Trajectory downloads resolve the conversations directory from the
    config of the server context — the same config ``POST /api/init``
    replaces on a deferred-init server.
    """
    update_test_context(
        client.app,
        config=Config(session_api_keys=[], conversations_path=conversations_path),
    )


def test_download_trajectory_uses_python_zipfile(client, monkeypatch, tmp_path):
    """Trajectory downloads should not depend on an OS-level zip command."""
    conversations_path = tmp_path / "conversations"
    conversation_id = uuid4()
    conversation_dir = conversations_path / conversation_id.hex
    nested_dir = conversation_dir / "nested"
    nested_dir.mkdir(parents=True)
    (conversation_dir / "meta.json").write_text("{}")
    (nested_dir / "event.json").write_text('{"id": "event-1"}')

    _use_conversations_path(client, conversations_path)

    async def fail_if_shell_zip_is_used(*_args, **_kwargs):
        raise AssertionError("download_trajectory must not shell out to zip")

    monkeypatch.setattr(
        file_router_module,
        "bash_event_service",
        SimpleNamespace(start_bash_command=fail_if_shell_zip_is_used),
        raising=False,
    )

    response = client.get(f"/api/file/download-trajectory/{conversation_id}")

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/octet-stream"
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.read(f"{conversation_id.hex}/meta.json") == b"{}"
        assert archive.read(f"{conversation_id.hex}/nested/event.json") == (
            b'{"id": "event-1"}'
        )

    assert not (conversations_path / f"{conversation_id.hex}.zip").exists()


def test_download_trajectory_omits_acp_credential_dir(client, monkeypatch, tmp_path):
    conversations_path = tmp_path / "conversations"
    conversation_id = uuid4()
    conversation_dir = conversations_path / conversation_id.hex
    acp_dir = conversation_dir / "acp" / "codex"
    acp_dir.mkdir(parents=True)
    (conversation_dir / "meta.json").write_text("{}")
    (conversation_dir / "acp_notes.json").write_text("{}")
    (acp_dir / "auth.json").write_text('{"refresh_token": "rt-secret-123"}')

    _use_conversations_path(client, conversations_path)

    response = client.get(f"/api/file/download-trajectory/{conversation_id}")
    assert response.status_code == 200

    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        names = archive.namelist()
        blob = b"\n".join(archive.read(n) for n in names if not n.endswith("/"))

    assert f"{conversation_id.hex}/meta.json" in names
    assert f"{conversation_id.hex}/acp_notes.json" in names
    assert not any("/acp/" in n or n.endswith("/acp") for n in names)
    assert b"rt-secret-123" not in blob


def test_download_trajectory_redacts_llm_and_condenser_secrets(
    client, monkeypatch, tmp_path
):
    """A downloaded trajectory must never carry LLM/condenser API keys.

    Covers both plaintext keys (no ``OH_SECRET_KEY`` configured) and encrypted
    Fernet blobs (cipher configured) — neither belongs in a shareable archive.
    """
    conversations_path = tmp_path / "conversations"
    conversation_id = uuid4()
    conversation_dir = conversations_path / conversation_id.hex
    events_dir = conversation_dir / "events"
    events_dir.mkdir(parents=True)

    plaintext_key = "sk-plaintext-main-0123456789"
    condenser_key = "sk-plaintext-condenser-987654321"
    encrypted_blob = "gAAAAABencrypted_condenser_blob_value"
    encrypted_custom_secret = "gAAAAABencrypted_custom_registry_secret"

    # meta.json: plaintext main key + encrypted condenser key
    meta = {
        "id": conversation_id.hex,
        "agent": {
            "llm": {"model": "gpt-4o", "api_key": plaintext_key},
            "condenser": {"llm": {"model": "gpt-4o-mini", "api_key": encrypted_blob}},
        },
    }
    (conversation_dir / "meta.json").write_text(json.dumps(meta))

    # base_state.json mirrors the agent config with a plaintext condenser key,
    # plus a cipher-encrypted custom secret whose field name ("value") is not
    # in the LLM secret-field list.
    base_state = {
        "agent": {
            "llm": {"model": "gpt-4o", "api_key": plaintext_key},
            "condenser": {"llm": {"model": "gpt-4o-mini", "api_key": condenser_key}},
        },
        "secret_registry": {
            "secret_sources": {
                "MY_TOKEN": {"kind": "StaticSecret", "value": encrypted_custom_secret}
            }
        },
    }
    (conversation_dir / "base_state.json").write_text(json.dumps(base_state))

    # A full_state event (JSONL) embedding the whole agent, plaintext keys
    event = {
        "kind": "ConversationStateUpdateEvent",
        "key": "full_state",
        "value": {
            "agent": {
                "llm": {"model": "gpt-4o", "api_key": plaintext_key},
                "condenser": {
                    "llm": {"model": "gpt-4o-mini", "api_key": condenser_key}
                },
            }
        },
    }
    (events_dir / "event-00000.json").write_text(json.dumps(event))

    _use_conversations_path(client, conversations_path)

    response = client.get(f"/api/file/download-trajectory/{conversation_id}")
    assert response.status_code == 200

    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        blob = b"\n".join(archive.read(name) for name in archive.namelist())

    # No secret material of any kind survives into the archive.
    for secret in (
        plaintext_key,
        condenser_key,
        encrypted_blob,
        encrypted_custom_secret,
    ):
        assert secret.encode() not in blob

    # The redaction marker is present where keys used to be, and non-secret
    # content (model names) is preserved.
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        meta_out = json.loads(archive.read(f"{conversation_id.hex}/meta.json"))
    assert meta_out["agent"]["llm"]["api_key"] == "**********"
    assert meta_out["agent"]["condenser"]["llm"]["api_key"] == "**********"
    assert meta_out["agent"]["llm"]["model"] == "gpt-4o"


def _trajectory_dir(client, tmp_path):
    """Create a conversation directory served by download-trajectory."""
    conversations_path = tmp_path / "conversations"
    conversation_id = uuid4()
    conversation_dir = conversations_path / conversation_id.hex
    (conversation_dir / "events").mkdir(parents=True)
    (conversation_dir / "base_state.json").write_text('{"v": 1}')
    (conversation_dir / "events" / "event-00000.json").write_text('{"id": "e0"}')
    _use_conversations_path(client, conversations_path)
    return conversation_id, conversation_dir


def _mutate_after_listing(monkeypatch, directory: Path, mutate) -> None:
    """Run ``mutate`` right after ``directory.rglob`` lists its entries.

    Reproduces a concurrent writer changing the directory between the
    listing and the reads of the entries it returned.
    """
    original_rglob = Path.rglob

    def rglob(self, pattern, *args, **kwargs):
        entries = list(original_rglob(self, pattern, *args, **kwargs))
        if self == directory:
            mutate()
        return iter(entries)

    monkeypatch.setattr(Path, "rglob", rglob)


def test_download_trajectory_redacts_json_and_jsonl_files_only(
    client, monkeypatch, tmp_path
):
    """``.json`` and ``.jsonl`` files, in any letter case, are redacted.

    Other files are archived byte for byte, even when they hold JSON.
    """
    conversation_id, conversation_dir = _trajectory_dir(client, tmp_path)
    line = json.dumps({"llm": {"api_key": "sk-plaintext-main-0123456789"}})
    jsonl_names = ("events.jsonl", "MORE.JSONL")
    for name in jsonl_names:
        (conversation_dir / name).write_text(f"{line}\n{line}\n")
    (conversation_dir / "STATE.JSON").write_text(line)
    (conversation_dir / "notes.txt").write_text(line)

    response = client.get(f"/api/file/download-trajectory/{conversation_id}")

    assert response.status_code == 200
    root = conversation_id.hex
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        jsonl = {
            name: archive.read(f"{root}/{name}").decode().splitlines()
            for name in jsonl_names
        }
        state = json.loads(archive.read(f"{root}/STATE.JSON"))
        notes = archive.read(f"{root}/notes.txt")
    for rows in jsonl.values():
        assert [json.loads(row)["llm"]["api_key"] for row in rows] == [
            REDACTED_SECRET_VALUE,
            REDACTED_SECRET_VALUE,
        ]
    assert state["llm"]["api_key"] == REDACTED_SECRET_VALUE
    assert notes == line.encode()


def test_download_trajectory_survives_state_save_during_zip(
    client, monkeypatch, tmp_path
):
    """An atomic base-state save that lands mid-zip must not cause a 500."""
    conversation_id, conversation_dir = _trajectory_dir(client, tmp_path)
    temp_file = conversation_dir / ".base_state.json.4867ztqe.tmp"
    temp_file.write_text('{"v": 2}')

    _mutate_after_listing(
        monkeypatch,
        conversation_dir,
        lambda: os.replace(temp_file, conversation_dir / "base_state.json"),
    )

    response = client.get(f"/api/file/download-trajectory/{conversation_id}")

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.read(f"{conversation_id.hex}/base_state.json") == b'{"v": 2}'
        assert f"{conversation_id.hex}/.base_state.json.4867ztqe.tmp" not in (
            archive.namelist()
        )


def test_download_trajectory_skips_entries_removed_while_zipping(
    client, monkeypatch, tmp_path
):
    """Files and directories removed after listing are left out, not a 500."""
    conversation_id, conversation_dir = _trajectory_dir(client, tmp_path)
    (conversation_dir / "gone.txt").write_text("gone")
    (conversation_dir / "gone_dir").mkdir()
    (conversation_dir / "gone_dir" / "inner.json").write_text("{}")

    def remove_entries():
        (conversation_dir / "gone.txt").unlink()
        shutil.rmtree(conversation_dir / "gone_dir")

    _mutate_after_listing(monkeypatch, conversation_dir, remove_entries)

    response = client.get(f"/api/file/download-trajectory/{conversation_id}")

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        names = archive.namelist()
    root = conversation_id.hex
    assert f"{root}/base_state.json" in names
    assert f"{root}/events/event-00000.json" in names
    assert not [name for name in names if "gone" in name]


def test_download_trajectory_omits_tmp_files(client, monkeypatch, tmp_path):
    """Files still being written (``*.tmp``) are not archived.

    That covers ``atomic_write_text`` temp files and the conversation lease's
    ``owner_lease.tmp``. They may be half-written, and their names do not end
    in ``.json``, so they would also bypass secret redaction.
    """
    conversation_id, conversation_dir = _trajectory_dir(client, tmp_path)
    secret = "sk-in-progress-save-0123456789"
    (conversation_dir / ".base_state.json.4867ztqe.tmp").write_text(
        '{"agent": {"llm": {"api_key": "' + secret + '"'
    )
    events_dir = conversation_dir / "events"
    (events_dir / ".event-00001-abc.json.k2_9xq0z.tmp").write_text("{")
    (conversation_dir / "owner_lease.tmp").write_text('{"owner_instance_id": "')

    response = client.get(f"/api/file/download-trajectory/{conversation_id}")

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        names = archive.namelist()
        blob = b"\n".join(archive.read(name) for name in names)
    root = conversation_id.hex
    assert sorted(names) == [
        f"{root}/",
        f"{root}/base_state.json",
        f"{root}/events/",
        f"{root}/events/event-00000.json",
    ]
    assert secret.encode() not in blob


def test_download_trajectory_keeps_dotfiles_that_are_not_tmp_files(
    client, monkeypatch, tmp_path
):
    """Only ``*.tmp`` files are left out; other dotfiles are archived."""
    conversation_id, conversation_dir = _trajectory_dir(client, tmp_path)
    kept = [".env.template", ".cache.metadata", "events/.eventlog-len-1.marker"]
    for name in kept:
        (conversation_dir / name).write_text(name)

    response = client.get(f"/api/file/download-trajectory/{conversation_id}")

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        for name in kept:
            assert archive.read(f"{conversation_id.hex}/{name}") == name.encode()


def test_download_trajectory_archives_the_json_bytes_it_checked_for_secrets(
    client, monkeypatch, tmp_path
):
    """A save that lands after a JSON file is read cannot slip in a secret.

    ``base_state.json`` holds no secret when it is read and is replaced right
    afterwards by a version holding a Fernet token. The archive must contain
    the content that was read, not the newer file.
    """
    conversation_id, conversation_dir = _trajectory_dir(client, tmp_path)
    base_state = conversation_dir / "base_state.json"
    first_save = b'{"secret_registry": {"secret_sources": {}}}'
    base_state.write_bytes(first_save)
    token = "gAAAAABnewly-saved-fernet-token"
    replaced = False

    def replace_after_first_read(read):
        def read_then_save(self, *args, **kwargs):
            nonlocal replaced
            content = read(self, *args, **kwargs)
            if self == base_state and not replaced:
                replaced = True
                newer = conversation_dir / ".base_state.json.newsave0.tmp"
                newer.write_text(
                    '{"secret_registry": {"secret_sources": '
                    '{"GITHUB_TOKEN": "' + token + '"}}}'
                )
                os.replace(newer, base_state)
            return content

        return read_then_save

    # Hook both read methods so the test does not depend on which one is used.
    monkeypatch.setattr(Path, "read_bytes", replace_after_first_read(Path.read_bytes))
    monkeypatch.setattr(Path, "read_text", replace_after_first_read(Path.read_text))

    response = client.get(f"/api/file/download-trajectory/{conversation_id}")

    assert response.status_code == 200
    assert replaced
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        archived = archive.read(f"{conversation_id.hex}/base_state.json")
        blob = b"\n".join(archive.read(name) for name in archive.namelist())
    assert archived == first_save
    assert token.encode() not in blob


def test_download_trajectory_resolves_dir_from_request_config(
    client, monkeypatch, tmp_path
):
    """The served directory comes from the server context's config.

    ``POST /api/init`` on a deferred-init server replaces that context; the
    config the app was created with must not decide where the route looks.
    """
    request_path = tmp_path / "request-conversations"
    conversation_id = uuid4()
    conversation_dir = request_path / conversation_id.hex
    (conversation_dir / "events").mkdir(parents=True)
    (conversation_dir / "meta.json").write_text("{}")
    (conversation_dir / "events" / "event-00000.json").write_text('{"id": "e0"}')

    _use_conversations_path(client, request_path)

    response = client.get(f"/api/file/download-trajectory/{conversation_id}")

    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.read(f"{conversation_id.hex}/meta.json") == b"{}"


def test_deferred_init_trajectory_downloads_follow_init_conversations_path(tmp_path):
    """Both trajectory routes work after ``/api/init`` moves storage.

    Regression test for a deferred-init (warm-pool) server: ``/api/init``
    installs the per-user ``conversations_path`` in the server context, so
    both the flat and the conversation-scoped download route must serve the
    conversation from that directory instead of the launch-time default.
    """
    boot_conversations = tmp_path / "boot-conversations"
    user_conversations = tmp_path / "user" / "conversations"
    app = create_app(
        Config(
            deferred_init=True,
            conversations_path=boot_conversations,
            bash_events_dir=tmp_path / "boot-bash-events",
        )
    )
    headers = {"X-Session-API-Key": "init-key"}
    with TestClient(app) as client:
        response = client.post(
            "/api/init",
            json={
                "session_api_keys": ["init-key"],
                "conversations_path": str(user_conversations),
                "bash_events_dir": str(tmp_path / "user" / "bash_events"),
            },
        )
        assert response.status_code == 200, response.text

        response = client.post(
            "/api/conversations",
            headers=headers,
            json={
                "workspace": {"working_dir": str(tmp_path / "workspace")},
                "agent": {
                    "kind": "Agent",
                    "llm": {"model": "openai/test", "usage_id": "test"},
                },
            },
        )
        assert response.status_code == 201, response.text
        conversation_id = UUID(response.json()["id"])
        assert (user_conversations / conversation_id.hex).is_dir()
        assert not (boot_conversations / conversation_id.hex).exists()

        flat = client.get(
            f"/api/file/download-trajectory/{conversation_id}", headers=headers
        )
        scoped = client.get(
            f"/api/conversations/{conversation_id}/file/download-trajectory/"
            f"{conversation_id}",
            headers=headers,
        )

        assert flat.status_code == 200, flat.text
        assert scoped.status_code == 200, scoped.text

        root = conversation_id.hex
        with zipfile.ZipFile(io.BytesIO(flat.content)) as archive:
            flat_names = set(archive.namelist())
        with zipfile.ZipFile(io.BytesIO(scoped.content)) as archive:
            scoped_names = set(archive.namelist())
        assert flat_names == scoped_names
        assert f"{root}/meta.json" in flat_names
        assert f"{root}/base_state.json" in flat_names

        # No conversation directory under the resolved config → 404 on
        # both routes. Rebinding the config stands in for a conversation
        # whose storage moved away from the initialized path.
        update_test_context(
            app,
            config=server_context_of(app).config.model_copy(
                update={"conversations_path": tmp_path / "elsewhere"}
            ),
        )
        for url in (
            f"/api/file/download-trajectory/{conversation_id}",
            f"/api/conversations/{conversation_id}/file/download-trajectory/"
            f"{conversation_id}",
        ):
            missing = client.get(url, headers=headers)
            assert missing.status_code == 404, missing.text
            assert missing.json()["detail"] == "Conversation not found"

        # Repeated downloads leave no zip residue behind.
        assert list(user_conversations.glob("*.zip")) == []


async def _stream_trajectory(
    response: FileResponse, error: BaseException | None = None
) -> bytes:
    chunks: list[bytes] = []

    async def receive() -> Message:
        return {"type": "http.request", "body": b""}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.body":
            if error is not None:
                raise error
            chunks.append(message["body"])

    await response(
        {"type": "http", "method": "GET", "headers": [], "path": "/"},
        receive,
        send,
    )
    return b"".join(chunks)


async def test_download_trajectory_repeat_survives_previous_cleanup(
    client, monkeypatch, tmp_path
):
    """A download's cleanup must not delete the zip a later download built.

    On a keep-alive connection uvicorn starts the next request once the first
    body is sent, before the first response's background cleanup runs.
    """
    conversation_id, conversation_dir = _trajectory_dir(client, tmp_path)
    conversations_path = conversation_dir.parent

    first = await file_router_module.download_trajectory(
        conversation_id, client_context(client).config
    )
    second = await file_router_module.download_trajectory(
        conversation_id, client_context(client).config
    )
    await _stream_trajectory(first)

    with zipfile.ZipFile(second.path) as archive:
        assert f"{conversation_id.hex}/base_state.json" in archive.namelist()
    await _stream_trajectory(second)
    assert list(conversations_path.glob("*.zip")) == []


async def test_download_trajectory_concurrent_downloads_use_own_files(
    client, monkeypatch, tmp_path
):
    """Concurrent downloads each get their own complete zip, all cleaned up."""
    conversation_id, conversation_dir = _trajectory_dir(client, tmp_path)
    conversations_path = conversation_dir.parent

    responses = await asyncio.gather(
        *(
            file_router_module.download_trajectory(
                conversation_id, client_context(client).config
            )
            for _ in range(6)
        )
    )

    assert len({response.path for response in responses}) == 6
    for response in responses:
        assert response.headers["content-disposition"] == (
            f'attachment; filename="{conversation_id.hex}.zip"'
        )
        with zipfile.ZipFile(response.path) as archive:
            assert archive.testzip() is None
            assert f"{conversation_id.hex}/base_state.json" in archive.namelist()
    for response in responses:
        await _stream_trajectory(response)
    assert list(conversations_path.glob("*.zip")) == []


async def test_download_trajectory_removes_temp_zip_when_zipping_fails(
    client, monkeypatch, tmp_path
):
    conversation_id, conversation_dir = _trajectory_dir(client, tmp_path)

    def fail(source_dir, output_path):
        output_path.write_bytes(b"partial")
        raise OSError("disk full")

    monkeypatch.setattr(file_router_module, "_create_zip_from_directory", fail)

    with pytest.raises(OSError, match="disk full"):
        await file_router_module.download_trajectory(
            conversation_id, client_context(client).config
        )
    assert list(conversation_dir.parent.glob("*.zip")) == []


async def test_download_trajectory_cancellation_joins_zip_worker(
    client, monkeypatch, tmp_path
):
    conversation_id, conversation_dir = _trajectory_dir(client, tmp_path)
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    finished = asyncio.Event()
    release = threading.Event()
    create_zip = file_router_module._create_zip_from_directory

    def blocked_zip(source, destination):
        loop.call_soon_threadsafe(started.set)
        try:
            assert release.wait(timeout=10)
            create_zip(source, destination)
        finally:
            loop.call_soon_threadsafe(finished.set)

    monkeypatch.setattr(file_router_module, "_create_zip_from_directory", blocked_zip)
    task = asyncio.create_task(
        file_router_module.download_trajectory(
            conversation_id, client_context(client).config
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        await asyncio.sleep(0)
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait_for(finished.wait(), timeout=5)
        assert list(conversation_dir.parent.glob("*.zip")) == []
    finally:
        release.set()
        await asyncio.wait_for(finished.wait(), timeout=5)


@pytest.mark.parametrize(
    "error", [RuntimeError("send failed"), asyncio.CancelledError()]
)
async def test_download_trajectory_cleans_up_after_stream_failure(
    client, tmp_path, error
):
    conversation_id, conversation_dir = _trajectory_dir(client, tmp_path)
    response = await file_router_module.download_trajectory(
        conversation_id, client_context(client).config
    )
    with pytest.raises(type(error)):
        await _stream_trajectory(response, error)
    assert list(conversation_dir.parent.glob("*.zip")) == []


async def test_download_trajectory_limits_concurrent_zip_builds(
    client, monkeypatch, tmp_path
):
    conversation_id, _ = _trajectory_dir(client, tmp_path)
    create_zip = file_router_module._create_zip_from_directory
    lock = threading.Lock()
    active = 0
    peak = 0

    def tracked_zip(source, destination):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        create_zip(source, destination)
        with lock:
            active -= 1

    monkeypatch.setattr(file_router_module, "_create_zip_from_directory", tracked_zip)

    responses = await asyncio.gather(
        *(
            file_router_module.download_trajectory(
                conversation_id, client_context(client).config
            )
            for _ in range(6)
        )
    )

    for response in responses:
        await _stream_trajectory(response)
    assert 1 <= peak <= 2


async def test_download_trajectory_removes_only_stale_orphaned_temp_zips(
    client, tmp_path
):
    conversation_id, conversation_dir = _trajectory_dir(client, tmp_path)
    two_hours_ago = time.time() - 2 * 60 * 60
    # An unstreamed response leaves its temp zip, as a killed server would.
    stale = await file_router_module.download_trajectory(
        conversation_id, client_context(client).config
    )
    recent = await file_router_module.download_trajectory(
        conversation_id, client_context(client).config
    )
    os.utime(stale.path, (two_hours_ago, two_hours_ago))
    unrelated = conversation_dir.parent / ".backup.zip"
    unrelated.touch()
    os.utime(unrelated, (two_hours_ago, two_hours_ago))

    await _stream_trajectory(
        await file_router_module.download_trajectory(
            conversation_id, client_context(client).config
        )
    )

    assert not Path(stale.path).exists()
    assert Path(recent.path).exists()
    assert unrelated.exists()


async def test_download_trajectory_survives_failure_removing_stale_temp_zip(
    client, monkeypatch, tmp_path
):
    conversation_id, conversation_dir = _trajectory_dir(client, tmp_path)
    two_hours_ago = time.time() - 2 * 60 * 60
    stale = conversation_dir.parent / f".{conversation_id.hex}-orphan.zip"
    stale.touch()
    os.utime(stale, (two_hours_ago, two_hours_ago))
    real_unlink = Path.unlink

    def unlink(self, missing_ok=False):
        if self == stale:
            raise PermissionError("in use")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink)

    response = await file_router_module.download_trajectory(
        conversation_id, client_context(client).config
    )

    with zipfile.ZipFile(response.path) as archive:
        assert f"{conversation_id.hex}/base_state.json" in archive.namelist()
    assert stale.exists()
    await _stream_trajectory(response)


def test_download_file_with_special_characters_in_path(client, tmp_path):
    """Test download with special characters in path (via query param)."""
    test_file = tmp_path / "file with spaces.txt"
    test_file.write_text("special path content")

    response = client.get(
        "/api/file/download",
        params={"path": str(test_file)},
    )

    assert response.status_code == 200
    assert response.content == b"special path content"


def test_file_legacy_routes_are_removed_from_openapi(client):
    response = client.get("/openapi.json")
    assert response.status_code == 200

    openapi_paths = response.json()["paths"]
    assert "/api/file/upload/{path}" not in openapi_paths
    assert "/api/file/download/{path}" not in openapi_paths


# =============================================================================
# search_subdirs Tests
# =============================================================================


def test_search_subdirs_returns_only_directories_with_absolute_paths(client, tmp_path):
    """Return subdirs with absolute paths; skip files and hidden entries."""
    (tmp_path / "repo1").mkdir()
    (tmp_path / "repo2").mkdir()
    (tmp_path / ".hidden_dir").mkdir()
    (tmp_path / "README.md").write_text("hi")

    response = client.get("/api/file/search_subdirs", params={"path": str(tmp_path)})

    assert response.status_code == 200
    body = response.json()
    names = [entry["name"] for entry in body["items"]]
    paths = [entry["path"] for entry in body["items"]]
    assert names == ["repo1", "repo2"]
    assert paths == [str(tmp_path / "repo1"), str(tmp_path / "repo2")]
    assert body["next_page_id"] is None


def test_search_subdirs_include_hidden_lists_dot_directories(client, tmp_path):
    """With include_hidden=true, dot-directories are listed (files still skipped)."""
    (tmp_path / "repo1").mkdir()
    (tmp_path / ".hidden_dir").mkdir()
    (tmp_path / "README.md").write_text("hi")

    response = client.get(
        "/api/file/search_subdirs",
        params={"path": str(tmp_path), "include_hidden": "true"},
    )

    assert response.status_code == 200
    body = response.json()
    names = [entry["name"] for entry in body["items"]]
    # Sorted case-insensitively; '.' sorts before alphanumerics.
    assert names == [".hidden_dir", "repo1"]


def test_search_subdirs_relative_path_returns_400(client):
    response = client.get("/api/file/search_subdirs", params={"path": "relative/path"})
    assert response.status_code == 400
    assert "must be absolute" in response.json()["detail"]


def test_search_subdirs_missing_directory_returns_404(client, tmp_path):
    response = client.get(
        "/api/file/search_subdirs",
        params={"path": str(tmp_path / "does-not-exist")},
    )
    assert response.status_code == 404


def test_search_subdirs_path_is_a_file_returns_400(client, tmp_path):
    file_path = tmp_path / "file.txt"
    file_path.write_text("hi")
    response = client.get("/api/file/search_subdirs", params={"path": str(file_path)})
    assert response.status_code == 400
    assert "not a directory" in response.json()["detail"]


def test_search_subdirs_paginates_with_limit_and_page_id(client, tmp_path):
    """Limit caps the page; next_page_id resumes from the next item."""
    for name in ["alpha", "Bravo", "charlie", "Delta", "echo"]:
        (tmp_path / name).mkdir()

    first = client.get(
        "/api/file/search_subdirs",
        params={"path": str(tmp_path), "limit": 2},
    )
    assert first.status_code == 200
    first_body = first.json()
    assert [e["name"] for e in first_body["items"]] == ["alpha", "Bravo"]
    assert first_body["next_page_id"] == "charlie"

    second = client.get(
        "/api/file/search_subdirs",
        params={
            "path": str(tmp_path),
            "limit": 2,
            "page_id": first_body["next_page_id"],
        },
    )
    assert second.status_code == 200
    second_body = second.json()
    assert [e["name"] for e in second_body["items"]] == ["charlie", "Delta"]
    assert second_body["next_page_id"] == "echo"

    third = client.get(
        "/api/file/search_subdirs",
        params={
            "path": str(tmp_path),
            "limit": 2,
            "page_id": second_body["next_page_id"],
        },
    )
    assert third.status_code == 200
    third_body = third.json()
    assert [e["name"] for e in third_body["items"]] == ["echo"]
    assert third_body["next_page_id"] is None


def test_search_subdirs_pages_past_case_only_twins(client, tmp_path):
    """Following next_page_id reaches each of two names that differ by case."""
    (tmp_path / "foo").mkdir()
    if (tmp_path / "Foo").exists():
        pytest.skip("filesystem does not distinguish case-only directory names")
    for name in ["Foo", "bar"]:
        (tmp_path / name).mkdir()

    seen: list[str] = []
    page_id: str | None = None
    for _ in range(5):
        params: dict[str, str | int] = {"path": str(tmp_path), "limit": 1}
        if page_id is not None:
            params["page_id"] = page_id
        response = client.get("/api/file/search_subdirs", params=params)
        assert response.status_code == 200
        body = response.json()
        seen.extend(e["name"] for e in body["items"])
        page_id = body["next_page_id"]
        if page_id is None:
            break

    assert seen == ["bar", "Foo", "foo"]
    assert page_id is None


def test_search_subdirs_accepts_lowercase_cursor(client, tmp_path):
    """A lowercase cursor from an older server still resumes at its entry."""
    for name in ["Alpha", "Bravo"]:
        (tmp_path / name).mkdir()

    response = client.get(
        "/api/file/search_subdirs",
        params={"path": str(tmp_path), "limit": 1, "page_id": "bravo"},
    )
    assert response.status_code == 200
    assert [e["name"] for e in response.json()["items"]] == ["Bravo"]


def test_search_subdirs_limit_too_low_returns_422(client, tmp_path):
    response = client.get(
        "/api/file/search_subdirs",
        params={"path": str(tmp_path), "limit": 0},
    )
    assert response.status_code == 422


def test_get_home_returns_user_home(client):
    response = client.get("/api/file/home")
    assert response.status_code == 200
    assert response.json()["home"] == str(Path.home())


def test_get_home_returns_dynamic_favorites_and_locations(
    client, tmp_path, monkeypatch
):
    # Arrange: pretend the user's home is tmp_path, populated with a mix of
    # visible dirs, a hidden dir, and a file. Favorites should include only
    # the visible dirs, alphabetised. Locations should report the POSIX root.
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "projects").mkdir()
    (tmp_path / "Documents").mkdir()
    (tmp_path / ".cache").mkdir()
    (tmp_path / "readme.txt").write_text("ignored")

    # Act
    response = client.get("/api/file/home")

    # Assert
    assert response.status_code == 200
    body = response.json()
    assert body["home"] == str(tmp_path)
    assert body["favorites"] == [
        {"label": "Documents", "path": str(tmp_path / "Documents")},
        {"label": "projects", "path": str(tmp_path / "projects")},
    ]
    assert body["locations"] == [{"label": "/", "path": "/"}]


def test_get_home_include_hidden_lists_hidden_favorites(client, tmp_path, monkeypatch):
    # With include_hidden=true, hidden top-level directories appear in favorites
    # (files are still excluded).
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / "projects").mkdir()
    (tmp_path / ".cache").mkdir()
    (tmp_path / "readme.txt").write_text("ignored")

    response = client.get("/api/file/home", params={"include_hidden": "true"})

    assert response.status_code == 200
    body = response.json()
    assert body["favorites"] == [
        {"label": ".cache", "path": str(tmp_path / ".cache")},
        {"label": "projects", "path": str(tmp_path / "projects")},
    ]


@pytest.mark.timeout(20)
async def test_upload_does_not_block_event_loop_on_slow_storage(tmp_path, monkeypatch):
    # Drive _upload_file directly, not via ASGI: in-process ASGI interleaves
    # so cleanly that competing /health requests fit between writes, masking
    # the blocking. A background ticker on the same loop measures starvation.
    real_fdopen = os.fdopen

    class _SlowWriteFile:
        def __init__(self, real_file):
            self._f = real_file

        def write(self, data):
            time.sleep(0.1)  # models NFS / FUSE / encrypted FS write latency
            return self._f.write(data)

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            time.sleep(0.1)
            return self._f.close()

    def _slow_fdopen(fd, mode="r", *args, **kwargs):
        time.sleep(0.1)
        f = real_fdopen(fd, mode, *args, **kwargs)
        return _SlowWriteFile(f) if "w" in mode and "b" in mode else f

    monkeypatch.setattr(file_router_module.os, "fdopen", _slow_fdopen)

    spooled = tempfile.SpooledTemporaryFile()
    spooled.write(b"x" * 64 * 1024)  # 8 × 8 KB chunks → ~800 ms of blocking
    spooled.seek(0)
    # SpooledTemporaryFile satisfies the BinaryIO protocol but isn't a nominal
    # subclass; UploadFile accepts it at runtime.
    upload = UploadFile(file=spooled, filename="uploaded.bin")  # pyright: ignore[reportArgumentType]

    ticks: list[float] = []
    stop = asyncio.Event()

    async def ticker():
        while not stop.is_set():
            ticks.append(asyncio.get_event_loop().time())
            await asyncio.sleep(0.05)

    ticker_task = asyncio.create_task(ticker())
    await asyncio.sleep(0.2)
    pre_ticks = len(ticks)

    upload_start = asyncio.get_event_loop().time()
    await _upload_file(str(tmp_path / "uploaded.bin"), upload)
    upload_end = asyncio.get_event_loop().time()

    await asyncio.sleep(0)
    stop.set()
    await ticker_task

    elapsed = upload_end - upload_start
    assert elapsed >= 0.8, "the slow filesystem fixture must exercise the upload"
    during_upload = sum(1 for t in ticks[pre_ticks:] if upload_start <= t < upload_end)
    expected_min = int((elapsed / 0.05) * 0.5)
    assert during_upload >= expected_min, (
        f"ticker logged {during_upload} ticks during {elapsed * 1000:.0f}ms "
        f"upload (expected ≥ {expected_min}); event loop is blocked by "
        f"sync f.write() at file_router.py:65."
    )


# =============================================================================
# Archive Tests - GET /api/file/archive (AGE-1871)
# =============================================================================


@pytest.fixture
def workspace(tmp_path):
    """A small nested workspace tree under ``tmp_path/project``."""
    root = tmp_path / "project"
    (root / "src").mkdir(parents=True)
    (root / "src" / "main.py").write_text("print('hi')\n", encoding="utf-8")
    (root / "README.md").write_text("# project\n", encoding="utf-8")
    (root / "empty").mkdir()
    return root


def _git(args, cwd):
    subprocess.run(
        ["git", "-c", "user.email=t@t.dev", "-c", "user.name=t", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
    )


def test_archive_missing_path_returns_404(client, tmp_path):
    resp = client.get("/api/file/archive", params={"path": str(tmp_path / "nope")})
    assert resp.status_code == 404


def test_archive_file_path_returns_400(client, tmp_path):
    f = tmp_path / "a.txt"
    f.write_text("x", encoding="utf-8")

    resp = client.get("/api/file/archive", params={"path": str(f)})

    assert resp.status_code == 400
    assert "not a directory" in resp.json()["detail"].lower()


def test_archive_relative_path_returns_400(client):
    resp = client.get("/api/file/archive", params={"path": "relative/dir"})
    assert resp.status_code == 400
    assert "absolute" in resp.json()["detail"].lower()


def test_archive_rejects_dashed_base_ref(client, workspace):
    resp = client.get(
        "/api/file/archive",
        params={"path": str(workspace), "format": "git-delta", "base_ref": "-x"},
    )
    assert resp.status_code == 400


def test_archive_cleans_up_temp_file(client, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init"], repo)
    (repo / "a.txt").write_text("x\n", encoding="utf-8")

    resp = client.get("/api/file/archive", params={"path": str(repo)})

    assert resp.status_code == 200
    # The scratch archive is built on the workspace volume (the target's parent)
    # rather than the system temp dir, and the BackgroundTask unlinks it once the
    # response is fully sent — so nothing is left behind next to the repo.
    leftovers = [p for p in repo.parent.iterdir() if p.name != "repo"]
    assert leftovers == []


def test_git_delta_new_repo_lists_files_as_additions(client, tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init"], root)
    (root / "new_file.py").write_text("x = 1\n", encoding="utf-8")

    resp = client.get(
        "/api/file/archive", params={"path": str(root), "format": "git-delta"}
    )

    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("text/x-patch")
    patch = resp.content.decode("utf-8")
    assert "new_file.py" in patch
    assert "new file mode" in patch


def test_git_delta_captures_modifications_and_untracked_vs_head(client, tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init"], root)
    (root / "a.txt").write_text("original\n", encoding="utf-8")
    _git(["add", "-A"], root)
    _git(["commit", "-m", "init"], root)
    # Mutate a tracked file and add an untracked one after the commit.
    (root / "a.txt").write_text("changed\n", encoding="utf-8")
    (root / "b.txt").write_text("brand new\n", encoding="utf-8")

    resp = client.get(
        "/api/file/archive",
        params={"path": str(root), "format": "git-delta", "base_ref": "HEAD"},
    )

    assert resp.status_code == 200, resp.text
    patch = resp.content.decode("utf-8")
    assert "a.txt" in patch
    assert "b.txt" in patch
    assert "changed" in patch


def test_git_delta_excludes_node_modules_even_when_not_gitignored(client, tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init"], root)
    # New source file (should be in the delta) + a heavy untracked node_modules
    # with NO .gitignore (should be excluded by the default excludes).
    (root / "app.py").write_text("x = 1\n", encoding="utf-8")
    (root / "node_modules" / "pkg").mkdir(parents=True)
    (root / "node_modules" / "pkg" / "big.js").write_text(
        "// huge\n" * 100, encoding="utf-8"
    )

    resp = client.get(
        "/api/file/archive", params={"path": str(root), "format": "git-delta"}
    )

    assert resp.status_code == 200, resp.text
    patch = resp.content.decode("utf-8")
    assert "app.py" in patch
    assert "node_modules" not in patch


def test_git_delta_can_disable_default_excludes(client, tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init"], root)
    (root / "app.py").write_text("x = 1\n", encoding="utf-8")
    (root / "node_modules" / "pkg").mkdir(parents=True)
    (root / "node_modules" / "pkg" / "big.js").write_text(
        "// intentionally captured\n", encoding="utf-8"
    )

    resp = client.get(
        "/api/file/archive",
        params={
            "path": str(root),
            "format": "git-delta",
            "use_default_excludes": "false",
        },
    )

    assert resp.status_code == 200, resp.text
    patch = resp.content.decode("utf-8")
    assert "app.py" in patch
    assert "node_modules/pkg/big.js" in patch


def test_git_delta_scoped_to_requested_subdirectory(client, tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init"], root)
    (root / "outside.txt").write_text("base\n", encoding="utf-8")
    sub = root / "sub"
    sub.mkdir()
    (sub / "inside.txt").write_text("base\n", encoding="utf-8")
    _git(["add", "-A"], root)
    _git(["commit", "-m", "init"], root)
    # Change a file inside the subdir AND one outside it, after the commit.
    (root / "outside.txt").write_text("changed-outside\n", encoding="utf-8")
    (sub / "inside.txt").write_text("changed-inside\n", encoding="utf-8")

    # Archiving the subdir must yield only the subdir's delta, not the repo's.
    resp = client.get(
        "/api/file/archive",
        params={"path": str(sub), "format": "git-delta", "base_ref": "HEAD"},
    )

    assert resp.status_code == 200, resp.text
    patch = resp.content.decode("utf-8")
    assert "inside.txt" in patch
    assert "outside.txt" not in patch


def test_git_delta_invalid_base_ref_returns_400(client, tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init"], root)
    (root / "a.txt").write_text("x\n", encoding="utf-8")
    _git(["add", "-A"], root)
    _git(["commit", "-m", "init"], root)

    resp = client.get(
        "/api/file/archive",
        params={
            "path": str(root),
            "format": "git-delta",
            "base_ref": "does-not-exist-ref",
        },
    )

    # A bad base_ref is client error, not a 500.
    assert resp.status_code == 400


def test_git_delta_on_non_repo_returns_400(client, workspace):
    resp = client.get(
        "/api/file/archive", params={"path": str(workspace), "format": "git-delta"}
    )
    assert resp.status_code == 400
    assert "git repositor" in resp.json()["detail"].lower()


def test_git_delta_response_includes_base_commit_header(client, tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init"], root)
    (root / "a.txt").write_text("original\n", encoding="utf-8")
    _git(["add", "-A"], root)
    _git(["commit", "-m", "init"], root)
    head_sha = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    # Working-tree change so the delta is non-empty.
    (root / "a.txt").write_text("changed\n", encoding="utf-8")

    resp = client.get(
        "/api/file/archive",
        params={"path": str(root), "format": "git-delta", "base_ref": "HEAD"},
    )

    assert resp.status_code == 200, resp.text
    assert resp.headers["x-archive-base-commit"] == head_sha
    assert resp.headers["x-archive-base-ref"] == "HEAD"


def test_git_delta_new_repo_has_no_base_commit_header(client, tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init"], root)
    (root / "new_file.py").write_text("x = 1\n", encoding="utf-8")

    resp = client.get(
        "/api/file/archive", params={"path": str(root), "format": "git-delta"}
    )

    assert resp.status_code == 200, resp.text
    # Empty-tree base (no commits) is not a replayable commit, so no header.
    assert "x-archive-base-commit" not in resp.headers


def _repo_with_remote(root: Path, remote_url: str, branch: str = "feature-x") -> str:
    """Init a repo with one commit, an ``origin`` remote, and a named branch.

    Returns the HEAD commit sha.
    """
    root.mkdir()
    _git(["init"], root)
    _git(["remote", "add", "origin", remote_url], root)
    (root / "a.txt").write_text("original\n", encoding="utf-8")
    _git(["add", "-A"], root)
    _git(["commit", "-m", "init"], root)
    _git(["checkout", "-b", branch], root)
    return subprocess.run(
        ["git", "rev-parse", "HEAD"],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_git_delta_response_includes_repo_metadata_headers(client, tmp_path):
    head_sha = _repo_with_remote(
        tmp_path / "repo", "https://github.com/example/repo.git"
    )
    (tmp_path / "repo" / "a.txt").write_text("changed\n", encoding="utf-8")

    resp = client.get(
        "/api/file/archive",
        params={"path": str(tmp_path / "repo"), "format": "git-delta"},
    )

    assert resp.status_code == 200, resp.text
    assert resp.headers["x-archive-repo-remote"] == quote(
        "https://github.com/example/repo.git", safe=""
    )
    assert resp.headers["x-archive-branch"] == "feature-x"
    assert resp.headers["x-archive-head-commit"] == head_sha


def test_tar_gz_response_includes_repo_metadata_headers(client, tmp_path):
    # The new repo-identity headers make a tar.gz snapshot self-describing too,
    # even though it carries no base_commit/base_ref.
    head_sha = _repo_with_remote(
        tmp_path / "repo", "https://github.com/example/repo.git"
    )

    resp = client.get(
        "/api/file/archive",
        params={"path": str(tmp_path / "repo"), "format": "tar.gz"},
    )

    assert resp.status_code == 200, resp.text
    assert resp.headers["x-archive-repo-remote"] == quote(
        "https://github.com/example/repo.git", safe=""
    )
    assert resp.headers["x-archive-branch"] == "feature-x"
    assert resp.headers["x-archive-head-commit"] == head_sha
    assert "x-archive-base-commit" not in resp.headers


@pytest.mark.parametrize(
    ("remote_url", "expected_remote"),
    [
        pytest.param(
            "https://user:ghp_secrettoken@github.com/example/repo.git",
            "https://****@github.com/example/repo.git",
            id="plain",
        ),
        pytest.param(
            "HTTPS://user:ghp_secrettoken@github.com/example/repo.git",
            "HTTPS://****@github.com/example/repo.git",
            id="mixed_case",
        ),
        pytest.param(
            "https://user:ghp_secrettoken@github.com/example/repo.git\nextra",
            "https://****@github.com/example/repo.git\nextra",
            id="multiline",
        ),
    ],
)
def test_archive_redacts_remote_credentials_in_header(
    client, tmp_path, remote_url, expected_remote
):
    _repo_with_remote(tmp_path / "repo", remote_url)

    resp = client.get(
        "/api/file/archive",
        params={"path": str(tmp_path / "repo"), "format": "tar.gz"},
    )

    assert resp.status_code == 200, resp.text
    remote = resp.headers["x-archive-repo-remote"]
    assert "ghp_secrettoken" not in remote
    assert remote == quote(expected_remote, safe="")


def test_archive_redacts_remote_query_credentials_in_header(client, tmp_path):
    _repo_with_remote(
        tmp_path / "repo",
        "https://github.com/example/repo.git?access_token=SECRET&depth=1",
    )

    resp = client.get(
        "/api/file/archive",
        params={"path": str(tmp_path / "repo"), "format": "tar.gz"},
    )

    assert resp.status_code == 200, resp.text
    remote = unquote(resp.headers["x-archive-repo-remote"])
    assert "SECRET" not in remote
    assert "access_token=%3Credacted%3E" in remote
    assert "depth=1" in remote


def test_archive_literal_percent_is_encoded(client, tmp_path):
    _repo_with_remote(
        tmp_path / "repo",
        "https://github.com/example/feature%2Frepo.git",
    )

    resp = client.get(
        "/api/file/archive",
        params={"path": str(tmp_path / "repo"), "format": "tar.gz"},
    )

    assert resp.status_code == 200, resp.text
    assert "%252F" in resp.headers["x-archive-repo-remote"]


def test_archive_detached_head_reports_detached_branch(client, tmp_path):
    head_sha = _repo_with_remote(
        tmp_path / "repo", "https://github.com/example/repo.git"
    )
    # Detach HEAD at the commit (SWE-bench-style pinned checkout).
    _git(["checkout", head_sha], tmp_path / "repo")

    resp = client.get(
        "/api/file/archive",
        params={"path": str(tmp_path / "repo"), "format": "tar.gz"},
    )

    assert resp.status_code == 200, resp.text
    assert resp.headers["x-archive-branch"] == "DETACHED"
    assert resp.headers["x-archive-head-commit"] == head_sha


def test_archive_non_git_directory_has_no_repo_metadata_headers(client, workspace):
    resp = client.get(
        "/api/file/archive", params={"path": str(workspace), "format": "tar.gz"}
    )

    assert resp.status_code == 200, resp.text
    assert "x-archive-repo-remote" not in resp.headers
    assert "x-archive-branch" not in resp.headers
    assert "x-archive-head-commit" not in resp.headers


def test_archive_format_description_matches_single_nested_repo(client, tmp_path):
    # A non-repo directory holding exactly one repository is archived as that
    # repository, so files beside it are left out; the public description of
    # ``format`` must say so instead of promising "the entire directory".
    parent = tmp_path / "parent"
    repo = parent / "group" / "proj"
    repo.mkdir(parents=True)
    _git(["init", "-q"], repo)
    (repo / "README.md").write_text("# proj\n", encoding="utf-8")
    _git(["add", "-A"], repo)
    _git(["commit", "-qm", "init"], repo)
    (parent / "top.txt").write_text("top\n", encoding="utf-8")

    resp = client.get(
        "/api/file/archive", params={"path": str(parent), "format": "tar.gz"}
    )
    assert resp.status_code == 200, resp.text
    with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r:gz") as tar:
        names = tar.getnames()
    assert "proj/README.md" in names
    assert not any(name.endswith("top.txt") for name in names)

    paths = client.get("/openapi.json").json()["paths"]
    for route in (
        "/api/file/archive",
        "/api/conversations/{runtime_conversation_id}/file/archive",
    ):
        params = paths[route]["get"]["parameters"]
        descriptions = {p["name"]: p.get("description", "") for p in params}
        assert "entire directory" not in descriptions["format"]
        for name in ("format", "path"):
            assert "exactly one git repository" in descriptions[name]


def test_archive_remote_with_embedded_control_char_is_percent_encoded(client, tmp_path):
    # A remote URL is free-form text (unlike a ref name), so it can carry a
    # literal control character straight into what becomes a header value.
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init"], repo)
    _git(["config", "remote.origin.url", "https://example.com/repo\nline-two"], repo)
    _git(["commit", "--allow-empty", "-m", "init"], repo)

    resp = client.get(
        "/api/file/archive", params={"path": str(repo), "format": "tar.gz"}
    )

    assert resp.status_code == 200, resp.text
    remote = resp.headers["x-archive-repo-remote"]
    assert "\n" not in remote
    assert remote == quote("https://example.com/repo\nline-two", safe="")


def test_archive_non_ascii_branch_is_percent_encoded_not_dropped(client, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init"], repo)
    _git(["commit", "--allow-empty", "-m", "init"], repo)
    _git(["checkout", "-b", "café-branch"], repo)

    resp = client.get(
        "/api/file/archive", params={"path": str(repo), "format": "tar.gz"}
    )

    assert resp.status_code == 200, resp.text
    assert resp.headers["x-archive-branch"] == quote("café-branch", safe="")


# =============================================================================
# Archive Tests - format=tar.gz (full-workspace archive)
# =============================================================================


def _tar_members(content: bytes) -> list[str]:
    with tarfile.open(fileobj=io.BytesIO(content), mode="r:gz") as tar:
        return tar.getnames()


def test_tar_gz_on_non_git_directory_succeeds(client, workspace):
    # The key differentiator: git-delta 400s on a non-git dir, tar.gz captures
    # the whole tree.
    resp = client.get(
        "/api/file/archive", params={"path": str(workspace), "format": "tar.gz"}
    )

    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("application/gzip")
    names = _tar_members(resp.content)
    assert f"{workspace.name}/src/main.py" in names
    assert f"{workspace.name}/README.md" in names
    assert f"{workspace.name}/archive_manifest.json" in names


def test_tar_gz_default_excludes_drop_node_modules(client, tmp_path):
    root = tmp_path / "plain"
    (root / "src").mkdir(parents=True)
    (root / "src" / "main.py").write_text("x = 1\n", encoding="utf-8")
    (root / "node_modules" / "pkg").mkdir(parents=True)
    (root / "node_modules" / "pkg" / "junk.js").write_text("// big\n", encoding="utf-8")

    resp = client.get(
        "/api/file/archive", params={"path": str(root), "format": "tar.gz"}
    )

    assert resp.status_code == 200, resp.text
    names = _tar_members(resp.content)
    assert f"{root.name}/src/main.py" in names
    assert not any("node_modules" in n for n in names)


def test_tar_gz_can_disable_default_excludes(client, tmp_path):
    root = tmp_path / "plain"
    (root / "src").mkdir(parents=True)
    (root / "src" / "main.py").write_text("x = 1\n", encoding="utf-8")
    (root / "node_modules" / "pkg").mkdir(parents=True)
    (root / "node_modules" / "pkg" / "junk.js").write_text("// big\n", encoding="utf-8")

    resp = client.get(
        "/api/file/archive",
        params={
            "path": str(root),
            "format": "tar.gz",
            "use_default_excludes": "false",
        },
    )

    assert resp.status_code == 200, resp.text
    names = _tar_members(resp.content)
    assert f"{root.name}/src/main.py" in names
    assert f"{root.name}/node_modules/pkg/junk.js" in names

    with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r:gz") as tar:
        member = tar.extractfile(f"{root.name}/archive_manifest.json")
        assert member is not None
        manifest = json.loads(member.read().decode("utf-8"))
    assert "node_modules/" not in manifest["excludes"]


def test_tar_gz_exclude_param_extends_defaults(client, tmp_path):
    root = tmp_path / "plain"
    (root / "keep").mkdir(parents=True)
    (root / "keep" / "a.txt").write_text("keep\n", encoding="utf-8")
    (root / "secrets").mkdir()
    (root / "secrets" / "token.txt").write_text("shh\n", encoding="utf-8")
    # A default-excluded dir to confirm defaults still apply alongside the param.
    (root / "__pycache__").mkdir()
    (root / "__pycache__" / "x.pyc").write_text("bytecode\n", encoding="utf-8")

    resp = client.get(
        "/api/file/archive",
        params={"path": str(root), "format": "tar.gz", "exclude": "secrets"},
    )

    assert resp.status_code == 200, resp.text
    names = _tar_members(resp.content)
    assert f"{root.name}/keep/a.txt" in names
    assert not any("secrets" in n for n in names)
    # Defaults still apply alongside the extra pattern.
    assert not any("__pycache__" in n for n in names)


def test_tar_gz_captures_gitignored_and_non_repo_files(client, tmp_path):
    # tar.gz is byte-for-byte: it captures files git-delta would miss, including
    # gitignored authored files (the dir need not even be a git repo).
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init"], root)
    (root / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
    (root / "ignored.txt").write_text("authored but gitignored\n", encoding="utf-8")
    (root / "tracked.py").write_text("x = 1\n", encoding="utf-8")

    resp = client.get(
        "/api/file/archive", params={"path": str(root), "format": "tar.gz"}
    )

    assert resp.status_code == 200, resp.text
    names = _tar_members(resp.content)
    assert f"{root.name}/ignored.txt" in names
    assert f"{root.name}/tracked.py" in names


def test_tar_gz_manifest_records_format_and_excludes(client, workspace):
    resp = client.get(
        "/api/file/archive",
        params={"path": str(workspace), "format": "tar.gz", "exclude": "*.bin"},
    )

    assert resp.status_code == 200, resp.text
    with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r:gz") as tar:
        member = tar.extractfile(f"{workspace.name}/archive_manifest.json")
        assert member is not None
        manifest = json.loads(member.read().decode("utf-8"))

    assert manifest["format"] == "tar.gz"
    assert manifest["source"] == workspace.name
    assert manifest["file_count"] >= 2
    # The applied excludes = defaults + the caller-supplied pattern.
    assert "*.bin" in manifest["excludes"]
    assert "node_modules/" in manifest["excludes"]


def test_tar_gz_ignores_base_ref_without_error(client, workspace):
    # base_ref applies only to git-delta; tar.gz must not error on it.
    resp = client.get(
        "/api/file/archive",
        params={"path": str(workspace), "format": "tar.gz", "base_ref": "HEAD"},
    )

    assert resp.status_code == 200, resp.text
    assert "x-archive-base-commit" not in resp.headers


def test_tar_gz_multi_segment_exclude_drops_nested_dir(client, tmp_path):
    # A multi-segment exclude (containing '/') must be honored for tar.gz, the
    # same way git-delta honors it via core.excludesFile. ``secrets/prod`` should
    # drop only that nested dir, while a same-named dir elsewhere is kept.
    root = tmp_path / "plain"
    (root / "secrets" / "prod").mkdir(parents=True)
    (root / "secrets" / "prod" / "token.txt").write_text("shh\n", encoding="utf-8")
    (root / "secrets" / "dev").mkdir(parents=True)
    (root / "secrets" / "dev" / "token.txt").write_text("ok\n", encoding="utf-8")
    (root / "prod").mkdir()  # same basename, different path: must be kept
    (root / "prod" / "keep.txt").write_text("keep\n", encoding="utf-8")

    resp = client.get(
        "/api/file/archive",
        params={"path": str(root), "format": "tar.gz", "exclude": "secrets/prod"},
    )

    assert resp.status_code == 200, resp.text
    names = _tar_members(resp.content)
    # The nested secrets/prod subtree is gone...
    assert not any("secrets/prod" in n for n in names)
    # ...but the sibling secrets/dev and the unrelated top-level prod survive.
    assert f"{root.name}/secrets/dev/token.txt" in names
    assert f"{root.name}/prod/keep.txt" in names


def test_tar_gz_bare_name_exclude_still_matches_any_component(client, tmp_path):
    # Bare-name excludes (no '/') must keep matching any path component at any
    # depth, so the multi-segment support does not regress node_modules-style
    # pruning.
    root = tmp_path / "plain"
    (root / "a" / "node_modules").mkdir(parents=True)
    (root / "a" / "node_modules" / "junk.js").write_text("// big\n", encoding="utf-8")
    (root / "keep.py").write_text("x = 1\n", encoding="utf-8")

    resp = client.get(
        "/api/file/archive",
        params={
            "path": str(root),
            "format": "tar.gz",
            "use_default_excludes": "false",
            "exclude": "node_modules",
        },
    )

    assert resp.status_code == 200, resp.text
    names = _tar_members(resp.content)
    assert not any("node_modules" in n for n in names)
    assert f"{root.name}/keep.py" in names


def test_tar_gz_preserves_user_archive_manifest_file(client, tmp_path, caplog):
    # If the workspace itself contains a top-level archive_manifest.json, the
    # synthetic capture manifest must NOT clobber it: the user's bytes win and a
    # warning is logged.
    root = tmp_path / "plain"
    root.mkdir()
    user_payload = b'{"this": "is the user\'s real file"}'
    (root / "archive_manifest.json").write_bytes(user_payload)
    (root / "other.txt").write_text("x\n", encoding="utf-8")

    with caplog.at_level("WARNING"):
        resp = client.get(
            "/api/file/archive", params={"path": str(root), "format": "tar.gz"}
        )

    assert resp.status_code == 200, resp.text
    arcname = f"{root.name}/archive_manifest.json"
    with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r:gz") as tar:
        # Exactly one member at the path (no shadowing duplicate).
        assert [n for n in tar.getnames() if n == arcname] == [arcname]
        member = tar.extractfile(arcname)
        assert member is not None
        assert member.read() == user_payload

    assert any(ARCHIVE_MANIFEST_NAME in record.message for record in caplog.records), (
        "expected a warning about the archive_manifest.json collision"
    )


# =============================================================================
# Archive Tests - git-delta auto-descend to the repo under the workspace base
# (AGE-1871 / infra#1444 H1). A repo-backed conversation clones into
# {base}/{repo_name}, so archiving the base itself must resolve down to the repo
# instead of 400-ing on the non-repo parent and capturing nothing.
# =============================================================================


def test_git_delta_auto_descends_to_single_repo_under_base(client, tmp_path):
    # The archive PATH points at the workspace base, but the git repo lives one
    # level below at {base}/{repo_name}. git-delta must resolve to it.
    base = tmp_path / "project"
    repo = base / "my-repo"
    repo.mkdir(parents=True)
    _git(["init"], repo)
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")

    resp = client.get(
        "/api/file/archive", params={"path": str(base), "format": "git-delta"}
    )

    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("text/x-patch")
    assert unquote(resp.headers["x-archive-repo-root"]) == str(repo)
    assert "app.py" in resp.content.decode("utf-8")


def test_git_delta_auto_descends_two_levels_for_grouped_workspace(client, tmp_path):
    # Under sandbox grouping the repo is at {base}/{group}/{repo_name} — two
    # levels below the static base path runtime-api passes. Resolution is
    # bounded-depth, so it still finds it.
    base = tmp_path / "project"
    repo = base / "deadbeef" / "my-repo"
    repo.mkdir(parents=True)
    _git(["init"], repo)
    (repo / "app.py").write_text("y = 2\n", encoding="utf-8")

    resp = client.get(
        "/api/file/archive", params={"path": str(base), "format": "git-delta"}
    )

    assert resp.status_code == 200, resp.text
    assert "app.py" in resp.content.decode("utf-8")


def test_git_delta_uses_base_directly_when_base_is_a_repo(client, tmp_path):
    # If the base IS itself a repo, use it directly without descending (the
    # resolver short-circuits), so a sibling subdir below it is irrelevant.
    base = tmp_path / "project"
    base.mkdir()
    _git(["init"], base)
    (base / "top.py").write_text("a = 1\n", encoding="utf-8")
    (base / "docs").mkdir()
    (base / "docs" / "guide.md").write_text("# guide\n", encoding="utf-8")

    resp = client.get(
        "/api/file/archive", params={"path": str(base), "format": "git-delta"}
    )

    assert resp.status_code == 200, resp.text
    patch = resp.content.decode("utf-8")
    assert "top.py" in patch
    assert "guide.md" in patch


def test_git_delta_ambiguous_multiple_repos_still_400s(client, tmp_path):
    # Two candidate repos under the base is ambiguous — do not guess; fall back
    # to the existing not-a-git-repo behavior (400) rather than archive a random
    # one.
    base = tmp_path / "project"
    for name in ("repo-a", "repo-b"):
        r = base / name
        r.mkdir(parents=True)
        _git(["init"], r)
        (r / "f.py").write_text("x = 1\n", encoding="utf-8")

    resp = client.get(
        "/api/file/archive", params={"path": str(base), "format": "git-delta"}
    )

    assert resp.status_code == 400


def test_git_delta_no_repo_under_base_still_400s(client, tmp_path):
    base = tmp_path / "project"
    (base / "src").mkdir(parents=True)
    (base / "src" / "a.py").write_text("x = 1\n", encoding="utf-8")

    resp = client.get(
        "/api/file/archive", params={"path": str(base), "format": "git-delta"}
    )

    assert resp.status_code == 400


# =============================================================================
# Archive Tests - tar.gz never leaks .git credentials (infra#1444 H2)
# =============================================================================


def test_tar_gz_default_excludes_drop_dot_git(client, tmp_path):
    # The full-archive default excludes must drop the entire .git tree so a clone
    # token in .git/config never lands in the shared, indefinitely-retained
    # archive bucket (and the object DB does not blow up the archive size).
    root = tmp_path / "project"
    root.mkdir()
    _git(["init"], root)
    (root / "README.md").write_text("# p\n", encoding="utf-8")
    # Simulate a tokenized clone remote persisted by git.
    _git(
        ["remote", "add", "origin", "https://x-access-token:ghs_SECRET@github.com/o/r"],
        root,
    )

    resp = client.get(
        "/api/file/archive", params={"path": str(root), "format": "tar.gz"}
    )

    assert resp.status_code == 200, resp.text
    names = _tar_members(resp.content)
    assert not any("/.git/" in n or n.endswith("/.git") for n in names)
    assert b"ghs_SECRET" not in resp.content
    assert f"{root.name}/README.md" in names


def test_tar_gz_full_capture_still_strips_git_credentials(client, tmp_path):
    # Even with use_default_excludes=false (a deliberate full capture), the
    # credential-bearing git internals must never be persisted.
    root = tmp_path / "project"
    root.mkdir()
    _git(["init"], root)
    (root / "README.md").write_text("# p\n", encoding="utf-8")
    _git(
        ["remote", "add", "origin", "https://x-access-token:ghs_SECRET@github.com/o/r"],
        root,
    )

    resp = client.get(
        "/api/file/archive",
        params={
            "path": str(root),
            "format": "tar.gz",
            "use_default_excludes": "false",
        },
    )

    assert resp.status_code == 200, resp.text
    names = _tar_members(resp.content)
    # Full capture keeps most of .git (history/objects) for fidelity...
    assert any("/.git/" in n for n in names)
    # ...but never the secrets.
    assert not any(n.endswith("/.git/config") for n in names)
    assert not any("/.git/logs/" in n for n in names)
    assert b"ghs_SECRET" not in resp.content


def test_tar_gz_strips_credentials_file_and_reflog_with_tokens(client, tmp_path):
    # Beyond .git/config: a synthetic .git/ carrying a token in .git/credentials
    # and in a .git/logs/ reflog must never reach the archive bytes, even in a
    # full capture. Built by hand (not `git init`) so .git/credentials and
    # .git/logs/ — which git does not write on init — are exercised directly.
    root = tmp_path / "project"
    git_dir = root / ".git"
    (git_dir / "logs").mkdir(parents=True)
    (root / "README.md").write_text("# p\n", encoding="utf-8")
    (git_dir / "config").write_text(
        '[remote "origin"]\n'
        "\turl = https://x-access-token:ghs_CONFIGTOK@github.com/o/r\n",
        encoding="utf-8",
    )
    (git_dir / "credentials").write_text(
        "https://x-access-token:ghs_CREDTOK@github.com\n", encoding="utf-8"
    )
    (git_dir / "logs" / "HEAD").write_text(
        "0 1 t <t@t.dev> 0 +0000\tclone: from "
        "https://x-access-token:ghs_LOGTOK@github.com/o/r\n",
        encoding="utf-8",
    )
    # A non-credential .git internal must survive: proves the credential files
    # are stripped specifically, not the whole .git tree.
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    resp = client.get(
        "/api/file/archive",
        params={
            "path": str(root),
            "format": "tar.gz",
            "use_default_excludes": "false",
        },
    )

    assert resp.status_code == 200, resp.text
    names = _tar_members(resp.content)
    assert not any(n.endswith("/.git/config") for n in names)
    assert not any(n.endswith("/.git/credentials") for n in names)
    assert not any("/.git/logs/" in n for n in names)
    assert any(n.endswith("/.git/HEAD") for n in names)
    for token in (b"ghs_CONFIGTOK", b"ghs_CREDTOK", b"ghs_LOGTOK"):
        assert token not in resp.content


def test_tar_gz_strips_fetch_head_and_submodule_credentials(client, tmp_path):
    # enyst review (#3867): the strip must also cover .git/FETCH_HEAD (git writes
    # the fetched URL — token and all — there) and submodule git dirs under
    # .git/modules/<name>/, not just the top-level .git/config. Built by hand so
    # those exact leak surfaces are exercised in a full capture.
    root = tmp_path / "project"
    git_dir = root / ".git"
    sub = git_dir / "modules" / "libfoo"
    (sub / "logs").mkdir(parents=True)
    (root / "README.md").write_text("# p\n", encoding="utf-8")
    (git_dir / "FETCH_HEAD").write_text(
        "abc\tbranch 'main' of https://x-access-token:ghs_FETCHTOK@github.com/o/r\n",
        encoding="utf-8",
    )
    (sub / "config").write_text(
        '[remote "origin"]\n'
        "\turl = https://x-access-token:ghs_SUBCFGTOK@github.com/o/sub\n",
        encoding="utf-8",
    )
    (sub / "FETCH_HEAD").write_text(
        "def\tbranch 'main' of "
        "https://x-access-token:ghs_SUBFETCHTOK@github.com/o/sub\n",
        encoding="utf-8",
    )
    (sub / "logs" / "HEAD").write_text(
        "0 1 t <t@t.dev> 0 +0000\tclone: from "
        "https://x-access-token:ghs_SUBLOGTOK@github.com/o/sub\n",
        encoding="utf-8",
    )
    # A non-credential .git internal must still survive the strip.
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")

    resp = client.get(
        "/api/file/archive",
        params={
            "path": str(root),
            "format": "tar.gz",
            "use_default_excludes": "false",
        },
    )

    assert resp.status_code == 200, resp.text
    names = _tar_members(resp.content)
    assert not any(n.endswith("/.git/FETCH_HEAD") for n in names)
    assert not any("/.git/modules/" in n and n.endswith("/config") for n in names)
    assert not any("/.git/modules/" in n and n.endswith("/FETCH_HEAD") for n in names)
    assert not any("/.git/modules/libfoo/logs/" in n for n in names)
    assert any(n.endswith("/.git/HEAD") for n in names)
    for token in (
        b"ghs_FETCHTOK",
        b"ghs_SUBCFGTOK",
        b"ghs_SUBFETCHTOK",
        b"ghs_SUBLOGTOK",
    ):
        assert token not in resp.content


# =============================================================================
# Archive Tests - tar.gz empty-dir round-trip + per-segment exclude (infra#1444
# L4 / L5)
# =============================================================================


def test_tar_gz_preserves_empty_directories(client, tmp_path):
    # An authored-but-empty directory must round-trip (byte-for-byte capture).
    root = tmp_path / "project"
    (root / "outputs").mkdir(parents=True)  # empty, no files
    (root / "src").mkdir()
    (root / "src" / "main.py").write_text("x = 1\n", encoding="utf-8")

    resp = client.get(
        "/api/file/archive", params={"path": str(root), "format": "tar.gz"}
    )

    assert resp.status_code == 200, resp.text
    with tarfile.open(fileobj=io.BytesIO(resp.content), mode="r:gz") as tar:
        outputs = tar.getmember(f"{root.name}/outputs")
        assert outputs.isdir()


def test_tar_gz_multi_segment_exclude_does_not_cross_slash(client, tmp_path):
    # A '*' in a multi-segment exclude must not cross '/' (gitignore semantics,
    # matching git-delta). '*/secret.txt' drops a depth-2 match but keeps a
    # deeper one.
    root = tmp_path / "project"
    (root / "a").mkdir(parents=True)
    (root / "a" / "secret.txt").write_text("drop\n", encoding="utf-8")
    (root / "a" / "b").mkdir()
    (root / "a" / "b" / "secret.txt").write_text("keep\n", encoding="utf-8")

    resp = client.get(
        "/api/file/archive",
        params={
            "path": str(root),
            "format": "tar.gz",
            "exclude": "*/secret.txt",
        },
    )

    assert resp.status_code == 200, resp.text
    names = _tar_members(resp.content)
    assert f"{root.name}/a/secret.txt" not in names
    assert f"{root.name}/a/b/secret.txt" in names


def test_exact_size_reader_pads_short_and_caps_long():
    """_ExactSizeReader yields EXACTLY the declared size: pad short, cap long."""
    reader = file_router_module._ExactSizeReader
    short = reader(io.BytesIO(b"abc"), 5)
    chunks = []
    while chunk := short.read(2):
        chunks.append(chunk)
    assert b"".join(chunks) == b"abc\x00\x00"
    long = reader(io.BytesIO(b"abcdefgh"), 4)
    assert long.read(100) == b"abcd"
    assert long.read(100) == b""


def test_tar_stream_stays_aligned_when_source_shrinks(tmp_path):
    """A file truncated mid-add must not corrupt the rest of the tar stream.

    Regression for the catch-OSError-and-continue bug: tar.addfile writes the
    header (declared size) before copying the body, so a short read used to
    desync every following member and silently ship a corrupt archive.
    _ExactSizeReader pads the short source so the bytes written always match the
    header and the archive stays fully readable.
    """
    out = tmp_path / "a.tar.gz"
    body2 = b"second member intact"
    with tarfile.open(out, "w:gz") as tar:
        # Member one: header claims 10 bytes but the source only yields 3 (a file
        # truncated after its size was taken). The reader pads to 10.
        info1 = tarfile.TarInfo("one")
        info1.size = 10
        tar.addfile(info1, file_router_module._ExactSizeReader(io.BytesIO(b"abc"), 10))
        info2 = tarfile.TarInfo("two")
        info2.size = len(body2)
        tar.addfile(
            info2, file_router_module._ExactSizeReader(io.BytesIO(body2), len(body2))
        )
    # Full readback must succeed (no ReadError) and member two must be intact.
    with tarfile.open(out, "r:gz") as tar:
        assert tar.getnames() == ["one", "two"]
        member_two = tar.extractfile("two")
        assert member_two is not None
        assert member_two.read() == body2
        member_one = tar.extractfile("one")
        assert member_one is not None
        assert member_one.read() == b"abc" + b"\x00" * 7


def test_git_delta_dir_only_exclude_keeps_same_named_file(client, tmp_path):
    """A 'build/' default exclude drops the build/ dir but KEEPS a file named
    'build' — git-delta must match the tar.gz dir-only carve-out."""
    root = tmp_path / "repo"
    root.mkdir()
    _git(["init"], root)
    # A regular file literally named 'build' must be KEPT...
    (root / "build").write_text("authored marker\n", encoding="utf-8")
    # ...while an actual build/ directory (the default 'build/' exclude) is dropped.
    (root / "sub" / "build").mkdir(parents=True)
    (root / "sub" / "build" / "out.o").write_text("compiled\n", encoding="utf-8")

    resp = client.get(
        "/api/file/archive", params={"path": str(root), "format": "git-delta"}
    )

    assert resp.status_code == 200, resp.text
    patch = resp.content.decode("utf-8")
    assert "diff --git a/build b/build" in patch  # the file is kept
    assert "authored marker" in patch
    assert "sub/build/out.o" not in patch  # the directory is excluded


def test_archive_non_latin1_base_ref_is_percent_encoded(client, tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(["init"], repo)
    _git(["commit", "--allow-empty", "-m", "init"], repo)
    _git(["branch", "功能"], repo)
    (repo / "a.txt").write_text("x\n", encoding="utf-8")

    resp = client.get(
        "/api/file/archive", params={"path": str(repo), "base_ref": "功能"}
    )

    assert resp.status_code == 200, resp.text
    assert resp.headers["x-archive-base-ref"] == quote("功能", safe="")
    assert [p.name for p in tmp_path.iterdir()] == ["repo"]
