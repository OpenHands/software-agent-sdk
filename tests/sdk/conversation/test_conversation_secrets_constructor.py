"""Tests for Conversation constructor with secrets parameter."""

import json
import logging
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
from openhands.sdk.io import LocalFileStore
from openhands.sdk.llm import LLM
from openhands.sdk.secret import LookupSecret, SecretSource, StaticSecret
from openhands.sdk.security.confirmation_policy import AlwaysConfirm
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


URL = "https://secrets.example/token"


def _cipher(key: str | None) -> Cipher | None:
    return Cipher(key) if key else None


@pytest.fixture
def agent_with_key() -> Agent:
    return Agent(
        llm=LLM(model="gpt-4o-mini", api_key=SecretStr("agent-key"), usage_id="agent"),
        tools=[],
    )


@pytest.fixture
def reopen(tmp_path):
    """Open the conversation kept in ``tmp_path`` under a key; ``None`` is a
    process that has no key at all."""
    opened: list[LocalConversation] = []

    def _reopen(key, conversation_id=None, agent=None, secrets=None):
        conversation = LocalConversation(
            agent=agent,
            workspace=str(tmp_path),
            persistence_dir=str(tmp_path),
            conversation_id=conversation_id,
            cipher=_cipher(key),
            secrets=secrets,
            visualizer=None,
        )
        opened.append(conversation)
        return conversation

    yield _reopen
    for conversation in opened:
        conversation.close()


@pytest.fixture
def saved(reopen):
    """Create a conversation under a key, close it and return its id."""

    def _saved(key, agent, secrets=None):
        created = reopen(key, agent=agent, secrets=secrets)
        created.close()
        return created.id

    return _saved


def _agent_key(conversation: LocalConversation) -> str | None:
    api_key = conversation.agent.llm.api_key
    return api_key.get_secret_value() if isinstance(api_key, SecretStr) else None


def _saved_state_file(directory) -> Path:
    [base_state] = Path(directory).rglob(BASE_STATE)
    return base_state


def _assert_not_written(base_state: Path, saved: bytes) -> None:
    # Compared as JSON first, so that a failure names the field that changed.
    assert json.loads(base_state.read_bytes()) == json.loads(saved)
    assert base_state.read_bytes() == saved


def _read_back_under(key: str | None, source: SecretSource) -> SecretSource:
    """The source as a server gets it from a copy it saved under ``right-key``
    and reads with ``key``; ``None`` is a server that has no key any more."""
    saved = source.model_dump(mode="json", context=cipher_context(Cipher("right-key")))
    return type(source).model_validate(saved, context=cipher_context(_cipher(key)))


@pytest.mark.parametrize("reader_key", ["another-key", None], ids=["other-key", "none"])
def test_load_under_a_key_that_cannot_decrypt_leaves_the_saved_state_alone(
    tmp_path, reopen, reader_key, saved
):
    """A conversation opened without the right key shows no credentials, and
    it must not save that: once the right key is back, the agent's key and its
    context secret are too."""
    agent = Agent(
        llm=LLM(model="gpt-4o-mini", api_key=SecretStr("agent-key"), usage_id="agent"),
        tools=[],
        agent_context=AgentContext(secrets={"CTX_TOKEN": "ctx-value"}),
    )
    conversation_id = saved("right-key", agent=agent)
    base_state = _saved_state_file(tmp_path)
    saved = base_state.read_bytes()

    reopen(reader_key, conversation_id).close()

    _assert_not_written(base_state, saved)
    restored = reopen("right-key", conversation_id)
    assert _agent_key(restored) == "agent-key"
    registry = restored.state.secret_registry
    assert registry.get_secrets_as_env_vars("$CTX_TOKEN") == {"CTX_TOKEN": "ctx-value"}


@pytest.mark.parametrize("reader_key", ["another-key", None], ids=["other-key", "none"])
def test_context_secrets_filled_in_on_a_load_that_cannot_decrypt_are_not_saved(
    tmp_path, reopen, reader_key, saved
):
    """A state written before secrets were saved at creation has the agent's
    context secrets but no registry entries, so a load fills them in. A load
    that cannot decrypt the state must not save it for that, also not for a
    source that holds nothing encrypted and reads the same under any key."""
    agent = Agent(
        llm=LLM(model="gpt-4o-mini", api_key=SecretStr("agent-key"), usage_id="agent"),
        tools=[],
        agent_context=AgentContext(
            secrets={
                "CTX_TOKEN": "ctx-value",
                "CTX_STATIC": StaticSecret(value=SecretStr("ctx-static")),
                "CTX_LOOKUP": LookupSecret(url=URL),
            }
        ),
    )
    conversation_id = saved("right-key", agent=agent)
    base_state = _saved_state_file(tmp_path)
    older = json.loads(base_state.read_text())
    older["secret_registry"]["secret_sources"] = {}
    base_state.write_text(json.dumps(older))
    saved = base_state.read_bytes()

    opened = reopen(reader_key, conversation_id)
    filled_in = set(opened.state.secret_registry.secret_sources)
    opened.close()

    _assert_not_written(base_state, saved)
    assert filled_in == {"CTX_TOKEN", "CTX_STATIC", "CTX_LOOKUP"}
    restored = reopen("right-key", conversation_id)
    assert _agent_key(restored) == "agent-key"
    registry = restored.state.secret_registry
    assert registry.get_secrets_as_env_vars("$CTX_TOKEN $CTX_STATIC") == {
        "CTX_TOKEN": "ctx-value",
        "CTX_STATIC": "ctx-static",
    }
    assert registry.secret_sources["CTX_LOOKUP"] == LookupSecret(url=URL)


