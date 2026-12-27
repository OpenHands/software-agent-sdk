"""Tests for pydantic_secrets serialization and validation utilities."""

from base64 import urlsafe_b64encode
from typing import Annotated

import pytest
from pydantic import BaseModel, SecretStr

from openhands.sdk.settings import OpenHandsAgentSettings
from openhands.sdk.utils.cipher import FERNET_TOKEN_PREFIX, Cipher
from openhands.sdk.utils.pydantic_secrets import (
    REDACTED_SECRET_VALUE,
    SecretDecryptionError,
    SecretField,
    cipher_context,
    client_context,
    decrypt_str_with_cipher_or_keep,
    is_redacted_secret,
)


@pytest.fixture
def cipher():
    """Create a cipher for testing."""
    key = urlsafe_b64encode(b"a" * 32).decode("ascii")
    return Cipher(key)


class SecretMapModel(BaseModel):
    values: Annotated[
        dict[str, str], SecretField(undecryptable="keep", keep_unusable=True)
    ]


# ── is_redacted_secret tests ────────────────────────────────────────────


def test_is_redacted_secret_with_redacted_string():
    assert is_redacted_secret(REDACTED_SECRET_VALUE) is True


def test_is_redacted_secret_with_redacted_secretstr():
    assert is_redacted_secret(SecretStr(REDACTED_SECRET_VALUE)) is True


def test_is_redacted_secret_with_normal_string():
    assert is_redacted_secret("sk-test-123") is False


def test_is_redacted_secret_with_normal_secretstr():
    assert is_redacted_secret(SecretStr("sk-test-123")) is False


def test_is_redacted_secret_with_none():
    assert is_redacted_secret(None) is False


# ── SecretField read/write tests ────────────────────────────────────────


def test_secret_field_write_none_returns_none():
    assert SecretField().write(None, {}) is None


def test_secret_field_write_without_context_returns_secretstr():
    secret = SecretStr("sk-test-123")
    result = SecretField().write(secret, None)
    assert isinstance(result, SecretStr)
    assert result.get_secret_value() == "sk-test-123"


def test_secret_field_write_plaintext_mode():
    secret = SecretStr("sk-test-123")
    result = SecretField().write(secret, client_context("plaintext"))
    assert result == "sk-test-123"


def test_secret_field_write_encrypted_mode_with_cipher(cipher):
    secret = SecretStr("sk-test-123")
    result = SecretField().write(secret, client_context("encrypted", cipher))
    assert result != "sk-test-123"
    assert result != REDACTED_SECRET_VALUE
    assert isinstance(result, str)
    decrypted = cipher.decrypt(result)
    assert decrypted is not None
    assert decrypted.get_secret_value() == "sk-test-123"


def test_secret_field_write_encrypted_mode_without_cipher_raises_error():
    secret = SecretStr("sk-test-123")
    with pytest.raises(ValueError, match="no cipher configured"):
        SecretField().write(secret, client_context("encrypted"))


def test_secret_field_write_cipher_context_encrypts(cipher):
    secret = SecretStr("sk-test-123")
    result = SecretField().write(secret, cipher_context(cipher))
    assert result != "sk-test-123"
    decrypted = cipher.decrypt(result)
    assert decrypted is not None
    assert decrypted.get_secret_value() == "sk-test-123"


def test_secret_field_write_plaintext_mode_overrides_cipher(cipher):
    secret = SecretStr("sk-test-123")
    result = SecretField().write(
        secret, {**cipher_context(cipher), **client_context("plaintext")}
    )
    assert result == "sk-test-123"


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(None, id="none"),
        pytest.param("", id="empty_string"),
        pytest.param("   ", id="whitespace_only"),
        pytest.param(REDACTED_SECRET_VALUE, id="redacted_value"),
    ],
)
def test_secret_field_read_missing_value_returns_none(value: str | None):
    assert SecretField().read(value, {}) is None


def test_secret_field_read_string_returns_secretstr():
    result = SecretField().read("sk-test-123", {})
    assert isinstance(result, SecretStr)
    assert result.get_secret_value() == "sk-test-123"


