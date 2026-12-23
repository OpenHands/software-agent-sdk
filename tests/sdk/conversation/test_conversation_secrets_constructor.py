"""Tests for Conversation constructor with secrets parameter."""

import json
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import SecretStr

from openhands.sdk.agent import Agent
from openhands.sdk.context import AgentContext
from openhands.sdk.conversation import Conversation
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.impl.remote_conversation import RemoteConversation
from openhands.sdk.conversation.persistence_const import BASE_STATE
from openhands.sdk.event.conversation_state import ConversationStateUpdateEvent
from openhands.sdk.llm import LLM
from openhands.sdk.secret import LookupSecret, SecretSource, StaticSecret
from openhands.sdk.utils.cipher import FERNET_TOKEN_PREFIX, Cipher
from openhands.sdk.utils.pydantic_secrets import cipher_context
from openhands.sdk.workspace import RemoteWorkspace

from .conftest import create_mock_http_client


# NOTE: module-level on purpose. A function-local ``SecretSource``
# (DiscriminatedUnionMixin) subclass auto-registers globally and makes the
# registry raise "Local classes not supported!" on any later discriminated-union
# validation in the same xdist worker (e.g. unrelated ConversationState
# deserialization).
class _DynamicTokenSource(SecretSource):
    def get_value(self):
        return "dynamic-token-789"


class _CallableApiKeySource(SecretSource):
    def get_value(self):
        return "callable-api-key"


def create_test_agent() -> Agent:
    """Create a test agent."""
    llm = LLM(model="gpt-4o-mini", api_key=SecretStr("test-key"), usage_id="test-llm")
    return Agent(llm=llm, tools=[])


def test_local_conversation_constructor_with_secrets():
    """Test LocalConversation constructor accepts and initializes secrets."""
    agent = create_test_agent()

    # Test secrets as dict[str, str]
    test_secrets = {
        "API_KEY": "test-api-key-123",
        "DATABASE_URL": "postgresql://localhost/test",
        "AUTH_TOKEN": "bearer-token-456",
    }

    with tempfile.TemporaryDirectory() as tmpdir:
        conv = Conversation(
            agent=agent, workspace=tmpdir, persistence_dir=tmpdir, secrets=test_secrets
        )

        # Verify it's a LocalConversation
        assert isinstance(conv, LocalConversation)

        # Verify secrets were initialized
        secret_registry = conv.state.secret_registry
        assert secret_registry is not None

        # Verify secrets are accessible through the secret registry
        env_vars = secret_registry.get_secrets_as_env_vars("echo $API_KEY")
        assert env_vars == {"API_KEY": "test-api-key-123"}

        env_vars = secret_registry.get_secrets_as_env_vars("echo $DATABASE_URL")
        assert env_vars == {"DATABASE_URL": "postgresql://localhost/test"}

        # Test multiple secrets in one command
        env_vars = secret_registry.get_secrets_as_env_vars(
            "export API_KEY=$API_KEY && export AUTH_TOKEN=$AUTH_TOKEN"
        )
        assert env_vars == {
            "API_KEY": "test-api-key-123",
            "AUTH_TOKEN": "bearer-token-456",
        }


def test_local_conversation_constructor_with_callable_secrets():
    """Test LocalConversation constructor with callable secrets."""
    agent = create_test_agent()

    test_secrets = {
        "STATIC_KEY": "static-value",
        "DYNAMIC_TOKEN": _DynamicTokenSource(),
        "API_KEY": _CallableApiKeySource(),
    }

    with tempfile.TemporaryDirectory() as tmpdir:
        conv = Conversation(
            agent=agent, workspace=tmpdir, persistence_dir=tmpdir, secrets=test_secrets
        )

        # Verify it's a LocalConversation
        assert isinstance(conv, LocalConversation)

        # Verify callable secrets work
        secret_registry = conv.state.secret_registry

        env_vars = secret_registry.get_secrets_as_env_vars("echo $DYNAMIC_TOKEN")
        assert env_vars == {"DYNAMIC_TOKEN": "dynamic-token-789"}

        env_vars = secret_registry.get_secrets_as_env_vars("echo $API_KEY")
        assert env_vars == {"API_KEY": "callable-api-key"}

        env_vars = secret_registry.get_secrets_as_env_vars("echo $STATIC_KEY")
        assert env_vars == {"STATIC_KEY": "static-value"}