@pytest.mark.parametrize(
    ("sources", "in_saved_state", "reader_key"),
    [
        pytest.param(
            {"START": StaticSecret(value=SecretStr("start-value"))},
            False,
            "another-key",
            id="static-new-name",
        ),
        pytest.param(
            {"START": LookupSecret(url=URL, headers={"Authorization": "Bearer h"})},
            False,
            "another-key",
            id="lookup-new-name",
        ),
        pytest.param(
            {"START": LookupSecret(url=URL, headers={"Authorization": "Bearer h"})},
            True,
            "another-key",
            id="lookup-saved-name",
        ),
        pytest.param(
            {"START": LookupSecret(url=URL)},
            False,
            "another-key",
            id="lookup-without-headers-new-name",
        ),
        pytest.param(
            {"START": LookupSecret(url=URL, headers={"Accept": "text/plain"})},
            False,
            "another-key",
            id="lookup-plain-header-new-name",
        ),
        pytest.param(
            {
                "UNREADABLE": StaticSecret(value=SecretStr("start-value")),
                "READABLE": LookupSecret(url=URL),
            },
            False,
            "another-key",
            id="mix-of-unreadable-and-readable-new-names",
        ),
        pytest.param(
            {"START": StaticSecret(value=SecretStr("start-value"))},
            False,
            None,
            id="static-new-name-reader-without-key",
        ),
        pytest.param(
            {"START": StaticSecret(value=SecretStr("start-value"))},
            True,
            None,
            id="static-saved-name-reader-without-key",
        ),
        pytest.param(
            {"START": LookupSecret(url=URL)},
            False,
            None,
            id="lookup-without-headers-new-name-reader-without-key",
        ),
    ],
)
def test_secrets_passed_on_a_load_that_cannot_decrypt_leave_the_saved_state_alone(
    tmp_path, agent_with_key, reopen, sources, in_saved_state, reader_key, saved
):
    """A server that keeps its own copy of the start-time secrets passes it on
    every load. On a load that cannot decrypt the saved state, saving any of
    it saves that state: the agent's key would stay lost once the right key
    is back. That holds whatever the copy looks like."""
    conversation_id = saved(
        "right-key", agent=agent_with_key, secrets=sources if in_saved_state else None
    )
    base_state = _saved_state_file(tmp_path)
    saved = base_state.read_bytes()

    server_copy = {
        name: _read_back_under(reader_key, source) for name, source in sources.items()
    }
    reopen(reader_key, conversation_id, secrets=server_copy).close()

    _assert_not_written(base_state, saved)
    assert _agent_key(reopen("right-key", conversation_id)) == "agent-key"


@pytest.mark.parametrize(
    "saved_before", [None, "old-value"], ids=["new-name", "saved-name"]
)
def test_secret_passed_on_a_load_that_cannot_decrypt_is_usable_but_not_saved(
    tmp_path, agent_with_key, reopen, caplog, saved_before, saved
):
    """A client can attach to a saved conversation with a credential it just
    supplied, under a new name or over a saved one. On a load that cannot
    decrypt the state the conversation can use it, as before, and a warning
    names it, without its value, and says that it is not saved."""
    conversation_id = saved(
        "right-key",
        agent=agent_with_key,
        secrets={"FRESH": saved_before} if saved_before else None,
    )
    base_state = _saved_state_file(tmp_path)
    saved = base_state.read_bytes()

    with caplog.at_level(logging.WARNING):
        resumed = reopen(
            "another-key", conversation_id, secrets={"FRESH": "fresh-secret-value"}
        )

    registry = resumed.state.secret_registry
    assert registry.get_secrets_as_env_vars("$FRESH") == {"FRESH": "fresh-secret-value"}
    _assert_not_written(base_state, saved)
    assert any(
        record.levelno == logging.WARNING and "FRESH" in record.getMessage()
        for record in caplog.records
    )
    assert "fresh-secret-value" not in caplog.text