def test_secret_field_read_secretstr_passthrough():
    secret = SecretStr("sk-test-123")
    result = SecretField().read(secret, {})
    assert isinstance(result, SecretStr)
    assert result.get_secret_value() == "sk-test-123"


def test_secret_field_read_with_cipher_decrypts(cipher):
    encrypted = cipher.encrypt(SecretStr("sk-test-123"))
    result = SecretField().read(encrypted, cipher_context(cipher))
    assert isinstance(result, SecretStr)
    assert result.get_secret_value() == "sk-test-123"


def test_secret_field_read_with_cipher_keeps_plaintext(cipher):
    result = SecretField().read("not-encrypted-data", cipher_context(cipher))
    assert isinstance(result, SecretStr)
    assert result.get_secret_value() == "not-encrypted-data"


def test_secret_field_read_with_cipher_malformed_fernet_returns_none(cipher):
    result = SecretField().read(
        f"{FERNET_TOKEN_PREFIX}not-a-valid-token", cipher_context(cipher)
    )
    assert result is None


def test_secret_field_read_with_cipher_wrong_key_returns_none(cipher):
    encrypted = cipher.encrypt(SecretStr("sk-test-123"))
    other_key = urlsafe_b64encode(b"b" * 32).decode("ascii")
    other_cipher = Cipher(other_key)

    assert SecretField().read(encrypted, cipher_context(other_cipher)) is None


def test_secret_field_roundtrip_encrypted_mode(cipher):
    original = SecretStr("sk-test-api-key-12345")
    encrypted = SecretField().write(original, client_context("encrypted", cipher))
    assert encrypted != "sk-test-api-key-12345"

    decrypted = SecretField().read(encrypted, cipher_context(cipher))
    assert decrypted is not None
    assert decrypted.get_secret_value() == "sk-test-api-key-12345"


def test_secret_field_roundtrip_plaintext_mode():
    original = SecretStr("sk-test-api-key-12345")
    plaintext = SecretField().write(original, client_context("plaintext"))
    assert plaintext == "sk-test-api-key-12345"

    result = SecretField().read(plaintext, {})
    assert result is not None
    assert result.get_secret_value() == "sk-test-api-key-12345"


# ── Real Pydantic integration tests ─────────────────────────────────────


def test_real_pydantic_roundtrip_encrypted(cipher):
    """Test encryption via actual Pydantic serialization (not mocks)."""
    from openhands.agent_server.persistence.models import CustomSecret

    # Create with plaintext
    secret = CustomSecret(name="TEST_KEY", secret=SecretStr("my-secret-value"))

    # Serialize with encrypted context (real model_dump call)
    data = secret.model_dump(mode="json", context=client_context("encrypted", cipher))

    # Verify encrypted (not plaintext, not redacted)
    assert data["secret"] != "my-secret-value"
    assert data["secret"] != REDACTED_SECRET_VALUE
    assert isinstance(data["secret"], str)

    # Validate (decrypt) with cipher context (real model_validate call)
    restored = CustomSecret.model_validate(data, context=cipher_context(cipher))
    assert restored.secret is not None
    assert restored.secret.get_secret_value() == "my-secret-value"


def test_real_pydantic_roundtrip_plaintext():
    """Test plaintext via actual Pydantic serialization (not mocks)."""
    from openhands.agent_server.persistence.models import CustomSecret

    # Create with plaintext
    secret = CustomSecret(name="TEST_KEY", secret=SecretStr("my-secret-value"))

    # Serialize with plaintext context
    data = secret.model_dump(mode="json", context=client_context("plaintext"))

    # Verify plaintext
    assert data["secret"] == "my-secret-value"

    # Validate (no cipher - just wraps in SecretStr)
    restored = CustomSecret.model_validate(data)
    assert restored.secret is not None
    assert restored.secret.get_secret_value() == "my-secret-value"