def test_local_conversation_constructor_without_secrets():
    """Test LocalConversation constructor works without secrets parameter."""
    agent = create_test_agent()

    with tempfile.TemporaryDirectory() as tmpdir:
        conv = Conversation(
            agent=agent,
            workspace=tmpdir,
            persistence_dir=tmpdir,
            # No secrets parameter
        )

        # Verify it's a LocalConversation
        assert isinstance(conv, LocalConversation)

        # Verify secrets manager exists but is empty
        secret_registry = conv.state.secret_registry
        assert secret_registry is not None

        # Should return empty dict for any command
        env_vars = secret_registry.get_secrets_as_env_vars("echo $API_KEY")
        assert env_vars == {}


def test_local_conversation_constructor_with_empty_secrets():
    """Test LocalConversation constructor with empty secrets dict."""
    agent = create_test_agent()

    with tempfile.TemporaryDirectory() as tmpdir:
        conv = Conversation(
            agent=agent,
            workspace=tmpdir,
            persistence_dir=tmpdir,
            secrets={},  # Empty dict
        )

        # Verify it's a LocalConversation
        assert isinstance(conv, LocalConversation)

        # Verify secrets manager exists but is empty
        secret_registry = conv.state.secret_registry
        assert secret_registry is not None

        # Should return empty dict for any command
        env_vars = secret_registry.get_secrets_as_env_vars("echo $API_KEY")
        assert env_vars == {}


@pytest.mark.parametrize("api_key", [None, "test-api-key"])
def test_remote_conversation_constructor_with_secrets(api_key):
    """Test RemoteConversation constructor accepts and initializes secrets."""
    agent = create_test_agent()

    # Mock httpx client
    mock_client_instance = create_mock_http_client()

    test_secrets = {
        "API_KEY": "test-api-key-123",
        "DATABASE_URL": "postgresql://localhost/test",
    }

    with (
        patch("httpx.Client", return_value=mock_client_instance),
        patch(
            "openhands.sdk.conversation.impl.remote_conversation"
            ".WebSocketCallbackClient"
        ),
    ):
        # Create a RemoteWorkspace
        workspace = RemoteWorkspace(
            host="http://localhost:3000",
            api_key=api_key,
            working_dir="/workspace/project",
        )

        # Replace workspace client with mock to ensure all HTTP calls use the mock
        workspace._client = mock_client_instance

        conv = Conversation(agent=agent, workspace=workspace, secrets=test_secrets)

        # Verify it's a RemoteConversation
        assert isinstance(conv, RemoteConversation)

        # Verify that update_secrets was called during initialization
        # The RemoteConversation should have made a POST request to update secrets
        mock_client_instance.request.assert_any_call(
            "POST",
            "/api/conversations/12345678-1234-5678-9abc-123456789abc/secrets",
            json={"secrets": test_secrets},
        )


def test_remote_conversation_constructor_with_callable_secrets():
    """Test RemoteConversation constructor with callable secrets."""
    agent = create_test_agent()

    # Mock httpx client
    mock_client_instance = create_mock_http_client()

    def get_dynamic_token():
        return "dynamic-token-789"

    test_secrets = {"STATIC_KEY": "static-value", "DYNAMIC_TOKEN": get_dynamic_token}

    with (
        patch("httpx.Client", return_value=mock_client_instance),
        patch(
            "openhands.sdk.conversation.impl.remote_conversation"
            ".WebSocketCallbackClient"
        ),
    ):
        # Create a RemoteWorkspace
        workspace = RemoteWorkspace(
            host="http://localhost:3000",
            api_key="test-api-key",
            working_dir="/workspace/project",
        )

        # Replace workspace client with mock to ensure all HTTP calls use the mock
        workspace._client = mock_client_instance

        conv = Conversation(agent=agent, workspace=workspace, secrets=test_secrets)

        # Verify it's a RemoteConversation
        assert isinstance(conv, RemoteConversation)

        # Verify that callable secrets were resolved and sent to server
        expected_serialized_secrets = {
            "STATIC_KEY": "static-value",
            "DYNAMIC_TOKEN": "dynamic-token-789",  # Callable was invoked
        }

        mock_client_instance.request.assert_any_call(
            "POST",
            "/api/conversations/12345678-1234-5678-9abc-123456789abc/secrets",
            json={"secrets": expected_serialized_secrets},
        )


