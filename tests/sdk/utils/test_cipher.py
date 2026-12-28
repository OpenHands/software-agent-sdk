"""Tests for the Cipher utility class."""

import hashlib
from base64 import b64encode, urlsafe_b64encode

import pytest
from cryptography.fernet import Fernet
from pydantic import SecretStr

from openhands.sdk.utils.cipher import FERNET_TOKEN_PREFIX, Cipher, has_fernet_layout


def test_cipher_encrypt_decrypt():
    """Test basic encryption and decryption functionality."""
    # Generate a proper Fernet key
    key = urlsafe_b64encode(b"a" * 32).decode("ascii")
    cipher = Cipher(key)

    secret = SecretStr("my-secret-api-key")

    # Test encryption
    encrypted = cipher.encrypt(secret)
    assert encrypted is not None
    assert encrypted != secret.get_secret_value()
    assert isinstance(encrypted, str)

    # Test decryption
    decrypted = cipher.decrypt(encrypted)
    assert decrypted is not None
    assert decrypted.get_secret_value() == secret.get_secret_value()


def test_cipher_accepts_secret_keys_with_standard_base64_derived_chars():
    key = "a" * 64
    derived = b64encode(hashlib.sha256(key.encode()).digest()).decode("ascii")
    assert "+" in derived or "/" in derived

    cipher = Cipher(key)
    encrypted = cipher.encrypt(SecretStr("profile-api-key"))

    assert encrypted is not None
    decrypted = cipher.decrypt(encrypted)
    assert decrypted is not None
    assert decrypted.get_secret_value() == "profile-api-key"


def test_cipher_decrypts_tokens_created_with_legacy_standard_base64_derivation():
    key = "a" * 64
    digest = hashlib.sha256(key.encode()).digest()
    legacy_text_key = b64encode(digest).decode("ascii")
    assert "+" in legacy_text_key or "/" in legacy_text_key

    # Older cryptography accepted the SDK's standard-base64 Fernet key text.
    # Fernet uses the decoded 32 bytes; URL-safe text for those same bytes must
    # continue decrypting already persisted profile/settings secrets.
    legacy_token = Fernet(urlsafe_b64encode(digest)).encrypt(b"profile-api-key")

    decrypted = Cipher(key).decrypt(legacy_token.decode("ascii"))

    assert decrypted is not None
    assert decrypted.get_secret_value() == "profile-api-key"


def test_cipher_rotation_accepts_previous_key_with_standard_base64_chars():
    old_key = "a" * 64
    token = Cipher(old_key).encrypt(SecretStr("profile-api-key"))
    assert token is not None

    rotated = Cipher("new-key", previous_keys=[old_key])

    assert rotated.try_decrypt_str(token) == "profile-api-key"
    new_token = rotated.rotate(token)
    assert new_token is not None and new_token != token
    assert Cipher("new-key").try_decrypt_str(new_token) == "profile-api-key"


def test_cipher_encrypt_none():
    """Test that encrypting None returns None."""
    key = urlsafe_b64encode(b"a" * 32).decode("ascii")
    cipher = Cipher(key)

    result = cipher.encrypt(None)
    assert result is None


def test_cipher_decrypt_none():
    """Test that decrypting None returns None."""
    key = urlsafe_b64encode(b"a" * 32).decode("ascii")
    cipher = Cipher(key)

    result = cipher.decrypt(None)
    assert result is None


def test_cipher_decrypt_invalid_data():
    """Test that decrypting invalid data returns None and logs warning."""
    key = urlsafe_b64encode(b"a" * 32).decode("ascii")
    cipher = Cipher(key)

    # Test with completely invalid data
    result = cipher.decrypt("invalid-encrypted-data")
    assert result is None

    # Test with malformed base64
    result = cipher.decrypt("not-base64!")
    assert result is None