def test_secrets_passed_with_the_callers_own_agent_under_another_key_are_saved(
    tmp_path, agent_with_key, reopen, saved
):
    """Only a load that adopts the saved agent has a saved state to protect.
    A caller who resumes with an agent of their own has replaced the saved
    one, and the secrets passed along are saved as on any other start."""
    conversation_id = saved("right-key", agent=agent_with_key)

    reopen(
        "another-key", conversation_id, agent=agent_with_key, secrets={"FRESH": "plain"}
    ).close()

    assert "FRESH" in _persisted_secret_names(str(tmp_path))


@pytest.mark.parametrize(
    ("source", "saved_before"),
    [
        (StaticSecret(value=SecretStr("start-value")), None),
        (
            LookupSecret(
                url=URL, headers={"Accept": "text/plain", "Authorization": "Bearer h"}
            ),
            None,
        ),
        (StaticSecret(value=SecretStr("new-value")), "old-value"),
    ],
    ids=["static-new-name", "lookup-new-name", "static-replaces-saved"],
)
def test_secrets_passed_on_a_load_under_the_right_key_are_registered(
    agent_with_key, reopen, source, saved_before, saved
):
    """The copy a server passes on a load it can decrypt is applied as before:
    for a name the saved state lacks, and over a secret it holds."""
    conversation_id = saved(
        "right-key",
        agent=agent_with_key,
        secrets={"START": saved_before} if saved_before else None,
    )

    resumed = reopen(
        "right-key",
        conversation_id,
        secrets={"START": _read_back_under("right-key", source)},
    )

    assert resumed.state.secret_registry.secret_sources["START"] == source


@pytest.mark.parametrize(
    "source",
    [
        StaticSecret(value=SecretStr("start-value")),
        LookupSecret(
            url=URL, headers={"Accept": "text/plain", "Authorization": "Bearer h"}
        ),
    ],
    ids=["static", "lookup"],
)
def test_undecrypted_copy_passed_under_the_right_key_keeps_the_saved_secret(
    agent_with_key, reopen, source, caplog, saved
):
    """After a load under another key a server's own copy holds the static
    secret without its value and the lookup's secret header as cipher text.
    Passed on the next load under the right key, that copy must not replace
    the secret the state still holds, and a warning names it."""
    conversation_id = saved(
        "right-key", agent=agent_with_key, secrets={"START": source}
    )

    with caplog.at_level(logging.WARNING):
        resumed = reopen(
            "right-key",
            conversation_id,
            secrets={
                "START": _read_back_under("another-key", source),
                "FRESH": "plain",
            },
        )

    registry = resumed.state.secret_registry
    assert registry.secret_sources["START"] == source
    assert registry.get_secrets_as_env_vars("$FRESH") == {"FRESH": "plain"}
    assert any(
        record.levelno == logging.WARNING and "START" in record.getMessage()
        for record in caplog.records
    )


@pytest.mark.parametrize(
    ("key", "header", "in_saved_state"),
    [
        ("right-key", "X-Auth-Token", False),
        ("right-key", "X-Tenant", True),
        (None, "X-Auth-Token", True),
    ],
    ids=["new-name", "saved-name-plain-header", "saved-name-without-cipher"],
)
def test_lookup_with_a_token_of_another_system_passed_on_a_resume_is_registered(
    agent_with_key, reopen, key, header, in_saved_state, saved
):
    """Tokens of other systems start like this SDK's cipher text. A lookup
    that carries one in a header is refused only where it could be a copy
    that was not decrypted and would replace a saved secret: not under a new
    name, not in a header that is never encrypted, not without a cipher."""
    token = FERNET_TOKEN_PREFIX + "-a-token-of-another-system"
    source = LookupSecret(url=URL, headers={header: token})
    conversation_id = saved(
        key,
        agent=agent_with_key,
        secrets={"FOREIGN": LookupSecret(url=URL)} if in_saved_state else None,
    )

    resumed = reopen(key, conversation_id, secrets={"FOREIGN": source})

    assert resumed.state.secret_registry.secret_sources["FOREIGN"] == source


@pytest.mark.parametrize("resume", [False, True], ids=["new", "resume"])
def test_secrets_passed_with_the_callers_own_agent_are_taken_as_given(
    agent_with_key, reopen, resume, saved
):
    """Only a load that adopts the saved agent can be a server passing back
    what it could not decrypt. With the caller's own agent the secrets are
    taken as given, also values that start like cipher text and replace a
    saved secret."""
    token = FERNET_TOKEN_PREFIX + "-a-token-the-user-supplied"
    lookup = LookupSecret(url=URL, headers={"Authorization": token})
    conversation_id = None
    if resume:
        conversation_id = saved(
            "right-key",
            agent=agent_with_key,
            secrets={"TOKEN": "old", "LOOKUP": LookupSecret(url=URL)},
        )

    conversation = reopen(
        "right-key",
        conversation_id,
        agent=agent_with_key,
        secrets={"TOKEN": token, "LOOKUP": lookup},
    )

    registry = conversation.state.secret_registry
    assert registry.get_secrets_as_env_vars("$TOKEN") == {"TOKEN": token}
    assert registry.secret_sources["LOOKUP"] == lookup


