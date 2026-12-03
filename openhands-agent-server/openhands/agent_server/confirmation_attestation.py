"""Verification of server-signed explicit-confirmation decisions.

A trusted caller (for example an authenticated application server) signs each
explicit decision it forwards as a compact ES256 JWT and sends it in the
``X-Confirmation-Attestation`` header. The agent server holds only the public
keys, so nothing a browser or the agent can read lets it sign one; the
``X-Session-API-Key`` a browser shares grants no attribution.
"""

import json
import time
from functools import lru_cache
from uuid import UUID

from joserfc import jwt
from joserfc.errors import JoseError
from joserfc.jwk import KeySet

from openhands.sdk.errors import Forbidden


CONFIRMATION_ATTESTATION_HEADER = "X-Confirmation-Attestation"
ACTIONS_DIGEST_CLAIM = "actions_sha256"
ATTESTATION_ALGORITHM = "ES256"
MAX_ATTESTATION_LIFETIME_SECONDS = 300
_PRIVATE_JWK_MEMBERS = frozenset({"d", "p", "q", "dp", "dq", "qi", "oth", "k"})


def parse_attestation_key_set(jwks: str) -> KeySet:
    """Parse a JSON Web Key Set of public P-256 keys.

    Raises:
        ValueError: The set is malformed, empty, or holds a private or
            non-P-256 key.
    """
    data = json.loads(jwks)
    keys = data.get("keys") if isinstance(data, dict) else None
    if not isinstance(keys, list) or not keys:
        raise ValueError("Attestation JWKS must hold a non-empty 'keys' list")
    for key in keys:
        if not isinstance(key, dict) or (key.get("kty"), key.get("crv")) != (
            "EC",
            "P-256",
        ):
            raise ValueError("Attestation keys must be EC P-256 public keys")
        if _PRIVATE_JWK_MEMBERS & key.keys():
            raise ValueError("Attestation JWKS must not contain private keys")
    try:
        return KeySet.import_key_set({"keys": keys})
    except JoseError as exc:
        raise ValueError("Invalid attestation key") from exc


@lru_cache(maxsize=4)
def _key_set(jwks: str) -> KeySet:
    return parse_attestation_key_set(jwks)


def verify_confirmation_attestation(
    token: str | None,
    jwks: str | None,
    *,
    conversation_id: UUID,
    request_id: str | None,
    accept: bool,
    client_decision_id: UUID | None,
    require_actions_digest: bool = False,
) -> str | None:
    """Accept ``token`` only if it attests exactly this decision.

    The claims ``conversation_id``, ``request_id``, ``accept`` and
    ``client_decision_id`` must equal the request's, and ``exp`` must be in
    the future but at most ``MAX_ATTESTATION_LIFETIME_SECONDS`` away.

    Returns:
        The attested ``actions_sha256`` claim, if present. The conversation
        checks it against the exact pending actions.

    Raises:
        Forbidden: Attribution is not configured, or the token is missing,
            invalid, expired, attests a different decision, or lacks
            ``actions_sha256`` while ``require_actions_digest``.
    """
    if jwks is None:
        raise Forbidden("Attributed confirmation decisions are not enabled")
    if not token or request_id is None or client_decision_id is None:
        raise Forbidden(
            f"An attributed decision needs request_id, client_decision_id and "
            f"{CONFIRMATION_ATTESTATION_HEADER}"
        )
    try:
        claims = jwt.decode(
            token, _key_set(jwks), algorithms=[ATTESTATION_ALGORITHM]
        ).claims
    except (JoseError, ValueError) as exc:
        raise Forbidden("Invalid confirmation attestation") from exc
    expected = {
        "conversation_id": str(conversation_id),
        "request_id": request_id,
        "accept": accept,
        "client_decision_id": str(client_decision_id),
    }
    if any(claims.get(name) != value for name, value in expected.items()):
        raise Forbidden("Confirmation attestation is for a different decision")
    exp = claims.get("exp")
    now = time.time()
    if (
        not isinstance(exp, int)
        or isinstance(exp, bool)
        or not now < exp <= now + MAX_ATTESTATION_LIFETIME_SECONDS
    ):
        raise Forbidden("Confirmation attestation is expired or too long-lived")
    actions_digest = claims.get(ACTIONS_DIGEST_CLAIM)
    if actions_digest is None and not require_actions_digest:
        return None
    if not isinstance(actions_digest, str):
        raise Forbidden(
            f"Confirmation attestation must bind the actions ({ACTIONS_DIGEST_CLAIM})"
        )
    return actions_digest
