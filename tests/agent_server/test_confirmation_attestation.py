"""Attributed and managed explicit-confirmation decisions on the agent server."""

import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from joserfc import jwt
from joserfc.jwk import ECKey
from pydantic import SecretStr, ValidationError

from openhands.agent_server.api import add_domain_error_handler
from openhands.agent_server.config import Config
from openhands.agent_server.confirmation_attestation import (
    ACTIONS_DIGEST_CLAIM,
    CONFIRMATION_ATTESTATION_HEADER,
)
from openhands.agent_server.conversation_service import _compose_conversation_info
from openhands.agent_server.event_router import event_router
from openhands.agent_server.event_service import EventService
from openhands.agent_server.models import StoredConversation
from openhands.agent_server.server_details_router import build_server_info
from openhands.agent_server.utils import utc_now
from openhands.sdk import LLM, Agent
from openhands.sdk.conversation.state import ConversationState
from openhands.sdk.security.confirmation_policy import (
    ConfirmationPolicyBase,
    ExplicitConfirm,
    NeverConfirm,
)
from openhands.sdk.workspace import LocalWorkspace
from tests.agent_server.conftest import install_test_context, update_test_context


@pytest.fixture
def signing_key() -> ECKey:
    return ECKey.generate_key("P-256")


@pytest.fixture
def jwks(signing_key: ECKey) -> str:
    return json.dumps({"keys": [signing_key.as_dict(private=False)]})


def _attest(key: ECKey, **claims) -> str:
    claims.setdefault("exp", int(time.time()) + 60)
    return jwt.encode({"alg": "ES256"}, claims, key)


def _claims(conversation_id: UUID, client_decision_id: UUID, accept=True) -> dict:
    return {
        "conversation_id": str(conversation_id),
        "request_id": "req",
        "accept": accept,
        "client_decision_id": str(client_decision_id),
    }


def _app(config: Config) -> tuple[TestClient, UUID, AsyncMock]:
    conversation_id = uuid4()
    service = AsyncMock(spec=EventService)
    service.stored = SimpleNamespace(id=conversation_id)
    service.respond_to_confirmation = AsyncMock(return_value=None)

    async def load(_conversation_id):
        return service

    app = FastAPI()
    add_domain_error_handler(app)
    install_test_context(app, config)
    update_test_context(
        app, conversation_service=SimpleNamespace(get_event_service=load)
    )
    app.include_router(event_router, prefix="/api")
    return TestClient(app), conversation_id, service


def _decide(client: TestClient, conversation_id: UUID, body: dict, token=None):
    headers = {CONFIRMATION_ATTESTATION_HEADER: token} if token else {}
    return client.post(
        f"/api/conversations/{conversation_id}/events/respond_to_confirmation",
        json=body,
        headers=headers,
    )


def test_attested_decision_passes_its_client_decision_id(signing_key, jwks):
    client, conversation_id, service = _app(Config(confirmation_attestation_jwks=jwks))
    client_decision_id = uuid4()
    token = _attest(signing_key, **_claims(conversation_id, client_decision_id))

    response = _decide(
        client,
        conversation_id,
        {
            "accept": True,
            "request_id": "req",
            "client_decision_id": str(client_decision_id),
        },
        token,
    )

    assert response.status_code == 200
    [request] = service.respond_to_confirmation.await_args.args
    assert request.client_decision_id == client_decision_id
    assert service.respond_to_confirmation.await_args.kwargs == {"actions_digest": None}


@pytest.mark.parametrize(
    "case",
    [
        "no_attestation",
        "opposite_decision",
        "other_conversation",
        "expired",
        "too_long_lived",
        "other_signer",
    ],
)
def test_client_decision_id_needs_an_exact_attestation(signing_key, jwks, case):
    client, conversation_id, service = _app(Config(confirmation_attestation_jwks=jwks))
    client_decision_id = uuid4()
    claims = _claims(conversation_id, client_decision_id)
    key = signing_key
    if case == "opposite_decision":
        claims["accept"] = False
    elif case == "other_conversation":
        claims["conversation_id"] = str(uuid4())
    elif case == "expired":
        claims["exp"] = int(time.time()) - 1
    elif case == "too_long_lived":
        claims["exp"] = int(time.time()) + 3600
    elif case == "other_signer":
        key = ECKey.generate_key("P-256")
    token = None if case == "no_attestation" else _attest(key, **claims)

    response = _decide(
        client,
        conversation_id,
        {
            "accept": True,
            "request_id": "req",
            "client_decision_id": str(client_decision_id),
        },
        token,
    )

    assert response.status_code == 403
    service.respond_to_confirmation.assert_not_awaited()