def test_plain_string_passed_on_a_resume_replaces_the_saved_secret(
    agent_with_key, reopen, saved
):
    """A plain string is the caller's own value, never a copy read back from a
    file, so it is registered even when it starts like cipher text."""
    token = FERNET_TOKEN_PREFIX + "-a-token-of-another-system"
    conversation_id = saved(
        "right-key", agent=agent_with_key, secrets={"OS_TOKEN": "old"}
    )

    resumed = reopen("right-key", conversation_id, secrets={"OS_TOKEN": token})

    registry = resumed.state.secret_registry
    assert registry.get_secrets_as_env_vars("$OS_TOKEN") == {"OS_TOKEN": token}


def test_secret_passed_on_a_resume_without_any_cipher_is_saved(
    tmp_path, agent_with_key, reopen, saved
):
    """A conversation that never had a cipher holds nothing encrypted, so a
    resume without one registers and saves what it is given, as before."""
    conversation_id = saved(None, agent=agent_with_key)

    resumed = reopen(None, conversation_id, secrets={"START": "start-value"})

    registry = resumed.state.secret_registry
    assert registry.get_secrets_as_env_vars("$START") == {"START": "start-value"}
    assert "START" in _persisted_secret_names(str(tmp_path))


def test_secret_passed_on_a_load_under_the_right_key_is_saved_without_a_warning(
    tmp_path, agent_with_key, reopen, caplog, saved
):
    """A resume that can read the state saves what it is given before the
    constructor returns, and has nothing to warn about."""
    conversation_id = saved("right-key", agent=agent_with_key)

    with caplog.at_level(logging.WARNING):
        reopen("right-key", conversation_id, secrets={"START": "start-value"}).close()

    assert "START" in _persisted_secret_names(str(tmp_path))
    assert not any(
        record.levelno == logging.WARNING and "START" in record.getMessage()
        for record in caplog.records
    )


def test_context_secrets_filled_in_on_a_load_under_the_right_key_are_saved(
    tmp_path, reopen, saved
):
    """The fill of an older state, which has the agent's context secrets but
    no registry entries, is saved by a load that can read the state."""
    agent = Agent(
        llm=LLM(model="gpt-4o-mini", api_key=SecretStr("agent-key"), usage_id="agent"),
        tools=[],
        agent_context=AgentContext(
            secrets={"CTX_TOKEN": "ctx-value", "CTX_LOOKUP": LookupSecret(url=URL)}
        ),
    )
    conversation_id = saved("right-key", agent=agent)
    base_state = _saved_state_file(tmp_path)
    older = json.loads(base_state.read_text())
    older["secret_registry"]["secret_sources"] = {}
    base_state.write_text(json.dumps(older))

    reopen("right-key", conversation_id).close()

    assert _persisted_secret_names(str(tmp_path)) == {"CTX_TOKEN", "CTX_LOOKUP"}


def test_secret_passed_on_a_resume_is_saved_when_the_state_holds_a_token_of_another_system(  # noqa: E501
    tmp_path, agent_with_key, reopen, saved
):
    """One value the key reads means the key is right: a real Fernet token of
    another system, in a field that is never encrypted, must not stop later
    saves."""
    token = Cipher("the-key-of-another-system").encrypt(SecretStr("their-value"))
    assert token is not None
    foreign = LookupSecret(url=URL, headers={"X-Tenant": token})
    conversation_id = saved(
        "right-key", agent=agent_with_key, secrets={"FOREIGN": foreign}
    )
    assert token in _saved_state_file(tmp_path).read_text()

    reopen("right-key", conversation_id, secrets={"LATER": "later-value"}).close()

    assert "LATER" in _persisted_secret_names(str(tmp_path))


def test_load_under_another_key_keeps_saved_secrets_of_an_agent_without_a_key(
    tmp_path, reopen, saved
):
    """The agent holds no key (a local model): the secret the state holds is
    then the only value a save under another key would lose."""
    agent = Agent(llm=LLM(model="gpt-4o-mini", usage_id="agent"), tools=[])
    conversation_id = saved("right-key", agent=agent, secrets={"SAVED": "saved-value"})
    base_state = _saved_state_file(tmp_path)
    saved = base_state.read_bytes()

    reopen("another-key", conversation_id, secrets={"FRESH": "plain"}).close()

    _assert_not_written(base_state, saved)
    registry = reopen("right-key", conversation_id).state.secret_registry
    assert registry.get_secrets_as_env_vars("$SAVED") == {"SAVED": "saved-value"}


