"""Tests for workspace_router.py – the conversation workspace static server."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openhands.agent_server.api import add_domain_error_handler
from openhands.agent_server.config import Config
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.dependencies import get_conversation_service
from openhands.agent_server.server_context import get_server_context
from openhands.agent_server.workspace_router import (
    conversation_workspace_url_path,
    workspace_router,
)
from openhands.sdk.workspace import LocalWorkspace


@pytest.fixture
def client_factory(tmp_path):
    """Build a TestClient whose conversation service points at ``tmp_path``."""

    def _build(
        *,
        conversation_id: UUID,
        workspace_dir=None,
        workspace_root=None,
        workspace=None,
    ) -> TestClient:
        app = FastAPI()
        add_domain_error_handler(app)
        app.include_router(workspace_router, prefix="/api")

        ws = workspace_dir if workspace_dir is not None else tmp_path
        conversation = SimpleNamespace(
            workspace=workspace or LocalWorkspace(working_dir=str(ws))
        )

        conversation_service = AsyncMock(spec=ConversationService)

        async def _get_conversation(cid: UUID):
            return conversation if cid == conversation_id else None

        conversation_service.get_conversation.side_effect = _get_conversation
        app.dependency_overrides[get_conversation_service] = lambda: (
            conversation_service
        )
        config = Config(
            workspace_root=workspace_root or tmp_path,
            conversations_path=tmp_path / "state" / "conversations",
            bash_events_dir=tmp_path / "state" / "bash_events",
        )
        app.dependency_overrides[get_server_context] = lambda: SimpleNamespace(
            config=config,
            stores=SimpleNamespace(
                profile_dir=tmp_path / "state" / "profiles",
                workspace_dir=tmp_path / "state" / "workspace",
            ),
        )
        return TestClient(app, raise_server_exceptions=False)

    return _build


def test_url_path_helper_includes_conversation_id():
    cid = uuid4()
    assert conversation_workspace_url_path(cid) == (
        f"/api/conversations/{cid}/workspace/"
    )


def test_serve_file_at_workspace_root(client_factory, tmp_path):
    cid = uuid4()
    (tmp_path / "hello.txt").write_text("hi from workspace")
    client = client_factory(conversation_id=cid)

    resp = client.get(f"/api/conversations/{cid}/workspace/hello.txt")

    assert resp.status_code == 200
    assert resp.text == "hi from workspace"


def test_serve_file_in_subdirectory_with_inferred_content_type(
    client_factory, tmp_path
):
    cid = uuid4()
    nested = tmp_path / "reports"
    nested.mkdir()
    (nested / "report.html").write_text("<h1>ok</h1>")
    client = client_factory(conversation_id=cid)

    resp = client.get(f"/api/conversations/{cid}/workspace/reports/report.html")

    assert resp.status_code == 200
    assert resp.text == "<h1>ok</h1>"
    assert resp.headers["content-type"].startswith("text/html")


def test_root_serves_index_html_when_present(client_factory, tmp_path):
    cid = uuid4()
    (tmp_path / "index.html").write_text("<title>root</title>")
    client = client_factory(conversation_id=cid)

    resp_no_slash = client.get(
        f"/api/conversations/{cid}/workspace", follow_redirects=False
    )
    # FastAPI's default redirect_slashes points the no-trailing-slash form
    # at the trailing-slash form, but our endpoint is registered without a
    # trailing slash, so this should hit the route directly.
    assert resp_no_slash.status_code == 200
    assert resp_no_slash.text == "<title>root</title>"


def test_directory_serves_index_html(client_factory, tmp_path):
    cid = uuid4()
    sub = tmp_path / "site"
    sub.mkdir()
    (sub / "index.html").write_text("<title>sub</title>")
    client = client_factory(conversation_id=cid)

    resp = client.get(f"/api/conversations/{cid}/workspace/site/")
    assert resp.status_code == 200
    assert resp.text == "<title>sub</title>"


def test_directory_without_index_returns_404(client_factory, tmp_path):
    cid = uuid4()
    (tmp_path / "site").mkdir()
    client = client_factory(conversation_id=cid)

    resp = client.get(f"/api/conversations/{cid}/workspace/site/")
    assert resp.status_code == 404


def test_missing_file_returns_404(client_factory, tmp_path):
    cid = uuid4()
    client = client_factory(conversation_id=cid)

    resp = client.get(f"/api/conversations/{cid}/workspace/missing.txt")
    assert resp.status_code == 404


def test_path_traversal_is_rejected(client_factory, tmp_path):
    cid = uuid4()
    # Place a sibling file outside the workspace dir
    outside = tmp_path.parent / "outside.txt"
    outside.write_text("secret")

    workspace = tmp_path / "ws"
    workspace.mkdir()
    client = client_factory(conversation_id=cid, workspace_dir=workspace)

    # ``../outside.txt`` would escape the workspace root.
    resp = client.get(
        f"/api/conversations/{cid}/workspace/../outside.txt",
        # Don't let the test client normalize ".." away before sending.
        follow_redirects=False,
    )
    # Either the URL never reaches our handler (Starlette/HTTPX may strip
    # ".." segments) or our handler rejects it explicitly. Both outcomes
    # mean the secret file was *not* served.
    assert resp.status_code in {400, 404}
    assert "secret" not in resp.text


def test_unknown_conversation_returns_404(client_factory, tmp_path):
    cid = uuid4()
    other = uuid4()
    client = client_factory(conversation_id=cid)

    resp = client.get(f"/api/conversations/{other}/workspace/anything.txt")
    assert resp.status_code == 404


def test_symlink_pointing_outside_workspace_is_rejected(client_factory, tmp_path):
    """A symlink whose target sits outside the workspace must not be served."""
    cid = uuid4()
    outside = tmp_path.parent / "secret.txt"
    outside.write_text("secret data")

    workspace = tmp_path / "ws"
    workspace.mkdir()
    symlink = workspace / "link"
    symlink.symlink_to(outside)

    client = client_factory(conversation_id=cid, workspace_dir=workspace)

    resp = client.get(f"/api/conversations/{cid}/workspace/link")

    # ``resolve()`` follows the symlink, so the resolved path lands outside
    # the workspace root and the handler rejects it.
    assert resp.status_code == 400
    assert "secret data" not in resp.text


def test_symlink_pointing_inside_workspace_is_served(client_factory, tmp_path):
    """A symlink whose target stays inside the workspace is still served."""
    cid = uuid4()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    target = workspace / "real.txt"
    target.write_text("hello via symlink")
    link = workspace / "alias.txt"
    link.symlink_to(target)

    client = client_factory(conversation_id=cid, workspace_dir=workspace)

    resp = client.get(f"/api/conversations/{cid}/workspace/alias.txt")
    assert resp.status_code == 200
    assert resp.text == "hello via symlink"


def test_non_local_workspace_returns_404(client_factory):
    """A conversation backed by a non-local workspace cannot be served."""
    from openhands.sdk.workspace.remote.base import RemoteWorkspace

    cid = uuid4()
    client = client_factory(
        conversation_id=cid,
        workspace=RemoteWorkspace(
            host="https://example.invalid", working_dir="/workspace"
        ),
    )

    resp = client.get(f"/api/conversations/{cid}/workspace/anything.txt")

    assert resp.status_code == 404
    assert "not local" in resp.json()["detail"].lower()


@pytest.mark.parametrize("url_path", ["site/", "site", ""])
def test_symlinked_index_html_outside_workspace_is_rejected(
    client_factory, tmp_path, url_path
):
    """A directory's ``index.html`` symlinked outside the workspace is not served."""
    cid = uuid4()
    outside = tmp_path / "outside.html"
    outside.write_text("secret data")

    workspace = tmp_path / "ws"
    index_dir = workspace / "site" if url_path else workspace
    index_dir.mkdir(parents=True)
    (index_dir / "index.html").symlink_to(outside)

    client = client_factory(conversation_id=cid, workspace_dir=workspace)

    suffix = f"/{url_path}" if url_path else ""
    resp = client.get(
        f"/api/conversations/{cid}/workspace{suffix}", follow_redirects=False
    )
    assert resp.status_code == 400
    assert "secret data" not in resp.text


