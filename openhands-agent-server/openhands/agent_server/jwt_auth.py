"""Verification of signed bearer tokens (JWTs) against configured public keys.

Only public keys live in the server's configuration, so they can be shared by
every server of a deployment while the private key stays with the issuer.
"""

import json
import logging
from dataclasses import dataclass
from functools import lru_cache
from typing import Final

from cryptography.hazmat.primitives.asymmetric.ec import EllipticCurvePublicKey
from cryptography.hazmat.primitives.asymmetric.ed448 import Ed448PublicKey
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from joserfc import jwk, jwt
from joserfc.errors import JoseError
from joserfc.jws import extract_compact
from pydantic import BaseModel, ConfigDict, Field, field_validator


logger = logging.getLogger(__name__)

API_SCOPE: Final = "api"
# Read-only access to the regular routes: a read member\'s token.
API_READ_SCOPE: Final = "api:read"
INIT_SCOPE: Final = "init"

# ES384 and EdDSA only: ``none`` and every HMAC algorithm are rejected so a
# public key can never be reused as a shared secret.
ALLOWED_ALGORITHMS: Final = ("ES384", "EdDSA")
_EC_CURVE: Final = "P-384"
_OKP_CURVES: Final = ("Ed25519", "Ed448")

PublicKey = jwk.ECKey | jwk.OKPKey


@lru_cache(maxsize=64)
def _load_public_key(material: str) -> PublicKey:
    """Parse a PEM public key or a single JWK (JSON object)."""
    text = material.strip()
    if text.startswith("{"):
        key = jwk.import_key(json.loads(text))
    else:
        pem = text.encode()
        parsed = load_pem_public_key(pem)
        if isinstance(parsed, EllipticCurvePublicKey):
            key = jwk.import_key(pem, "EC")
        elif isinstance(parsed, Ed25519PublicKey | Ed448PublicKey):
            key = jwk.import_key(pem, "OKP")
        else:
            raise ValueError("public key must be an EC P-384 or EdDSA key")

    if key.is_private:
        raise ValueError("auth public key must not contain private key material")
    if isinstance(key, jwk.ECKey):
        if key.curve_name != _EC_CURVE:
            raise ValueError(f"EC public key must use curve {_EC_CURVE}")
    elif isinstance(key, jwk.OKPKey):
        if key.curve_name not in _OKP_CURVES:
            raise ValueError(f"OKP public key must use one of {_OKP_CURVES}")
    else:
        raise ValueError("public key must be an EC P-384 or EdDSA key")
    return key


def require_unique_kids(keys: list["AuthPublicKey"]) -> list["AuthPublicKey"]:
    kids = [key.kid for key in keys]
    if len(kids) != len(set(kids)):
        raise ValueError("auth_public_keys must have unique kid values")
    return keys


class AuthPublicKey(BaseModel):
    """A public key whose signed tokens the server accepts.

    Several keys can be configured at once, which lets the issuer rotate keys
    without downtime: add the new key, switch the issuer, then remove the old.
    """

    model_config = ConfigDict(frozen=True)

    kid: str = Field(
        min_length=1,
        description="Key ID. Tokens select this key with their ``kid`` header.",
    )
    public_key: str = Field(
        description=(
            "PEM public key or a single JWK as a JSON object. EC P-384 "
            "(ES384) and EdDSA keys are supported; private keys are rejected."
        ),
    )
    issuer: str = Field(
        min_length=1, description="Required ``iss`` claim of tokens signed by this key."
    )
    audience: str = Field(
        min_length=1, description="Required ``aud`` claim of tokens signed by this key."
    )
    scopes: list[str] = Field(
        default_factory=lambda: [API_SCOPE, API_READ_SCOPE],
        min_length=1,
        description=(
            "Scopes tokens signed by this key may carry. ``api`` reaches every "
            "regular ``/api/*`` route; ``api:read`` reaches only the routes "
            "that read (see ``access.py``); ``init`` is for ``/api/init``. A "
            "token claiming a scope outside this list is rejected."
        ),
    )

    @field_validator("public_key")
    @classmethod
    def _public_key_must_load(cls, value: str) -> str:
        _load_public_key(value)
        return value

    @field_validator("scopes")
    @classmethod
    def _scopes_are_single_tokens(cls, value: list[str]) -> list[str]:
        if any(not scope or scope.split() != [scope] for scope in value):
            raise ValueError("scopes must be non-empty and contain no whitespace")
        return value

    @property
    def key(self) -> PublicKey:
        return _load_public_key(self.public_key)


@dataclass(frozen=True, slots=True)
class VerifiedToken:
    kid: str
    issuer: str
    subject: str | None
    scopes: frozenset[str]
    expires_at: float
    # The issuer's display name for the subject (``name`` claim), if any. For
    # attribution in the write log only; nothing decides access with it.
    name: str | None = None


def verify_token(
    token: str,
    keys: list[AuthPublicKey],
    *,
    max_lifetime_seconds: int,
    leeway_seconds: int,
) -> VerifiedToken | None:
    """Return the verified token, or ``None`` if it is not valid for any key.

    Fails closed: a missing or unknown ``kid``, a disallowed algorithm, a bad
    signature, a missing or mismatched ``iss``/``aud``, a missing ``exp`` or
    ``nbf``, a lifetime over the maximum and an unpermitted scope all reject
    the token.
    """
    try:
        kid = extract_compact(token.encode()).protected.get("kid")
    except (JoseError, ValueError, UnicodeError):
        return None
    configured = next((key for key in keys if key.kid == kid), None)
    if configured is None:
        logger.info("Bearer token rejected: unknown kid")
        return None

    try:
        claims = jwt.decode(
            token, configured.key, algorithms=list(ALLOWED_ALGORITHMS)
        ).claims
        jwt.JWTClaimsRegistry(
            leeway=leeway_seconds,
            iss={"essential": True, "value": configured.issuer},
            aud={"essential": True, "value": configured.audience},
            exp={"essential": True},
            nbf={"essential": True},
        ).validate(claims)
    except (JoseError, ValueError) as exc:
        logger.info("Bearer token rejected: %s", exc)
        return None

    if claims["exp"] - claims["nbf"] > max_lifetime_seconds:
        logger.info("Bearer token rejected: lifetime exceeds the maximum")
        return None

    scope_claim = claims.get("scope")
    scopes = frozenset(scope_claim.split()) if isinstance(scope_claim, str) else None
    if not scopes or not scopes <= set(configured.scopes):
        logger.info("Bearer token rejected: missing or unpermitted scope")
        return None

    subject = claims.get("sub")
    name = claims.get("name")
    return VerifiedToken(
        kid=configured.kid,
        issuer=configured.issuer,
        subject=subject if isinstance(subject, str) else None,
        scopes=scopes,
        expires_at=float(claims["exp"]),
        name=name if isinstance(name, str) else None,
    )