def test_static_secret_with_a_token_of_another_system_replaces_the_saved_secret(
    agent_with_key, reopen, saved
):
    """A static secret that has a value is not an undecrypted copy, whatever
    the value starts with."""
    token = FERNET_TOKEN_PREFIX + "-a-token-of-another-system"
    source = StaticSecret(value=SecretStr(token))
    conversation_id = saved(
        "right-key", agent=agent_with_key, secrets={"OS_TOKEN": "old"}
    )

    resumed = reopen("right-key", conversation_id, secrets={"OS_TOKEN": source})

    registry = resumed.state.secret_registry
    assert registry.get_secrets_as_env_vars("$OS_TOKEN") == {"OS_TOKEN": token}


def test_lookup_with_a_token_of_another_system_is_usable_on_a_load_that_cannot_decrypt(
    tmp_path, agent_with_key, reopen, saved
):
    """On a load that cannot decrypt nothing is refused: what is passed is
    kept in memory, also over a saved name."""
    token = FERNET_TOKEN_PREFIX + "-a-token-of-another-system"
    source = LookupSecret(url=URL, headers={"X-Auth-Token": token})
    conversation_id = saved(
        "right-key", agent=agent_with_key, secrets={"FOREIGN": LookupSecret(url=URL)}
    )
    base_state = _saved_state_file(tmp_path)
    saved = base_state.read_bytes()

    resumed = reopen("another-key", conversation_id, secrets={"FOREIGN": source})

    assert resumed.state.secret_registry.secret_sources["FOREIGN"] == source
    _assert_not_written(base_state, saved)


def test_undecrypted_copy_does_not_replace_a_context_secret_filled_in_on_the_same_load(
    tmp_path, reopen, saved
):
    """An older state has the agent's context secret but no registry entry. A
    server's copy of that name, read earlier under another key, must not
    replace the value the load has just filled in from the agent."""
    agent = Agent(
        llm=LLM(model="gpt-4o-mini", api_key=SecretStr("agent-key"), usage_id="agent"),
        tools=[],
        agent_context=AgentContext(secrets={"SHARED": "ctx-value"}),
    )
    conversation_id = saved("right-key", agent=agent)
    base_state = _saved_state_file(tmp_path)
    older = json.loads(base_state.read_text())
    older["secret_registry"]["secret_sources"] = {}
    base_state.write_text(json.dumps(older))
    copy = _read_back_under("another-key", StaticSecret(value=SecretStr("ctx-value")))

    resumed = reopen("right-key", conversation_id, secrets={"SHARED": copy})

    registry = resumed.state.secret_registry
    assert registry.get_secrets_as_env_vars("$SHARED") == {"SHARED": "ctx-value"}


@pytest.fixture
def agent_without_key() -> Agent:
    return Agent(llm=LLM(model="gpt-4o-mini", usage_id="agent"), tools=[])


def test_undecrypted_copy_passed_for_a_state_without_encrypted_values_is_not_saved(
    tmp_path, agent_without_key, reopen, saved
):
    """A saved state that holds nothing encrypted cannot show that the key of
    a load is wrong. The copy a server read under another key must not be
    written by that load all the same, and the good copy is saved once the
    right key is back."""
    conversation_id = saved("right-key", agent_without_key)
    base_state = _saved_state_file(tmp_path)
    before = base_state.read_bytes()
    static = StaticSecret(value=SecretStr("start-value"))
    lookup = LookupSecret(url=URL, headers={"Authorization": "Bearer h"})

    opened = reopen(
        "another-key",
        conversation_id,
        secrets={
            "S": _read_back_under("another-key", static),
            "L": _read_back_under("another-key", lookup),
        },
    )
    in_session = set(opened.state.secret_registry.secret_sources)
    opened.close()

    assert in_session == {"S", "L"}
    _assert_not_written(base_state, before)
    reopen("right-key", conversation_id, secrets={"S": static, "L": lookup}).close()
    restored = reopen("right-key", conversation_id)
    assert restored.state.secret_registry.secret_sources == {"S": static, "L": lookup}


def test_undecrypted_copy_is_not_saved_with_a_secret_passed_next_to_it(
    tmp_path, agent_without_key, reopen, saved
):
    """The save of a secret passed in the same call must not write the copy
    that is kept in memory: both are usable, one is on disk."""
    conversation_id = saved("right-key", agent_without_key)
    copy = _read_back_under("another-key", StaticSecret(value=SecretStr("v")))

    opened = reopen(
        "another-key",
        conversation_id,
        secrets={"COPY": copy, "PLAIN": LookupSecret(url=URL)},
    )
    in_session = set(opened.state.secret_registry.secret_sources)
    opened.close()

    assert in_session == {"COPY", "PLAIN"}
    assert _persisted_secret_names(str(tmp_path)) == {"PLAIN"}


