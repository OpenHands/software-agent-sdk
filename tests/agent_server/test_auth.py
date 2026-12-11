import pytest
from pydantic import SecretStr

from openhands.agent_server.auth import (
    CredentialKind,
    auth_enabled,
    authenticate,
    primary_session_api_key,
)
from openhands.agent_server.config import Config
from openhands.agent_server.session_key_hash import hash_session_api_key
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


def test_key_whose_hash_is_configured_is_authenticated():
    config = Config(
        session_api_keys=[], session_api_key_hashes=[hash_session_api_key("s")]
    )

    principal = authenticate(config, None, "s")

    assert principal is not None
    assert principal.kind is CredentialKind.SESSION_API_KEY


@pytest.mark.parametrize("presented", [None, "", "wrong", hash_session_api_key("s")])
def test_wrong_key_or_the_hash_itself_is_rejected_when_only_hashes_are_configured(
    presented,
):
    config = Config(
        session_api_keys=[], session_api_key_hashes=[hash_session_api_key("s")]
    )

    assert authenticate(config, presented) is None


def test_hashes_count_as_a_configured_credential():
    config = Config(
        session_api_keys=[], session_api_key_hashes=[hash_session_api_key("s")]
    )

    assert auth_enabled(config) is True
    assert authenticate(config) is None


def test_plaintext_and_hashed_keys_are_both_accepted_when_mixed():
    config = Config(
        session_api_keys=["plain"],
        session_api_key_hashes=[hash_session_api_key("hashed")],
    )

    assert authenticate(config, "plain") is not None
    assert authenticate(config, "hashed") is not None
    assert authenticate(config, "other") is None


def test_hashes_never_become_a_session_key_or_an_encryption_key(monkeypatch):
    monkeypatch.delenv("OH_SECRET_KEY", raising=False)
    monkeypatch.delenv("SESSION_API_KEY", raising=False)
    monkeypatch.delenv("OH_SESSION_API_KEYS_0", raising=False)
    config = Config(session_api_key_hashes=[hash_session_api_key("s")])

    assert config.secret_key is None
    assert config.cipher is None
    assert primary_session_api_key(config) is None