def test_remote_conversation_constructor_without_secrets():
    """Test RemoteConversation constructor works without secrets parameter."""
    agent = create_test_agent()

    # Mock httpx client
    mock_client_instance = create_mock_http_client()

    with (
        patch("httpx.Client", return_value=mock_client_instance),
        patch(
            "openhands.sdk.conversation.impl.remote_conversation"
            ".WebSocketCallbackClient"
        ),
    ):
        # Create a RemoteWorkspace
        workspace = RemoteWorkspace(
            host="http://localhost:3000",
            api_key="test-api-key",
            working_dir="/workspace/project",
        )

        # Replace workspace client with mock to ensure all HTTP calls use the mock
        workspace._client = mock_client_instance

        conv = Conversation(
            agent=agent,
            workspace=workspace,
            # No secrets parameter
        )

        # Verify it's a RemoteConversation
        assert isinstance(conv, RemoteConversation)

        # Verify that no secrets update call was made
        secrets_calls = [
            call
            for call in mock_client_instance.request.call_args_list
            if "/secrets" in str(call)
        ]
        assert len(secrets_calls) == 0


def test_conversation_factory_routing_with_secrets():
    """Test that Conversation factory correctly routes to Local/Remote with secrets."""
    agent = create_test_agent()
    test_secrets = {"API_KEY": "test-key"}

    # Test LocalConversation routing
    with tempfile.TemporaryDirectory() as tmpdir:
        local_conv = Conversation(agent=agent, workspace=tmpdir, secrets=test_secrets)
        assert isinstance(local_conv, LocalConversation)

    # Test RemoteConversation routing
    # Mock httpx client
    mock_client_instance = create_mock_http_client()

    with (
        patch("httpx.Client", return_value=mock_client_instance),
        patch(
            "openhands.sdk.conversation.impl.remote_conversation"
            ".WebSocketCallbackClient"
        ),
    ):
        workspace = RemoteWorkspace(
            host="http://localhost:3000",
            api_key="test-api-key",
            working_dir="/workspace/project",
        )

        # Replace workspace client with mock to ensure all HTTP calls use the mock
        workspace._client = mock_client_instance

        remote_conv = Conversation(
            agent=agent, workspace=workspace, secrets=test_secrets
        )
        assert isinstance(remote_conv, RemoteConversation)


def test_secrets_parameter_type_validation():
    """Test that secrets parameter accepts correct types."""
    agent = create_test_agent()

    # Test with valid dict[str, str]
    with tempfile.TemporaryDirectory() as tmpdir:
        conv = Conversation(agent=agent, workspace=tmpdir, secrets={"KEY": "value"})
        assert isinstance(conv, LocalConversation)

    with tempfile.TemporaryDirectory() as tmpdir:
        conv = Conversation(
            agent=agent, workspace=tmpdir, secrets={"KEY": "secret-value"}
        )  # type: ignore[dict-item]
        assert isinstance(conv, LocalConversation)

    # Test with None (should work)
    with tempfile.TemporaryDirectory() as tmpdir:
        conv = Conversation(agent=agent, workspace=tmpdir, secrets=None)
        assert isinstance(conv, LocalConversation)


def _persisted_secret_names(persistence_dir: str) -> set[str]:
    """Secret names stored in base_state.json on disk, without a later save."""
    [base_state] = Path(persistence_dir).rglob(BASE_STATE)
    data = json.loads(base_state.read_text())
    return set(data["secret_registry"]["secret_sources"])


def test_update_secrets_saves_base_state_before_returning():
    """Start-time and runtime secrets reach base_state.json right away (#4810)."""
    agent = create_test_agent()
    cipher = Cipher("test-secret-key")
    with tempfile.TemporaryDirectory() as tmpdir:
        conv = LocalConversation(
            agent=agent,
            workspace=tmpdir,
            persistence_dir=tmpdir,
            secrets={"START_TOKEN": "start-value"},
            cipher=cipher,
            visualizer=None,
        )
        assert _persisted_secret_names(tmpdir) == {"START_TOKEN"}

        conv.update_secrets({"RUNTIME_TOKEN": "runtime-value"})
        assert _persisted_secret_names(tmpdir) == {"START_TOKEN", "RUNTIME_TOKEN"}

        conv.update_secrets({"START_TOKEN": "overridden"})
        conv_id = conv.id
        conv.close()

        resumed = LocalConversation(
            agent=agent,
            workspace=tmpdir,
            persistence_dir=tmpdir,
            conversation_id=conv_id,
            cipher=cipher,
            visualizer=None,
        )
        registry = resumed.state.secret_registry
        assert registry.get_secrets_as_env_vars("$START_TOKEN $RUNTIME_TOKEN") == {
            "START_TOKEN": "overridden",
            "RUNTIME_TOKEN": "runtime-value",
        }
        resumed.close()