def test_real_pydantic_redacted_mode():
    """Test redaction via actual Pydantic serialization (default behavior)."""
    from openhands.agent_server.persistence.models import CustomSecret

    # Create with plaintext
    secret = CustomSecret(name="TEST_KEY", secret=SecretStr("my-secret-value"))

    # Serialize without context (default = redacted)
    data = secret.model_dump(mode="json")

    # Verify redacted - Pydantic returns SecretStr repr for json mode
    # which is "**********" (the default SecretStr repr)
    assert data["secret"] == REDACTED_SECRET_VALUE


def test_real_pydantic_nested_secrets_roundtrip(cipher):
    """Test encryption of nested secrets in Secrets model."""
    from openhands.agent_server.persistence.models import CustomSecret, Secrets

    # Create Secrets with multiple custom secrets
    secrets = Secrets(
        custom_secrets={
            "API_KEY": CustomSecret(
                name="API_KEY", secret=SecretStr("sk-123"), description="API key"
            ),
            "DB_PASS": CustomSecret(
                name="DB_PASS",
                secret=SecretStr("password123"),
                description="DB password",
            ),
        }
    )

    # Serialize with cipher (encrypts all secrets)
    data = secrets.model_dump(mode="json", context=cipher_context(cipher))

    # Verify all secrets are encrypted
    for name in ["API_KEY", "DB_PASS"]:
        assert data["custom_secrets"][name]["secret"] not in [
            "sk-123",
            "password123",
            REDACTED_SECRET_VALUE,
        ]

    # Validate (decrypt) all secrets
    restored = Secrets.model_validate(data, context=cipher_context(cipher))
    assert restored.custom_secrets["API_KEY"].secret is not None
    assert restored.custom_secrets["API_KEY"].secret.get_secret_value() == "sk-123"
    assert restored.custom_secrets["DB_PASS"].secret is not None
    assert restored.custom_secrets["DB_PASS"].secret.get_secret_value() == "password123"


def test_real_pydantic_persisted_settings_roundtrip(cipher):
    """Test PersistedSettings serialization with encrypted LLM api_key.

    This tests the primary use case: full PersistedSettings with
    agent_settings.llm.api_key encrypted and round-tripped.
    """
    from openhands.agent_server.persistence.models import PersistedSettings

    # Create settings with secret
    settings = PersistedSettings()
    assert isinstance(settings.agent_settings, OpenHandsAgentSettings)
    settings.agent_settings.llm.api_key = SecretStr("sk-test-key-12345")

    # Serialize with cipher
    data = settings.model_dump(mode="json", context=cipher_context(cipher))
    encrypted_key = data["agent_settings"]["llm"]["api_key"]

    # Should be encrypted (not plaintext, not redacted)
    assert encrypted_key != "sk-test-key-12345"
    assert encrypted_key != REDACTED_SECRET_VALUE

    # Deserialize (decrypt)
    restored = PersistedSettings.model_validate(data, context=cipher_context(cipher))
    assert isinstance(restored.agent_settings, OpenHandsAgentSettings)
    restored_key = restored.agent_settings.llm.api_key
    assert restored_key is not None
    assert isinstance(restored_key, SecretStr)
    assert restored_key.get_secret_value() == "sk-test-key-12345"


# ── decrypt_str_with_cipher_or_keep / SecretField map tests ─────────────


def test_decrypt_str_with_cipher_or_keep_decrypts_fernet_token(cipher):
    encrypted = cipher.encrypt(SecretStr("plaintext-value"))
    assert encrypted is not None
    assert (
        decrypt_str_with_cipher_or_keep(cipher, encrypted, description="x")
        == "plaintext-value"
    )


def test_decrypt_str_with_cipher_or_keep_passes_through_non_string(cipher):
    assert decrypt_str_with_cipher_or_keep(cipher, 42, description="x") == 42
    assert decrypt_str_with_cipher_or_keep(cipher, None, description="x") is None
    assert decrypt_str_with_cipher_or_keep(
        cipher, {"nested": "dict"}, description="x"
    ) == {"nested": "dict"}


