"""Tests that unhandled exceptions return a correlation ``error_id``.

The ``error_id`` is included in both the 500 response body and the server-side
log line (which carries the full traceback), so an otherwise opaque 500 a caller
receives can be matched to its traceback in the server logs.
"""

import errno

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from openhands.agent_server.api import _add_exception_handlers
from openhands.agent_server.conversation_lease import ConversationOwnershipLostError
from openhands.agent_server.exceptions import CredentialBindingActivationRequired


@pytest.fixture
def app_with_failing_route():
    app = FastAPI()
    _add_exception_handlers(app)

    @app.get("/boom")
    async def boom():
        raise RuntimeError("kaboom")

    return app


def test_unhandled_exception_returns_error_id(app_with_failing_route):
    # raise_server_exceptions=False so the registered handler's JSONResponse is
    # returned instead of the exception being re-raised into the test.
    client = TestClient(app_with_failing_route, raise_server_exceptions=False)
    response = client.get("/boom")

    assert response.status_code == 500
    body = response.json()
    assert body["detail"] == "Internal Server Error"
    error_id = body.get("error_id")
    assert isinstance(error_id, str)
    assert len(error_id) == 32  # uuid4().hex


def test_error_id_is_unique_per_request(app_with_failing_route):
    client = TestClient(app_with_failing_route, raise_server_exceptions=False)
    first = client.get("/boom").json()["error_id"]
    second = client.get("/boom").json()["error_id"]
    assert first != second


def test_credential_binding_activation_required_is_retryable():
    app = FastAPI()
    _add_exception_handlers(app)

    @app.get("/conversation")
    async def conversation():
        raise CredentialBindingActivationRequired(
            "credential_binding_activation_required"
        )

    response = TestClient(app, raise_server_exceptions=False).get("/conversation")

    assert response.status_code == 409
    assert response.json() == {
        "detail": "credential_binding_activation_required",
        "retryable": True,
    }


def test_conversation_ownership_lost_is_conflict(tmp_path):
    app = FastAPI()
    _add_exception_handlers(app)

    @app.patch("/conversation")
    async def conversation():
        raise ConversationOwnershipLostError(
            conversation_dir=tmp_path, owner_instance_id="stale", generation=1
        )

    client = TestClient(app, raise_server_exceptions=False)
    response = client.patch("/conversation")

    assert response.status_code == 409
    assert "owned by another agent server instance" in response.json()["detail"]


def _caused_by_full_storage() -> RuntimeError:
    error = RuntimeError("could not save")
    error.__cause__ = OSError(errno.ENOSPC, "No space left on device")
    return error


@pytest.mark.parametrize(
    "error",
    [
        OSError(errno.ENOSPC, "No space left on device"),
        OSError(errno.EDQUOT, "Disk quota exceeded"),
        _caused_by_full_storage(),
        ExceptionGroup("grouped", [OSError(errno.ENOSPC, "No space left on device")]),
    ],
    ids=["enospc", "edquot", "cause", "group"],
)
def test_full_storage_is_insufficient_storage(error):
    app = FastAPI()
    _add_exception_handlers(app)

    @app.post("/write")
    async def write():
        raise error

    response = TestClient(app, raise_server_exceptions=False).post("/write")

    assert response.status_code == 507
    body = response.json()
    assert body["detail"].startswith("Insufficient storage")
    assert len(body["error_id"]) == 32


def test_other_os_errors_stay_internal_server_errors():
    app = FastAPI()
    _add_exception_handlers(app)

    @app.post("/write")
    async def write():
        raise OSError(errno.EIO, "Input/output error")

    response = TestClient(app, raise_server_exceptions=False).post("/write")

    assert response.status_code == 500
    assert response.json()["detail"] == "Internal Server Error"
