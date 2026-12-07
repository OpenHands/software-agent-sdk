import pytest
from pydantic import SecretStr

from openhands.agent_server.auth import (
    CredentialKind,
    auth_enabled,
    authenticate,
    primary_session_api_key,
)
from openhands.agent_server.config import Config
from openhands.sdk.utils.internal_credential import internal_credential_headers


def test_no_credentials_configured_authenticates_everyone_as_anonymous():
    principal = authenticate(Config(session_api_keys=[]), None)

    assert principal is not None
    assert principal.kind is CredentialKind.ANONYMOUS


def test_valid_session_key_is_authenticated():
    config = Config(session_api_keys=["old", "new"])

    principal = authenticate(config, None, "new")

    assert principal is not None
    assert principal.kind is CredentialKind.SESSION_API_KEY


@pytest.mark.parametrize("session_api_keys", [[], ["secret"]])
def test_internal_credential_is_its_own_principal_kind(session_api_keys):
    internal = internal_credential_headers()["X-Session-API-Key"]

    principal = authenticate(Config(session_api_keys=session_api_keys), internal)

    assert principal is not None
    assert principal.kind is CredentialKind.INTERNAL


@pytest.mark.parametrize("presented", [(), (None,), ("",), ("wrong",), (None, "x")])
def test_missing_or_wrong_key_is_rejected_when_keys_are_configured(presented):
    assert authenticate(Config(session_api_keys=["secret"]), *presented) is None


@pytest.mark.parametrize(
    ("config", "expected"),
    [
        (Config(session_api_keys=[]), False),
        (Config(session_api_keys=["k"]), True),
        (Config(deferred_init=True, secret_key=SecretStr("bootstrap")), True),
        (Config(deferred_init=False, secret_key=SecretStr("bootstrap")), False),
    ],
)
def test_auth_enabled_means_any_credential_method_is_configured(config, expected):
    assert auth_enabled(config) is expected


def test_primary_session_api_key_is_first_key_or_none():
    assert primary_session_api_key(Config(session_api_keys=["a", "b"])) == "a"
    assert primary_session_api_key(Config(session_api_keys=[])) is None