def test_decrypt_str_with_cipher_or_keep_passes_through_legacy_plaintext(cipher):
    assert (
        decrypt_str_with_cipher_or_keep(cipher, "sk-plaintext", description="x")
        == "sk-plaintext"
    )


def test_decrypt_str_with_cipher_or_keep_warns_on_undecryptable(cipher, caplog):
    bogus = "gAAAAA" + ("x" * 80)
    with caplog.at_level("WARNING"):
        result = decrypt_str_with_cipher_or_keep(cipher, bogus, description="ACP env")
    assert result == bogus
    assert any("could not be decrypted" in r.message for r in caplog.records)
    assert any("ACP env" in r.message for r in caplog.records)


def test_secret_field_map_decrypts_each_value(cipher):
    encrypted_a = cipher.encrypt(SecretStr("alpha"))
    encrypted_b = cipher.encrypt(SecretStr("beta"))

    result = SecretMapModel.model_validate(
        {"values": {"A": encrypted_a, "B": encrypted_b}},
        context=cipher_context(cipher),
    )

    assert result.values == {"A": "alpha", "B": "beta"}


def test_secret_field_map_without_cipher_keeps_values():
    payload = {"A": "ciphertext-shaped-but-no-cipher-to-decrypt"}
    result = SecretMapModel.model_validate({"values": payload})
    assert result.values == payload


def test_secret_field_strict_raises_on_wrong_cipher(cipher):
    token = cipher.encrypt(SecretStr("sk-test-123"))
    wrong = Cipher("another-key")

    assert SecretField().read(token, cipher_context(wrong)) is None
    with pytest.raises(SecretDecryptionError) as exc_info:
        SecretField().read(token, cipher_context(wrong, strict=True))
    assert FERNET_TOKEN_PREFIX not in str(exc_info.value)


def test_secret_field_map_strict_raises_on_wrong_cipher(cipher):
    token = cipher.encrypt(SecretStr("env-value"))
    wrong = Cipher("another-key")
    value = {"API_TOKEN": token, "PLAIN": "kept"}

    lenient = SecretMapModel.model_validate(
        {"values": value}, context=cipher_context(wrong)
    )
    assert lenient.values == value

    with pytest.raises(SecretDecryptionError) as exc_info:
        SecretMapModel.model_validate(
            {"values": value}, context=cipher_context(wrong, strict=True)
        )
    assert FERNET_TOKEN_PREFIX not in str(exc_info.value)

    ok = SecretMapModel.model_validate(
        {"values": value}, context=cipher_context(cipher, strict=True)
    )
    assert ok.values == {"API_TOKEN": "env-value", "PLAIN": "kept"}


def test_strict_decrypt_accepts_a_previous_key():
    token = Cipher("old-key").encrypt(SecretStr("sk-test-123"))
    rotated = Cipher("new-key", previous_keys=["old-key"])
    context = cipher_context(rotated, strict=True)

    result = SecretField().read(token, context)
    assert result is not None
    assert result.get_secret_value() == "sk-test-123"

    mapped = SecretMapModel.model_validate({"values": {"T": token}}, context=context)
    assert mapped.values == {"T": "sk-test-123"}


def test_strict_decrypt_error_names_previous_keys():
    token = Cipher("old-key").encrypt(SecretStr("sk-test-123"))
    context = cipher_context(Cipher("new-key"), strict=True)
    with pytest.raises(SecretDecryptionError, match="OH_PREVIOUS_SECRET_KEYS"):
        SecretField().read(token, context)


def test_secret_field_rotates_a_token_under_a_previous_key():
    old_token = Cipher("old-key").encrypt(SecretStr("sk-test-123"))
    assert old_token is not None
    rotated = Cipher("new-key", previous_keys=["old-key"])

    out = SecretField().write(SecretStr(old_token), cipher_context(rotated))
    assert isinstance(out, str)
    assert out != old_token
    assert Cipher("new-key").try_decrypt_str(out) == "sk-test-123"
    assert SecretField().write(SecretStr(out), cipher_context(rotated)) == out