def test_update_secrets_keeps_masking_shared_with_a_registry_held_from_before():
    """A step's stream masker and the ACP credential lifecycle keep the registry
    they started with: a value either side learns after an update is masked by
    the other."""
    agent = create_test_agent()
    with tempfile.TemporaryDirectory() as tmpdir:
        conv = LocalConversation(agent=agent, workspace=tmpdir, visualizer=None)
        held = conv.state.secret_registry
        held_stream_mask = held.compile_stream_mask

        conv.update_secrets({"RUNTIME_TOKEN": "runtime-value"})
        current = conv.state.secret_registry

        current.get_secrets_as_env_vars("echo $RUNTIME_TOKEN")
        masker = held_stream_mask()
        assert masker.feed("leak: runtime-value") + masker.flush() == (
            "leak: <secret-hidden>"
        )

        held.track_exported_values({"ROTATED_FILE": "rotated-file-value"})
        assert current.mask_secrets_in_output("leak: rotated-file-value") == (
            "leak: <secret-hidden>"
        )
        conv.close()


def test_load_under_a_key_that_cannot_decrypt_leaves_the_saved_state_alone():
    """A conversation opened with the wrong key shows no credentials, and it
    must not save that: once the right key is back, the agent's key and its
    context secret are too."""
    agent = Agent(
        llm=LLM(model="gpt-4o-mini", api_key=SecretStr("agent-key"), usage_id="agent"),
        tools=[],
        agent_context=AgentContext(secrets={"CTX_TOKEN": "ctx-value"}),
    )

    with tempfile.TemporaryDirectory() as tmpdir:

        def reopen(key: str, conversation_id=None, agent=None) -> LocalConversation:
            return LocalConversation(
                agent=agent,
                workspace=tmpdir,
                persistence_dir=tmpdir,
                conversation_id=conversation_id,
                cipher=Cipher(key),
                visualizer=None,
            )

        created = reopen("right-key", agent=agent)
        conversation_id = created.id
        created.close()

        reopen("another-key", conversation_id).close()

        restored = reopen("right-key", conversation_id)
        api_key = restored.agent.llm.api_key
        assert isinstance(api_key, SecretStr)
        assert api_key.get_secret_value() == "agent-key"
        registry = restored.state.secret_registry
        assert registry.get_secrets_as_env_vars("$CTX_TOKEN") == {
            "CTX_TOKEN": "ctx-value"
        }
        restored.close()


def _read_back_under(key: str, source: SecretSource) -> SecretSource:
    """The source as a server gets it from a copy it saved under ``right-key``
    and reads with ``key``."""
    saved = source.model_dump(mode="json", context=cipher_context(Cipher("right-key")))
    return type(source).model_validate(saved, context=cipher_context(Cipher(key)))


@pytest.mark.parametrize(
    ("source", "in_saved_state"),
    [
        (StaticSecret(value=SecretStr("start-value")), False),
        (
            LookupSecret(
                url="https://secrets.example/token",
                headers={"Authorization": "Bearer header-secret"},
            ),
            False,
        ),
        (
            LookupSecret(
                url="https://secrets.example/token",
                headers={"Authorization": "Bearer header-secret"},
            ),
            True,
        ),
    ],
    ids=["static-new-name", "lookup-new-name", "lookup-saved-name"],
)
def test_secrets_passed_on_a_load_under_another_key_leave_the_saved_state_alone(
    source, in_saved_state
):
    """A server that keeps its own copy of the start-time secrets passes it on
    every load. Under a key that cannot decrypt, that copy must not be saved
    over the state: the agent's key would stay lost once the right key is back."""
    agent = Agent(
        llm=LLM(model="gpt-4o-mini", api_key=SecretStr("agent-key"), usage_id="agent"),
        tools=[],
    )

    with tempfile.TemporaryDirectory() as tmpdir:

        def reopen(key: str, conversation_id=None, agent=None, secrets=None):
            return LocalConversation(
                agent=agent,
                workspace=tmpdir,
                persistence_dir=tmpdir,
                conversation_id=conversation_id,
                cipher=Cipher(key),
                secrets=secrets,
                visualizer=None,
            )

        created = reopen(
            "right-key",
            agent=agent,
            secrets={"START": source} if in_saved_state else None,
        )
        conversation_id = created.id
        created.close()
        [base_state] = Path(tmpdir).rglob(BASE_STATE)
        saved = base_state.read_bytes()

        unreadable_copy = _read_back_under("another-key", source)
        reopen(
            "another-key", conversation_id, secrets={"START": unreadable_copy}
        ).close()

        assert base_state.read_bytes() == saved
        restored = reopen("right-key", conversation_id)
        api_key = restored.agent.llm.api_key
        assert isinstance(api_key, SecretStr)
        assert api_key.get_secret_value() == "agent-key"
        restored.close()