def test_lookup_kept_in_memory_for_a_state_without_encrypted_values_is_reported(
    tmp_path, agent_without_key, reopen, saved, caplog
):
    """A lookup with a token of another system, kept in memory because the
    saved state cannot show that the key is right, is usable, is reported as
    unsaved, and is named in a warning that does not carry the token."""
    token = FERNET_TOKEN_PREFIX + "-a-token-of-another-system"
    source = LookupSecret(url=URL, headers={"X-Auth-Token": token})
    conversation_id = saved("right-key", agent_without_key)
    base_state = _saved_state_file(tmp_path)
    before = base_state.read_bytes()

    with caplog.at_level(logging.WARNING):
        opened = reopen("right-key", conversation_id, secrets={"FOREIGN": source})

    assert opened.state.secret_registry.secret_sources["FOREIGN"] == source
    assert opened.holds_unsaved_secrets is True
    _assert_not_written(base_state, before)
    assert any(
        record.levelno == logging.WARNING and "FOREIGN" in record.getMessage()
        for record in caplog.records
    )
    assert token not in caplog.text


@pytest.mark.parametrize(
    "look_alike",
    [FERNET_TOKEN_PREFIX + "B", FERNET_TOKEN_PREFIX + "A" * 94],
    ids=["bad-padding", "long-but-not-whole-blocks"],
)
def test_string_that_cannot_be_a_token_is_not_an_encrypted_value(
    tmp_path, agent_without_key, reopen, caplog, look_alike
):
    """A value that starts like cipher text but cannot be decoded as a token,
    or does not have a token's length, is the caller's own: the load does not
    fail on it, and the secret passed on the next resume is saved."""
    created = reopen("right-key", agent=agent_without_key)
    created.state.tags = {"note": look_alike}
    conversation_id = created.id
    created.close()
    assert look_alike in _saved_state_file(tmp_path).read_text()

    with caplog.at_level(logging.WARNING):
        reopen(
            "right-key", conversation_id, secrets={"NEW": LookupSecret(url=URL)}
        ).close()

    assert "NEW" in _persisted_secret_names(str(tmp_path))
    assert not any("NEW" in record.getMessage() for record in caplog.records)


def test_lookup_with_a_token_of_another_system_is_saved_when_the_state_shows_the_key(
    tmp_path, agent_with_key, reopen, saved
):
    """Where the saved state holds a value the key reads, the key is right,
    and a lookup with a token of another system under a new name is saved by
    the constructor like any other secret."""
    token = FERNET_TOKEN_PREFIX + "-a-token-of-another-system"
    conversation_id = saved("right-key", agent_with_key)

    reopen(
        "right-key",
        conversation_id,
        secrets={"FOREIGN": LookupSecret(url=URL, headers={"X-Auth-Token": token})},
    ).close()

    assert _persisted_secret_names(str(tmp_path)) == {"FOREIGN"}


@pytest.mark.parametrize("key", ["right-key", None], ids=["cipher", "no-cipher"])
@pytest.mark.parametrize("where", ["lookup-header", "tag"])
def test_plain_string_that_starts_like_cipher_text_is_not_an_encrypted_value(
    tmp_path, agent_without_key, reopen, caplog, key, where
):
    """A value of the caller's own that only starts like cipher text, in a
    state that holds nothing encrypted, is no sign of another key: the secret
    passed on the next resume is saved, and no warning says otherwise."""
    look_alike = FERNET_TOKEN_PREFIX + "tenant"
    created = reopen(
        key,
        agent=agent_without_key,
        secrets=(
            {"OS": LookupSecret(url=URL, headers={"X-Tenant": look_alike})}
            if where == "lookup-header"
            else None
        ),
    )
    if where == "tag":
        created.state.tags = {"note": look_alike}
    conversation_id = created.id
    created.close()
    assert look_alike in _saved_state_file(tmp_path).read_text()

    with caplog.at_level(logging.WARNING):
        reopen(key, conversation_id, secrets={"NEW": LookupSecret(url=URL)}).close()

    assert "NEW" in _persisted_secret_names(str(tmp_path))
    assert not any("NEW" in record.getMessage() for record in caplog.records)


@pytest.mark.parametrize("key", ["right-key", "another-key"])
@pytest.mark.parametrize("where", ["tag", "llm-key"])
def test_load_survives_a_string_that_starts_like_cipher_text_and_cannot_be_a_token(
    tmp_path, agent_with_key, reopen, saved, key, where
):
    """A file written by something else can hold a string that no token can
    be (here: a lone surrogate). The check of the saved state must not turn
    that into a load that fails."""
    conversation_id = saved("right-key", agent_with_key)
    base_state = _saved_state_file(tmp_path)
    data = json.loads(base_state.read_text())
    if where == "tag":
        data["tags"] = {"note": FERNET_TOKEN_PREFIX + "\ud800"}
    else:
        data["agent"]["llm"]["api_key"] = FERNET_TOKEN_PREFIX + "\ud800"
    base_state.write_text(json.dumps(data))

    loaded = reopen(key, conversation_id)

    assert loaded.id == conversation_id