def test_cipher_decrypt_wrong_key():
    """Test that decrypting with wrong key returns None and logs warning."""
    # Create two different keys
    key1 = urlsafe_b64encode(b"a" * 32).decode("ascii")
    key2 = urlsafe_b64encode(b"b" * 32).decode("ascii")

    cipher1 = Cipher(key1)
    cipher2 = Cipher(key2)

    secret = SecretStr("test-secret")

    # Encrypt with first cipher
    encrypted = cipher1.encrypt(secret)
    assert encrypted is not None

    # Try to decrypt with second cipher (wrong key)
    result = cipher2.decrypt(encrypted)
    assert result is None


def test_cipher_fernet_caching():
    """Test that Fernet instance is cached properly."""
    key = urlsafe_b64encode(b"a" * 32).decode("ascii")
    cipher = Cipher(key)

    # Get Fernet instance twice
    fernet1 = cipher._get_fernet()
    fernet2 = cipher._get_fernet()

    # Should be the same instance (cached)
    assert fernet1 is fernet2
    assert isinstance(fernet1, Fernet)


def test_cipher_with_real_fernet_key():
    """Test cipher with a real Fernet-generated key."""
    # Generate a proper Fernet key
    fernet_key = Fernet.generate_key()
    key = fernet_key.decode("ascii")

    cipher = Cipher(key)
    secret = SecretStr("test-api-key-12345")

    # Test round-trip encryption/decryption
    encrypted = cipher.encrypt(secret)
    decrypted = cipher.decrypt(encrypted)

    assert decrypted is not None
    assert decrypted.get_secret_value() == secret.get_secret_value()


def test_cipher_multiple_encryptions_different():
    """Test that multiple encryptions of the same value produce different results."""
    key = urlsafe_b64encode(b"a" * 32).decode("ascii")
    cipher = Cipher(key)

    secret = SecretStr("same-secret")

    # Encrypt the same secret multiple times
    encrypted1 = cipher.encrypt(secret)
    encrypted2 = cipher.encrypt(secret)

    # Results should be different (due to Fernet's built-in randomness)
    assert encrypted1 != encrypted2

    # But both should decrypt to the same value
    decrypted1 = cipher.decrypt(encrypted1)
    decrypted2 = cipher.decrypt(encrypted2)

    assert decrypted1 is not None
    assert decrypted2 is not None

    assert decrypted1.get_secret_value() == secret.get_secret_value()
    assert decrypted2.get_secret_value() == secret.get_secret_value()


def test_cipher_empty_string():
    """Test encryption/decryption of empty string."""
    key = urlsafe_b64encode(b"a" * 32).decode("ascii")
    cipher = Cipher(key)

    secret = SecretStr("")

    encrypted = cipher.encrypt(secret)
    assert encrypted is not None
    assert encrypted != ""

    decrypted = cipher.decrypt(encrypted)
    assert decrypted is not None
    assert decrypted.get_secret_value() == ""


def test_cipher_unicode_content():
    """Test encryption/decryption of unicode content."""
    key = urlsafe_b64encode(b"a" * 32).decode("ascii")
    cipher = Cipher(key)

    secret = SecretStr("🔐 Secret with émojis and ñoñ-ASCII chars! 中文")

    encrypted = cipher.encrypt(secret)
    decrypted = cipher.decrypt(encrypted)

    assert decrypted is not None
    assert decrypted.get_secret_value() == secret.get_secret_value()


def test_cipher_long_content():
    """Test encryption/decryption of long content."""
    key = urlsafe_b64encode(b"a" * 32).decode("ascii")
    cipher = Cipher(key)

    # Create a long secret (1KB)
    long_secret = "x" * 1024
    secret = SecretStr(long_secret)

    encrypted = cipher.encrypt(secret)
    decrypted = cipher.decrypt(encrypted)

    assert decrypted is not None
    assert decrypted.get_secret_value() == long_secret


def test_cipher_decrypts_with_previous_key_and_encrypts_with_current():
    old = Cipher("old-key")
    token = old.encrypt(SecretStr("value"))
    assert token is not None

    rotated = Cipher("new-key", previous_keys=["old-key"])
    decrypted = rotated.decrypt(token)
    assert decrypted is not None
    assert decrypted.get_secret_value() == "value"
    assert rotated.try_decrypt_str(token) == "value"
    assert not rotated.is_current(token)

    fresh = rotated.encrypt(SecretStr("value"))
    assert fresh is not None
    assert rotated.is_current(fresh)
    # A new token is under the new key only: the old key cannot read it.
    assert old.decrypt(fresh) is None
    assert Cipher("new-key").try_decrypt_str(fresh) == "value"