def test_secrets_passed_on_a_load_under_the_right_key_are_registered():
    """The copy a server passes on a load it can decrypt is applied as before,
    also for a name the saved state lacks."""
    agent = Agent(
        llm=LLM(model="gpt-4o-mini", api_key=SecretStr("agent-key"), usage_id="agent"),
        tools=[],
    )
    source = StaticSecret(value=SecretStr("start-value"))

    with tempfile.TemporaryDirectory() as tmpdir:
        created = LocalConversation(
            agent=agent,
            workspace=tmpdir,
            persistence_dir=tmpdir,
            cipher=Cipher("right-key"),
            visualizer=None,
        )
        conversation_id = created.id
        created.close()

        resumed = LocalConversation(
            agent=None,
            workspace=tmpdir,
            persistence_dir=tmpdir,
            conversation_id=conversation_id,
            cipher=Cipher("right-key"),
            secrets={"START": _read_back_under("right-key", source)},
            visualizer=None,
        )
        registry = resumed.state.secret_registry
        assert registry.get_secrets_as_env_vars("$START") == {"START": "start-value"}
        resumed.close()


def test_callers_own_context_secret_is_registered_whatever_it_looks_like():
    """Only a persisted agent can carry values that failed to decrypt. A secret
    on the agent the caller passes is taken as given, also one that happens
    to start like cipher text."""
    token = FERNET_TOKEN_PREFIX + "-a-token-the-user-supplied"
    agent = Agent(
        llm=LLM(model="gpt-4o-mini", api_key=SecretStr("agent-key"), usage_id="agent"),
        tools=[],
        agent_context=AgentContext(secrets={"TOKEN": token}),
    )

    with tempfile.TemporaryDirectory() as tmpdir:
        conversation = LocalConversation(agent=agent, workspace=tmpdir, visualizer=None)
        registry = conversation.state.secret_registry
        assert registry.get_secrets_as_env_vars("$TOKEN") == {"TOKEN": token}
        conversation.close()


@pytest.mark.parametrize(
    "cipher", [Cipher("test-secret-key"), None], ids=["cipher", "no-cipher"]
)
def test_secrets_state_update_event_never_carries_a_secret_value(cipher):
    """A secrets change is announced as one state update with names and masked
    values: in the event, in its printed form and in the saved event file."""
    agent = create_test_agent()
    secrets = {
        "TOKEN": "plain-secret-value",
        "LOOKUP": LookupSecret(
            url="http://127.0.0.1:9/secret",
            headers={"Authorization": "Bearer header-secret-value"},
        ),
    }
    with tempfile.TemporaryDirectory() as tmpdir:
        conv = LocalConversation(
            agent=agent,
            workspace=tmpdir,
            persistence_dir=tmpdir,
            cipher=cipher,
            visualizer=None,
        )
        # The agent-server publishes state changes as conversation events.
        conv.state.set_on_state_change(conv._on_event)
        conv.update_secrets(secrets)
        conv.update_secrets(secrets)

        updates = [
            event
            for event in conv.state.events
            if isinstance(event, ConversationStateUpdateEvent)
            and event.key == "secret_registry"
        ]
        assert len(updates) == 1
        event_json = updates[0].model_dump_json()
        assert "TOKEN" in event_json
        assert FERNET_TOKEN_PREFIX not in event_json
        saved = "".join(p.read_text() for p in Path(tmpdir).rglob("*.json"))
        for text in (event_json, str(updates[0]), saved):
            assert "plain-secret-value" not in text
            assert "header-secret-value" not in text
        conv.close()
