"""Hashed session API keys.

A server configured with ``sha256:<hex>`` digests can verify a session key
without holding it. Session keys are random and high-entropy, so a plain
SHA-256 is enough; the digest is never a key itself and is never used to
derive an encryption key.
"""

import hashlib
import hmac
import re
from collections.abc import Iterable
from typing import Final


SESSION_API_KEY_HASH_PREFIX: Final = "sha256:"
_HASH_PATTERN: Final = re.compile(r"sha256:[0-9a-fA-F]{64}")


def hash_session_api_key(key: str) -> str:
    return SESSION_API_KEY_HASH_PREFIX + hashlib.sha256(key.encode()).hexdigest()


def validate_session_api_key_hashes(values: list[str]) -> list[str]:
    """Return ``values`` with the hex lower-cased; reject any malformed entry."""
    for value in values:
        if not _HASH_PATTERN.fullmatch(value):
            raise ValueError(
                "session API key hashes must look like 'sha256:<64 hex characters>'"
            )
    return [value.lower() for value in values]


def matches_session_api_key_hash(key: str | None, hashes: Iterable[str]) -> bool:
    """Whether ``key`` hashes to one of ``hashes``, in constant time.

    Every configured hash is compared, so timing does not reveal which one
    matched.
    """
    if not key:
        return False
    digest = hash_session_api_key(key)
    matched = False
    for configured in hashes:
        matched |= hmac.compare_digest(digest, configured)
    return matched