def test_conversation_outside_the_root_is_refused_in_plain_words(
    client_factory, tmp_path
):
    cid = uuid4()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "notes.txt").write_text("private")
    root = tmp_path / "root"
    root.mkdir()
    client = client_factory(
        conversation_id=cid, workspace_dir=elsewhere, workspace_root=root
    )

    resp = client.get(f"/api/conversations/{cid}/workspace/notes.txt")

    assert resp.status_code == 403
    assert resp.json()["detail"] == (
        "This conversation runs outside the workspace folder, so its files "
        "can't be shown here"
    )


def test_server_state_inside_the_root_is_refused(client_factory, tmp_path):
    cid = uuid4()
    saved = tmp_path / "state" / "conversations" / "meta.json"
    saved.parent.mkdir(parents=True)
    saved.write_text("{}")
    client = client_factory(conversation_id=cid)

    resp = client.get(
        f"/api/conversations/{cid}/workspace/state/conversations/meta.json"
    )

    assert resp.status_code == 403
    assert "private to the server" in resp.json()["detail"]


def test_serving_a_file_never_wakes_the_conversation(client_factory, tmp_path):
    """The saved record names the folder, so a reader can't wake an idle run."""
    cid = uuid4()
    (tmp_path / "page.html").write_text("<p>hi</p>")
    client = client_factory(conversation_id=cid)
    conversation_service = client.app.dependency_overrides[  # type: ignore[attr-defined]
        get_conversation_service
    ]()

    resp = client.get(f"/api/conversations/{cid}/workspace/page.html")

    assert resp.status_code == 200
    conversation_service.get_event_service.assert_not_awaited()