def test_client_decision_id_is_refused_without_configured_keys(signing_key):
    client, conversation_id, service = _app(Config())
    client_decision_id = uuid4()
    token = _attest(signing_key, **_claims(conversation_id, client_decision_id))

    response = _decide(
        client,
        conversation_id,
        {
            "accept": True,
            "request_id": "req",
            "client_decision_id": str(client_decision_id),
        },
        token,
    )

    assert response.status_code == 403
    service.respond_to_confirmation.assert_not_awaited()


def test_managed_mode_refuses_a_session_key_only_decision(jwks):
    config = Config(
        session_api_keys=["browser-key"],
        confirmation_attestation_jwks=jwks,
        managed_confirmation=True,
    )
    client, conversation_id, service = _app(config)

    response = client.post(
        f"/api/conversations/{conversation_id}/events/respond_to_confirmation",
        json={"accept": True, "request_id": "req"},
        headers={"X-Session-API-Key": "browser-key"},
    )

    assert response.status_code == 403
    service.respond_to_confirmation.assert_not_awaited()


def test_unmanaged_decision_without_attribution_is_unchanged(jwks):
    client, conversation_id, service = _app(Config(confirmation_attestation_jwks=jwks))

    response = _decide(client, conversation_id, {"accept": True, "request_id": "req"})

    assert response.status_code == 200
    [request] = service.respond_to_confirmation.await_args.args
    assert request.client_decision_id is None


def test_attestation_keys_must_be_public(signing_key):
    private = json.dumps({"keys": [signing_key.as_dict(private=True)]})
    with pytest.raises(ValidationError):
        Config(confirmation_attestation_jwks=private)


def test_managed_mode_requires_attestation_keys():
    with pytest.raises(ValidationError):
        Config(managed_confirmation=True)


@pytest.mark.parametrize(
    ("attestation", "managed", "expected"),
    [
        (False, False, set()),
        (True, False, {"confirmation_client_decision_id_v1"}),
        (
            True,
            True,
            {"confirmation_client_decision_id_v1", "confirmation_managed_mode_v1"},
        ),
    ],
)
def test_server_info_advertises_only_usable_confirmation_paths(
    attestation, managed, expected
):
    info = build_server_info(
        confirmation_attestation=attestation, managed_confirmation=managed
    )

    advertised = {c for c in info.capabilities if c.startswith("confirmation_")}
    assert advertised == expected


@pytest.mark.parametrize(
    ("policy", "managed", "expected"),
    [
        (NeverConfirm(), True, (False, False)),
        (ExplicitConfirm(), False, (True, False)),
        (ExplicitConfirm(), True, (True, True)),
    ],
)
def test_conversation_info_reports_the_effective_confirmation_mode(
    policy: ConfirmationPolicyBase, managed: bool, expected: tuple[bool, bool]
):
    agent = Agent(
        llm=LLM(model="gpt-4o", api_key=SecretStr("test-key"), usage_id="test-llm"),
        tools=[],
    )
    workspace = LocalWorkspace(working_dir="/tmp/test")
    state = ConversationState(
        id=uuid4(), agent=agent, workspace=workspace, confirmation_policy=policy
    )
    stored = StoredConversation(
        id=state.id,
        workspace=workspace,
        title="Test",
        metrics=None,
        created_at=utc_now(),
        updated_at=utc_now(),
    )

    info = _compose_conversation_info(stored, state, managed_confirmation=managed)

    assert (info.explicit_confirmation, info.managed_confirmation) == expected


@pytest.mark.parametrize("managed", [False, True])
def test_attested_actions_digest_is_passed_to_the_conversation(
    signing_key, jwks, managed
):
    config = Config(confirmation_attestation_jwks=jwks, managed_confirmation=managed)
    client, conversation_id, service = _app(config)
    client_decision_id = uuid4()
    claims = _claims(conversation_id, client_decision_id)
    claims[ACTIONS_DIGEST_CLAIM] = "digest"

    response = _decide(
        client,
        conversation_id,
        {
            "accept": True,
            "request_id": "req",
            "client_decision_id": str(client_decision_id),
        },
        _attest(signing_key, **claims),
    )

    assert response.status_code == 200
    assert service.respond_to_confirmation.await_args.kwargs == {
        "actions_digest": "digest"
    }


@pytest.mark.parametrize("digest", ["missing", "not_a_string"])
def test_managed_decision_must_attest_the_actions(signing_key, jwks, digest):
    config = Config(confirmation_attestation_jwks=jwks, managed_confirmation=True)
    client, conversation_id, service = _app(config)
    client_decision_id = uuid4()
    claims = _claims(conversation_id, client_decision_id)
    if digest == "not_a_string":
        claims[ACTIONS_DIGEST_CLAIM] = 1

    response = _decide(
        client,
        conversation_id,
        {
            "accept": True,
            "request_id": "req",
            "client_decision_id": str(client_decision_id),
        },
        _attest(signing_key, **claims),
    )

    assert response.status_code == 403
    service.respond_to_confirmation.assert_not_awaited()