def test_cipher_rotate():
    token = Cipher("old-key").encrypt(SecretStr("value"))
    assert token is not None
    rotated = Cipher("new-key", previous_keys=["older-key", "old-key"])

    new_token = rotated.rotate(token)
    assert new_token is not None and new_token != token
    assert rotated.is_current(new_token)
    # After rotation the previous key is no longer needed.
    assert Cipher("new-key").try_decrypt_str(new_token) == "value"
    # A token already under the current key is returned unchanged.
    assert rotated.rotate(new_token) == new_token
    # No configured key can decrypt it: nothing to rotate to.
    assert Cipher("new-key", previous_keys=["other"]).rotate(token) is None


def test_cipher_without_the_old_key_cannot_decrypt():
    token = Cipher("old-key").encrypt(SecretStr("value"))
    assert token is not None
    cipher = Cipher("new-key", previous_keys=["unrelated"])
    assert cipher.decrypt(token) is None
    assert cipher.try_decrypt_str(token) is None


def test_cipher_previous_keys_drop_blanks_and_the_current_key():
    cipher = Cipher("k", previous_keys=["", "  ", "k", "a", "a", "b"])
    assert cipher.previous_keys == ("a", "b")


def _starts_like_a_token(raw_length: int) -> str:
    """URL-safe base64 of ``raw_length`` bytes that begins with the Fernet
    version byte, so the text starts with the token prefix."""
    return urlsafe_b64encode(b"\x80" + bytes(raw_length - 1)).decode("ascii")


@pytest.mark.parametrize("plaintext_length", [0, 15, 16, 1000])
def test_has_fernet_layout_accepts_what_the_cipher_writes(plaintext_length):
    token = Cipher("a-key").encrypt(SecretStr("x" * plaintext_length))

    assert token is not None
    assert has_fernet_layout(token)


def test_has_fernet_layout_accepts_a_token_under_another_key():
    token = Fernet(Fernet.generate_key()).encrypt(b"their-value").decode("ascii")

    assert has_fernet_layout(token)


@pytest.mark.parametrize(
    "alter",
    [
        lambda token: token[:40] + "\u00e9" + token[40:],
        lambda token: token + "\u00a0",
        lambda token: token[:50] + "\u200b" + token[50:],
    ],
    ids=["e-acute-inside", "no-break-space-appended", "zero-width-space-inside"],
)
def test_has_fernet_layout_accepts_a_token_the_cipher_still_reads(alter):
    """The cipher skips what is outside the base64 alphabet, so it still
    reads such a token: it is an encrypted value."""
    cipher = Cipher("a-key")
    token = cipher.encrypt(SecretStr("value"))
    assert token is not None
    altered = alter(token)

    assert cipher.try_decrypt_str(altered) == "value"
    assert has_fernet_layout(altered)


@pytest.mark.parametrize(
    "value",
    [
        "",
        "plain-value",
        FERNET_TOKEN_PREFIX,
        FERNET_TOKEN_PREFIX + "tenant",
        FERNET_TOKEN_PREFIX + "B",
        FERNET_TOKEN_PREFIX + "-ten\u00e9nt-7",
        FERNET_TOKEN_PREFIX + "\ud800" + "A" * 94,
        _starts_like_a_token(57),
        _starts_like_a_token(72),
        _starts_like_a_token(75),
    ],
    ids=[
        "empty",
        "plain",
        "prefix-alone",
        "short-look-alike",
        "not-base64",
        "look-alike-outside-ascii",
        "lone-surrogate",
        "header-and-hmac-without-a-cipher-block",
        "one-byte-short-of-the-shortest-token",
        "not-whole-cipher-blocks",
    ],
)
def test_has_fernet_layout_rejects_a_string_that_cannot_be_a_token(value):
    assert not has_fernet_layout(value)