@pytest.mark.parametrize("reader_key", ["another-key", None], ids=["other-key", "none"])
def test_secret_added_after_a_load_that_cannot_decrypt_leaves_the_saved_state_alone(
    tmp_path, agent_with_key, reopen, saved, caplog, reader_key
):
    """A secret added to a conversation that was opened without the right key
    is usable, and the saved state stays as it is: with the right key back,
    the agent's key and the saved secret are too."""
    conversation_id = saved("right-key", agent_with_key, {"SAVED": "saved-value"})
    base_state = _saved_state_file(tmp_path)
    before = base_state.read_bytes()

    resumed = reopen(reader_key, conversation_id)
    with caplog.at_level(logging.WARNING):
        resumed.update_secrets({"POSTED": "posted-secret-value"})

    registry = resumed.state.secret_registry
    assert registry.get_secrets_as_env_vars("$POSTED") == {
        "POSTED": "posted-secret-value"
    }
    _assert_not_written(base_state, before)
    assert "POSTED" in caplog.text
    assert "posted-secret-value" not in caplog.text
    resumed.close()
    restored = reopen("right-key", conversation_id)
    assert _agent_key(restored) == "agent-key"
    registry = restored.state.secret_registry
    assert registry.get_secrets_as_env_vars("$SAVED") == {"SAVED": "saved-value"}


@pytest.mark.parametrize("reader_key", ["another-key", None], ids=["other-key", "none"])
def test_token_with_a_stray_character_is_still_an_encrypted_value(
    tmp_path, agent_with_key, reopen, reader_key, saved
):
    """The cipher skips a character outside the base64 alphabet and reads the
    token around it. A state whose only token got such a character, by a hand
    edit, is therefore still one that another key cannot read and must not
    save."""
    conversation_id = saved("right-key", agent_with_key)
    base_state = _saved_state_file(tmp_path)
    token = json.loads(base_state.read_text())["agent"]["llm"]["api_key"]
    assert base_state.read_text().count(token) == 1
    altered = token[:40] + "\u00e9" + token[40:]
    base_state.write_text(base_state.read_text().replace(token, altered))
    edited = base_state.read_bytes()

    resumed = reopen(reader_key, conversation_id)
    resumed.update_secrets({"POSTED": "posted-value"})
    resumed.close()

    _assert_not_written(base_state, edited)
    assert _agent_key(reopen("right-key", conversation_id)) == "agent-key"


def test_secret_added_to_a_state_whose_only_token_is_one_of_another_system(
    tmp_path, agent_without_key, reopen, saved
):
    """A stated limit. A real token of another system kept as a plain value,
    in a state that holds nothing the cipher reads, counts as an encrypted
    value under the right key too: a secret added then is kept in memory, and
    the next save of the state writes it and ends that."""
    foreign = Cipher("the-key-of-another-system").encrypt(SecretStr("payload"))
    assert foreign is not None
    lookup = LookupSecret(url=URL, headers={"X-Tenant": foreign})
    conversation_id = saved("right-key", agent_without_key, {"OS": lookup})

    resumed = reopen("right-key", conversation_id)
    resumed.update_secrets({"POSTED": "posted-value"})

    assert _persisted_secret_names(str(tmp_path)) == {"OS"}
    assert resumed.holds_unsaved_secrets is True
    resumed.set_confirmation_policy(AlwaysConfirm())
    assert _persisted_secret_names(str(tmp_path)) == {"OS", "POSTED"}
    resumed.close()
    reopen("right-key", conversation_id, secrets={"NEXT": "next-value"}).close()
    assert "NEXT" in _persisted_secret_names(str(tmp_path))


def test_secret_written_by_a_retried_save_is_not_reported_as_unsaved(
    tmp_path, agent_with_key, reopen, saved, monkeypatch
):
    """A state change whose write failed stays pending, and the block that
    registers a secret retries it on exit. The file then holds the secret, so
    it is not reported as held in memory only."""
    conversation_id = saved("right-key", agent_with_key, {"OLD": "old"})
    resumed = reopen("another-key", conversation_id)
    write = LocalFileStore.write
    failures = [OSError(28, "No space left on device")]

    def fail_once(self, path, contents):
        if path.endswith(BASE_STATE) and failures:
            raise failures.pop()
        return write(self, path, contents)

    monkeypatch.setattr(LocalFileStore, "write", fail_once)
    with pytest.raises(OSError):
        resumed.set_confirmation_policy(AlwaysConfirm())

    resumed.update_secrets({"POSTED": "posted-value"})

    assert "POSTED" in _persisted_secret_names(str(tmp_path))
    assert resumed.holds_unsaved_secrets is False


def test_secret_kept_in_memory_stays_unsaved_when_the_next_save_fails(
    tmp_path, agent_with_key, reopen, saved, monkeypatch
):
    """Only a write that succeeded ends the protection: after a save that
    failed the file still holds what the load could not read, and the next
    secret is kept in memory as well."""
    conversation_id = saved("right-key", agent_with_key)
    base_state = _saved_state_file(tmp_path)
    before = base_state.read_bytes()
    opened = reopen("another-key", conversation_id)
    opened.update_secrets({"LATER": "later-value"})

    def refuse(self, path, contents):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(LocalFileStore, "write", refuse)
        with pytest.raises(OSError):
            opened.state.tags = {"note": "x"}

    assert opened.holds_unsaved_secrets is True
    opened.update_secrets({"MORE": "more-value"})
    _assert_not_written(base_state, before)


def test_undecrypted_copy_is_not_saved_when_the_state_only_holds_a_look_alike(
    tmp_path, agent_without_key, reopen
):
    """A plain value that only starts like cipher text does not show that the
    key is right either: the copy read under another key stays in memory."""
    created = reopen("right-key", agent=agent_without_key)
    created.state.tags = {"note": FERNET_TOKEN_PREFIX + "tenant"}
    conversation_id = created.id
    created.close()
    base_state = _saved_state_file(tmp_path)
    before = base_state.read_bytes()
    copy = _read_back_under("another-key", StaticSecret(value=SecretStr("v")))

    opened = reopen("another-key", conversation_id, secrets={"COPY": copy})

    assert "COPY" in opened.state.secret_registry.secret_sources
    assert opened.holds_unsaved_secrets is True
    _assert_not_written(base_state, before)


def test_secret_added_after_the_state_was_saved_anyway_is_saved(
    tmp_path, agent_with_key, reopen, saved
):
    """Once something else has saved the state in that session, there is
    nothing left to protect, and a secret added afterwards is saved again."""
    conversation_id = saved("right-key", agent_with_key, {"SAVED": "saved-value"})

    resumed = reopen("another-key", conversation_id)
    resumed.set_confirmation_policy(AlwaysConfirm())
    resumed.update_secrets({"POSTED": "posted-value"})

    assert "POSTED" in _persisted_secret_names(str(tmp_path))


@pytest.mark.parametrize("reader_key", ["another-key", None], ids=["other-key", "none"])
def test_secrets_held_in_memory_only_are_reported_until_the_state_is_saved(
    agent_with_key, reopen, saved, reader_key
):
    """A server must be able to tell that closing a conversation would lose
    secrets: the ones passed to a load that could not decrypt the state, and
    the ones added to it later. Any save of the state ends that."""
    conversation_id = saved("right-key", agent_with_key, {"OLD": "old"})

    passed = reopen(reader_key, conversation_id, secrets={"FRESH": "plain"})
    assert passed.holds_unsaved_secrets is True
    passed.set_confirmation_policy(AlwaysConfirm())
    assert passed.holds_unsaved_secrets is False


def test_secret_added_later_to_a_load_that_cannot_decrypt_is_reported_as_unsaved(
    agent_with_key, reopen, saved
):
    conversation_id = saved("right-key", agent_with_key, {"OLD": "old"})

    resumed = reopen("another-key", conversation_id)
    assert resumed.holds_unsaved_secrets is False
    resumed.update_secrets({"POSTED": "posted-value"})

    assert resumed.holds_unsaved_secrets is True


def test_no_unsaved_secrets_are_reported_when_closing_would_lose_nothing(reopen, saved):
    """Secrets that were saved are not reported, and neither are context
    secrets filled in on a load that could not decrypt: the next load fills
    them in again from the saved agent."""
    agent = Agent(
        llm=LLM(model="gpt-4o-mini", api_key=SecretStr("agent-key"), usage_id="agent"),
        tools=[],
        agent_context=AgentContext(secrets={"CTX": "ctx-value"}),
    )
    conversation_id = saved("right-key", agent, {"OLD": "old"})

    right = reopen("right-key", conversation_id, secrets={"FRESH": "plain"})
    assert right.holds_unsaved_secrets is False
    right.close()
    nothing_passed = reopen("another-key", conversation_id)
    assert nothing_passed.holds_unsaved_secrets is False
    nothing_passed.close()
    own_agent = reopen("another-key", conversation_id, agent=agent, secrets={"X": "x"})
    assert own_agent.holds_unsaved_secrets is False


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
