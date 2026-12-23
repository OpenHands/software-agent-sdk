"""Agent-server restore semantics for state owned by ``base_state.json``.

``confirmation_policy``, ``security_analyzer`` and ``secrets`` can change after a
conversation starts. Their only persisted home is the conversation's
``base_state.json``; ``meta.json`` does not carry them. These tests drive a real
``ConversationService`` through a restart (close, then a fresh service on the
same directory) and check that the changes survive, also for a fork made after
the restart (#4810).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from pydantic import SecretStr

# Registers the tools a project worker's agent is built with.
import openhands.tools.conversation_mentions  # noqa: F401
import openhands.tools.project  # noqa: F401
from openhands.agent_server.config import Config
from openhands.agent_server.conversation_service import ConversationService
from openhands.agent_server.event_service import EventService
from openhands.agent_server.models import UpdateConversationRequest
from openhands.agent_server.persistence import (
    PersistedProjects,
    PersistedSettings,
    ProjectItem,
    ServerStores,
)
from openhands.agent_server.utils import utc_now
from openhands.sdk import LLM, Agent
from openhands.sdk.conversation.impl.local_conversation import LocalConversation
from openhands.sdk.conversation.request import (
    StartChildConversationRequest,
    StartConversationRequest,
)
from openhands.sdk.profiles import OpenHandsAgentProfile
from openhands.sdk.secret import LookupSecret, StaticSecret
from openhands.sdk.security.confirmation_policy import (
    AlwaysConfirm,
    ConfirmRisky,
    NeverConfirm,
)
from openhands.sdk.security.llm_analyzer import LLMSecurityAnalyzer
from openhands.sdk.security.toolshield_llm_analyzer import (
    ToolShieldLLMSecurityAnalyzer,
)
from openhands.sdk.skills.skill import PUBLIC_SKILLS_ENABLED_ENV
from openhands.sdk.utils.cipher import Cipher
from openhands.sdk.workspace import LocalWorkspace


pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="The agent-server conversation service targets Unix hosts.",
)


def _request(workspace_dir) -> StartConversationRequest:
    return StartConversationRequest(
        agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
        workspace=LocalWorkspace(working_dir=str(workspace_dir)),
        confirmation_policy=NeverConfirm(),
        secrets={"START_TOKEN": StaticSecret(value=SecretStr("start-value"))},
    )


@pytest.mark.asyncio
async def test_mutations_survive_a_server_restart_and_a_later_fork(tmp_path):
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    cipher = Cipher("restore-mutations-key")

    async with ConversationService(
        conversations_dir=conversations_dir, cipher=cipher
    ) as service:
        info, _ = await service.start_conversation(_request(workspace_dir))
        event_service = await service.get_event_service(info.id)
        assert event_service is not None
        await event_service.set_confirmation_policy(AlwaysConfirm())
        await event_service.set_security_analyzer(LLMSecurityAnalyzer())
        await event_service.update_secrets({"ADDED_TOKEN": "added-value"})

    meta = json.loads((conversations_dir / info.id.hex / "meta.json").read_text())
    for field in ("confirmation_policy", "security_analyzer", "secrets"):
        assert field not in meta

    async with ConversationService(
        conversations_dir=conversations_dir, cipher=cipher
    ) as service:
        restored = await service.get_event_service(info.id)
        assert restored is not None
        state = await restored.get_state()
        assert isinstance(state.confirmation_policy, AlwaysConfirm)
        assert isinstance(state.security_analyzer, LLMSecurityAnalyzer)
        secrets = state.secret_registry.secret_sources
        assert secrets["START_TOKEN"].get_value() == "start-value"
        assert secrets["ADDED_TOKEN"].get_value() == "added-value"

        fork_info = await service.fork_conversation(info.id)
        assert fork_info is not None
        fork_service = await service.get_event_service(fork_info.id)
        assert fork_service is not None
        fork_state = await fork_service.get_state()
        assert isinstance(fork_state.confirmation_policy, AlwaysConfirm)
        assert isinstance(fork_state.security_analyzer, LLMSecurityAnalyzer)
        fork_secrets = fork_state.secret_registry.secret_sources
        assert fork_secrets["START_TOKEN"].get_value() == "start-value"
        assert fork_secrets["ADDED_TOKEN"].get_value() == "added-value"


@pytest.mark.asyncio
async def test_secrets_an_older_server_left_in_meta_json_are_kept(tmp_path):
    """Older servers kept start-time secrets in meta.json and could leave them
    out of base_state.json. The first resume takes over the ones base_state.json
    lacks; a value it already has wins over the older copy."""
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    cipher = Cipher("restore-mutations-key")

    async with ConversationService(
        conversations_dir=conversations_dir, cipher=cipher
    ) as service:
        info, _ = await service.start_conversation(_request(workspace_dir))
        event_service = await service.get_event_service(info.id)
        assert event_service is not None
        await event_service.update_secrets({"START_TOKEN": "changed-value"})

    meta_file = conversations_dir / info.id.hex / "meta.json"
    meta = json.loads(meta_file.read_text())
    meta["secrets"] = {
        name: StaticSecret(value=SecretStr(value)).model_dump(
            mode="json", context={"cipher": cipher}
        )
        for name, value in {
            "START_TOKEN": "start-value",
            "ONLY_IN_META": "legacy-value",
        }.items()
    }
    meta_file.write_text(json.dumps(meta))

    async with ConversationService(
        conversations_dir=conversations_dir, cipher=cipher
    ) as service:
        restored = await service.get_event_service(info.id)
        assert restored is not None
        secrets = (await restored.get_state()).secret_registry.secret_sources
        assert secrets["ONLY_IN_META"].get_value() == "legacy-value"
        assert secrets["START_TOKEN"].get_value() == "changed-value"

    assert "secrets" not in json.loads(meta_file.read_text())
    base_state = json.loads((meta_file.parent / "base_state.json").read_text())
    assert "ONLY_IN_META" in base_state["secret_registry"]["secret_sources"]


@pytest.mark.asyncio
@pytest.mark.parametrize("archived_by_older_server", [False, True])
async def test_archive_before_the_first_load_keeps_secrets_an_older_server_left(
    tmp_path, archived_by_older_server
):
    """Archiving and unarchiving write meta.json without loading the
    conversation, and an archived conversation cannot be loaded. The secrets an
    older server left in meta.json stay there until the first load takes them
    over."""
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    cipher = Cipher("restore-mutations-key")

    async with ConversationService(
        conversations_dir=conversations_dir, cipher=cipher
    ) as service:
        info, _ = await service.start_conversation(
            _request(workspace_dir).model_copy(update={"secrets": {}})
        )

    meta_file = conversations_dir / info.id.hex / "meta.json"
    meta = json.loads(meta_file.read_text())
    meta["secrets"] = {
        "ONLY_IN_META": StaticSecret(value=SecretStr("legacy-value")).model_dump(
            mode="json", context={"cipher": cipher}
        )
    }
    if archived_by_older_server:
        meta["archived_at"] = utc_now().isoformat()
    meta_file.write_text(json.dumps(meta))

    async with ConversationService(
        conversations_dir=conversations_dir, cipher=cipher
    ) as service:
        if not archived_by_older_server:
            await service.set_conversation_archived(info.id, archived=True)
            on_disk = json.loads(meta_file.read_text())
            assert on_disk["archived_at"] is not None
            assert "ONLY_IN_META" in on_disk["secrets"]
        assert await service.get_event_service(info.id) is None
        await service.set_conversation_archived(info.id, archived=False)
        on_disk = json.loads(meta_file.read_text())
        assert on_disk["archived_at"] is None
        assert "ONLY_IN_META" in on_disk["secrets"]

        restored = await service.get_event_service(info.id)
        assert restored is not None
        secrets = (await restored.get_state()).secret_registry.secret_sources
        assert secrets["ONLY_IN_META"].get_value() == "legacy-value"

    assert "secrets" not in json.loads(meta_file.read_text())
    base_state = json.loads((meta_file.parent / "base_state.json").read_text())
    assert "ONLY_IN_META" in base_state["secret_registry"]["secret_sources"]


_NON_UTF8_LOCALE_SCRIPT = """
import asyncio, json, sys
from pathlib import Path

from pydantic import SecretStr

from openhands.agent_server.conversation_service import ConversationService
from openhands.sdk import LLM, Agent
from openhands.sdk.conversation.request import StartConversationRequest
from openhands.sdk.secret import StaticSecret
from openhands.sdk.utils.cipher import Cipher
from openhands.sdk.workspace import LocalWorkspace

root = Path(sys.argv[1])
cipher = Cipher("restore-mutations-key")


def service():
    return ConversationService(conversations_dir=root / "conversations", cipher=cipher)


async def main():
    ids = []
    async with service() as created:
        for _ in range(2):
            info, _ = await created.start_conversation(
                StartConversationRequest(
                    agent=Agent(llm=LLM(model="gpt-4o", usage_id="test-llm"), tools=[]),
                    workspace=LocalWorkspace(working_dir=str(root / "workspace")),
                )
            )
            ids.append(info.id)
    for conversation_id in ids:
        meta_file = root / "conversations" / conversation_id.hex / "meta.json"
        meta = json.loads(meta_file.read_bytes())
        meta["title"] = "\\u3053\\u3093\\u306b\\u3061\\u306f"
        meta["secrets"] = {
            "ONLY_IN_META": StaticSecret(value=SecretStr("legacy-value")).model_dump(
                mode="json", context={"cipher": cipher}
            )
        }
        meta_file.write_bytes(json.dumps(meta, ensure_ascii=False).encode("utf-8"))

    async with service() as restarted:
        loaded_first, archived_first = ids
        await restarted.set_conversation_archived(archived_first, archived=True)
        await restarted.set_conversation_archived(archived_first, archived=False)
        for name, conversation_id in zip(("LOADED", "ARCHIVED"), ids):
            restored = await restarted.get_event_service(conversation_id)
            secrets = (await restored.get_state()).secret_registry.secret_sources
            print(name, secrets["ONLY_IN_META"].get_value())


asyncio.run(main())
"""


def test_meta_json_is_read_as_utf8_whatever_the_locale(tmp_path):
    """meta.json is UTF-8, and a title can put non-ASCII text in it. The two
    places that read it for an older server's secrets (the first load, and the
    archive of an unloaded conversation) must not use the locale's encoding.
    Only a child interpreter can have another default encoding."""
    (tmp_path / "workspace").mkdir()
    env = {
        **os.environ,
        "PYTHONUTF8": "0",
        "PYTHONCOERCECLOCALE": "0",
        "LC_ALL": "C",
        "LANG": "C",
        "PYTHONIOENCODING": "utf-8",
        "OPENHANDS_SUPPRESS_BANNER": "1",
    }
    result = subprocess.run(
        [sys.executable, "-c", _NON_UTF8_LOCALE_SCRIPT, str(tmp_path)],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert "LOADED legacy-value" in result.stdout
    assert "ARCHIVED legacy-value" in result.stdout


@pytest.mark.asyncio
async def test_fork_keeps_secret_values_on_a_server_without_a_cipher(tmp_path):
    """Without a cipher the fork's base_state.json has no secret values, so the
    server hands the fork the ones its source holds in memory."""
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()

    async with ConversationService(
        conversations_dir=tmp_path / "conversations"
    ) as service:
        info, _ = await service.start_conversation(_request(workspace_dir))
        event_service = await service.get_event_service(info.id)
        assert event_service is not None
        await event_service.update_secrets({"ADDED_TOKEN": "added-value"})

        fork_info = await service.fork_conversation(info.id)
        assert fork_info is not None
        fork_service = await service.get_event_service(fork_info.id)
        assert fork_service is not None
        secrets = (await fork_service.get_state()).secret_registry.secret_sources
        assert secrets["START_TOKEN"].get_value() == "start-value"
        assert secrets["ADDED_TOKEN"].get_value() == "added-value"


@pytest.mark.asyncio
async def test_fork_keeps_the_analyzers_key_on_a_server_without_a_cipher(tmp_path):
    """The key inside a security analyzer is a secret as well: without a cipher
    it is not in the fork's base_state.json, so the server hands it over too."""
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    request = _request(workspace_dir).model_copy(
        update={
            "security_analyzer": ToolShieldLLMSecurityAnalyzer(
                llm=LLM(
                    model="openai/guard",
                    api_key=SecretStr("guard-key"),
                    usage_id="guard",
                )
            )
        }
    )

    async with ConversationService(
        conversations_dir=tmp_path / "conversations"
    ) as service:
        info, _ = await service.start_conversation(request)
        source_service = await service.get_event_service(info.id)
        assert source_service is not None

        fork_info = await service.fork_conversation(info.id)
        assert fork_info is not None
        fork_service = await service.get_event_service(fork_info.id)
        assert fork_service is not None
        analyzer = (await fork_service.get_state()).security_analyzer
        assert isinstance(analyzer, ToolShieldLLMSecurityAnalyzer)
        assert isinstance(analyzer.llm.api_key, SecretStr)
        assert analyzer.llm.api_key.get_secret_value() == "guard-key"
        assert analyzer is not (await source_service.get_state()).security_analyzer


@pytest.mark.asyncio
async def test_conversations_started_from_one_request_have_their_own_analyzer(
    tmp_path,
):
    """An analyzer can keep per-conversation history, so two conversations
    never share one, also when the same request object starts both."""
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    request = _request(workspace_dir).model_copy(
        update={"security_analyzer": LLMSecurityAnalyzer()}
    )

    async with ConversationService(
        conversations_dir=tmp_path / "conversations"
    ) as service:
        analyzers = []
        for _ in range(2):
            info, _ = await service.start_conversation(request)
            event_service = await service.get_event_service(info.id)
            assert event_service is not None
            analyzers.append((await event_service.get_state()).security_analyzer)

    assert all(isinstance(analyzer, LLMSecurityAnalyzer) for analyzer in analyzers)
    assert analyzers[0] is not analyzers[1]
    assert all(analyzer is not request.security_analyzer for analyzer in analyzers)


@pytest.mark.asyncio
async def test_retry_of_a_create_that_failed_halfway_gets_the_requested_settings(
    tmp_path,
):
    """A create can fail after base_state.json is written. The retry with the
    same id is still a create: it applies the request's policy and analyzer."""
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    request = _request(workspace_dir).model_copy(
        update={
            "conversation_id": uuid4(),
            "confirmation_policy": AlwaysConfirm(),
            "security_analyzer": LLMSecurityAnalyzer(),
        }
    )
    update_secrets = LocalConversation.update_secrets
    calls = 0

    def fail_the_first_save(self, secrets):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise OSError(28, "No space left on device")
        return update_secrets(self, secrets)

    async with ConversationService(
        conversations_dir=tmp_path / "conversations"
    ) as service:
        with patch.object(LocalConversation, "update_secrets", fail_the_first_save):
            with pytest.raises(OSError):
                await service.start_conversation(request)
            info, _ = await service.start_conversation(request)

        event_service = await service.get_event_service(info.id)
        assert event_service is not None
        state = await event_service.get_state()
        assert isinstance(state.confirmation_policy, AlwaysConfirm)
        assert isinstance(state.security_analyzer, LLMSecurityAnalyzer)


@pytest.mark.asyncio
async def test_child_inherits_what_its_parent_has_now(tmp_path):
    """A child started on a real service gets the parent's current policy,
    analyzer and secrets, changes made after the parent's start included, in
    its own base_state.json and not in its meta.json."""
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()

    async with ConversationService(
        conversations_dir=conversations_dir,
        conversation_worktree_root=tmp_path / "worktrees",
        cipher=Cipher("restore-mutations-key"),
    ) as service:
        parent, _ = await service.start_conversation(_request(workspace_dir))
        parent_service = await service.get_event_service(parent.id)
        assert parent_service is not None
        await parent_service.set_confirmation_policy(AlwaysConfirm())
        await parent_service.set_security_analyzer(LLMSecurityAnalyzer())
        await parent_service.update_secrets({"ADDED_TOKEN": "added-value"})

        with patch.object(EventService, "run", new=AsyncMock()):
            child = await service.start_child_conversation(
                parent.id, StartChildConversationRequest(task="Reply with ok.")
            )
        assert child is not None
        child_service = await service.get_event_service(child.conversation_id)
        assert child_service is not None
        parent_state = await parent_service.get_state()
        child_state = await child_service.get_state()

        assert isinstance(child_state.confirmation_policy, AlwaysConfirm)
        assert isinstance(child_state.security_analyzer, LLMSecurityAnalyzer)
        assert child_state.security_analyzer is not parent_state.security_analyzer
        secrets = child_state.secret_registry.secret_sources
        assert secrets["START_TOKEN"].get_value() == "start-value"
        assert secrets["ADDED_TOKEN"].get_value() == "added-value"

    child_dir = conversations_dir / child.conversation_id.hex
    base_state = json.loads((child_dir / "base_state.json").read_text())
    assert base_state["confirmation_policy"]["kind"] == "AlwaysConfirm"
    assert base_state["security_analyzer"]["kind"] == "LLMSecurityAnalyzer"
    assert set(base_state["secret_registry"]["secret_sources"]) == {
        "START_TOKEN",
        "ADDED_TOKEN",
    }
    meta = json.loads((child_dir / "meta.json").read_text())
    assert not {"confirmation_policy", "security_analyzer", "secrets"} & set(meta)


@pytest.mark.asyncio
async def test_project_worker_inherits_what_its_coordinator_has_now(
    tmp_path, monkeypatch
):
    """A project worker started on a real service gets its coordinator's
    current policy, analyzer and secrets, the secrets narrowed to its agent
    profile's secret_refs, in its own base_state.json and not in its meta.json.
    The start does not wait for the coordinator's state lock, which the step
    that starts a worker holds."""
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    monkeypatch.setenv("OH_PERSISTENCE_DIR", str(tmp_path / ".openhands"))
    monkeypatch.setenv(PUBLIC_SKILLS_ENABLED_ENV, "false")
    stores = ServerStores.from_config(
        Config(secret_key=SecretStr("restore-mutations-key"))
    )
    stores.settings.save(PersistedSettings(experimental_features={"projects": True}))
    stores.llm_profiles.save("default", LLM(model="gpt-4o", usage_id="test-llm"))
    coordinator_profile = OpenHandsAgentProfile(
        name="coordinator", llm_profile_ref="default", tools=[]
    )
    worker_profile = OpenHandsAgentProfile(
        name="worker", llm_profile_ref="default", tools=[], secret_refs=["ALLOWED"]
    )
    stores.agent_profiles.save(coordinator_profile)
    stores.agent_profiles.save(worker_profile)
    project = ProjectItem(name="P", worker_agent_profile_id=worker_profile.id)
    stores.projects.save(PersistedProjects(projects=[project]))

    async with ConversationService(
        conversations_dir=conversations_dir,
        conversation_worktree_root=tmp_path / "worktrees",
        stores=stores,
        cipher=stores.cipher,
    ) as service:
        coordinator = await service.projects.start_coordinator(
            project.id.hex, str(workspace_dir), agent_profile_id=coordinator_profile.id
        )
        project.coordinator_conversation_id = coordinator.id
        stores.projects.save(PersistedProjects(projects=[project]))
        coordinator_service = await service.get_event_service(coordinator.id)
        assert coordinator_service is not None
        coordinator_state = await coordinator_service.get_state()
        assert isinstance(coordinator_state.confirmation_policy, NeverConfirm)
        assert coordinator_state.security_analyzer is None
        assert not coordinator_state.secret_registry.secret_sources
        await coordinator_service.set_confirmation_policy(AlwaysConfirm())
        await coordinator_service.set_security_analyzer(LLMSecurityAnalyzer())
        await coordinator_service.update_secrets(
            {"ALLOWED": "allowed-value", "OTHER": "other-value"}
        )
        request = StartChildConversationRequest(task="Reply with ok.", title="Worker")
        loop = asyncio.get_running_loop()

        def start_worker_inside_a_step():
            with coordinator_state:
                return asyncio.run_coroutine_threadsafe(
                    service.start_child_conversation(coordinator.id, request), loop
                ).result(timeout=30)

        with patch.object(EventService, "run", new=AsyncMock()):
            worker = await loop.run_in_executor(None, start_worker_inside_a_step)
        assert worker is not None
        worker_service = await service.get_event_service(worker.conversation_id)
        assert worker_service is not None
        worker_state = await worker_service.get_state()

        assert isinstance(worker_state.confirmation_policy, AlwaysConfirm)
        assert isinstance(worker_state.security_analyzer, LLMSecurityAnalyzer)
        assert worker_state.security_analyzer is not coordinator_state.security_analyzer
        secrets = worker_state.secret_registry.secret_sources
        assert set(secrets) == {"ALLOWED"}
        assert secrets["ALLOWED"].get_value() == "allowed-value"
        coordinator_secrets = coordinator_state.secret_registry.secret_sources
        assert set(coordinator_secrets) == {"ALLOWED", "OTHER"}
        assert secrets["ALLOWED"] is not coordinator_secrets["ALLOWED"]

    worker_dir = conversations_dir / worker.conversation_id.hex
    base_state = json.loads((worker_dir / "base_state.json").read_text())
    assert base_state["confirmation_policy"]["kind"] == "AlwaysConfirm"
    assert base_state["security_analyzer"]["kind"] == "LLMSecurityAnalyzer"
    assert set(base_state["secret_registry"]["secret_sources"]) == {"ALLOWED"}
    meta = json.loads((worker_dir / "meta.json").read_text())
    assert not {
        "confirmation_policy",
        "security_analyzer",
        "secrets",
        "secrets_encrypted",
    } & set(meta)


@pytest.mark.asyncio
async def test_unreadable_legacy_meta_secret_costs_only_itself(tmp_path):
    """One legacy secret this server cannot parse (a secret kind it does not
    know) is left behind, and so is one an older server without a key stored
    without its value. The conversation loads, and the other legacy secrets in
    the same file are still taken over."""
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    cipher = Cipher("restore-mutations-key")

    async with ConversationService(
        conversations_dir=conversations_dir, cipher=cipher
    ) as service:
        info, _ = await service.start_conversation(_request(workspace_dir))

    meta_file = conversations_dir / info.id.hex / "meta.json"
    meta = json.loads(meta_file.read_text())
    meta["secrets"] = {
        "GONE": {"kind": "SecretKindFromARemovedPlugin"},
        "REDACTED": StaticSecret(value=SecretStr("lost-value")).model_dump(mode="json"),
        "ONLY_IN_META": StaticSecret(value=SecretStr("legacy-value")).model_dump(
            mode="json", context={"cipher": cipher}
        ),
    }
    meta_file.write_text(json.dumps(meta))

    async with ConversationService(
        conversations_dir=conversations_dir, cipher=cipher
    ) as service:
        restored = await service.get_event_service(info.id)
        assert restored is not None
        secrets = (await restored.get_state()).secret_registry.secret_sources
        assert set(secrets) == {"START_TOKEN", "ONLY_IN_META"}
        assert secrets["START_TOKEN"].get_value() == "start-value"
        assert secrets["ONLY_IN_META"].get_value() == "legacy-value"


@pytest.mark.asyncio
async def test_start_request_for_an_existing_id_does_not_reseed_its_state(tmp_path):
    """A second start request with the id of an existing conversation returns
    that conversation: its policy, analyzer and secrets stay as saved, whether
    it is loaded or not, whatever the request carries."""
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    cipher = Cipher("restore-mutations-key")
    conversation_id = uuid4()
    first = _request(workspace_dir).model_copy(
        update={
            "conversation_id": conversation_id,
            "confirmation_policy": AlwaysConfirm(),
            "security_analyzer": LLMSecurityAnalyzer(),
        }
    )
    again = first.model_copy(
        update={
            "confirmation_policy": ConfirmRisky(),
            "security_analyzer": None,
            "secrets": {
                "START_TOKEN": StaticSecret(value=SecretStr("second-value")),
                "EXTRA": StaticSecret(value=SecretStr("extra-value")),
            },
        }
    )

    async def assert_unchanged(service: ConversationService) -> None:
        event_service = await service.get_event_service(conversation_id)
        assert event_service is not None
        state = await event_service.get_state()
        assert isinstance(state.confirmation_policy, AlwaysConfirm)
        assert isinstance(state.security_analyzer, LLMSecurityAnalyzer)
        secrets = state.secret_registry.secret_sources
        assert set(secrets) == {"START_TOKEN"}
        assert secrets["START_TOKEN"].get_value() == "start-value"

    async with ConversationService(
        conversations_dir=conversations_dir, cipher=cipher
    ) as service:
        await service.start_conversation(first)
        _, started = await service.start_conversation(again)
        assert not started
        await assert_unchanged(service)

    async with ConversationService(
        conversations_dir=conversations_dir, cipher=cipher
    ) as service:
        _, started = await service.start_conversation(again)
        assert not started
        await assert_unchanged(service)


@pytest.mark.parametrize(
    ("legacy_secret", "load_cipher"),
    [
        (StaticSecret(value=SecretStr("legacy-value")), Cipher("another-key")),
        (LookupSecret(url="https://example.test/legacy"), Cipher("another-key")),
        (StaticSecret(value=SecretStr("legacy-value")), None),
    ],
    ids=[
        "static-secret-another-key",
        "lookup-secret-another-key",
        "static-secret-no-key",
    ],
)
@pytest.mark.asyncio
async def test_legacy_secrets_this_key_cannot_decrypt_do_not_cost_the_agent_its_key(
    tmp_path, legacy_secret, load_cipher
):
    """A load that cannot decrypt the files (another key, or none) takes
    nothing over from an older meta.json, whatever kind of secret it holds, so
    it does not save the state: with the right key back, the agent's key and
    the saved secrets are too."""
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    cipher = Cipher("restore-mutations-key")
    request = _request(workspace_dir).model_copy(
        update={
            "agent": Agent(
                llm=LLM(
                    model="gpt-4o", api_key=SecretStr("agent-key"), usage_id="test-llm"
                ),
                tools=[],
            )
        }
    )

    async with ConversationService(
        conversations_dir=conversations_dir, cipher=cipher
    ) as service:
        info, _ = await service.start_conversation(request)

    meta_file = conversations_dir / info.id.hex / "meta.json"
    meta = json.loads(meta_file.read_text())
    meta["secrets"] = {
        "ONLY_IN_META": legacy_secret.model_dump(
            mode="json", context={"cipher": cipher}
        )
    }
    meta_file.write_text(json.dumps(meta))
    base_state_file = meta_file.parent / "base_state.json"
    saved_state = base_state_file.read_text()

    async with ConversationService(
        conversations_dir=conversations_dir, cipher=load_cipher
    ) as service:
        assert await service.get_event_service(info.id) is not None
    assert base_state_file.read_text() == saved_state

    async with ConversationService(
        conversations_dir=conversations_dir, cipher=cipher
    ) as service:
        restored = await service.get_event_service(info.id)
        assert restored is not None
        state = await restored.get_state()
        api_key = state.agent.llm.api_key
        assert isinstance(api_key, SecretStr)
        assert api_key.get_secret_value() == "agent-key"
        secrets = state.secret_registry.secret_sources
        assert secrets["START_TOKEN"].get_value() == "start-value"


LEGACY_SECRETS = {
    "LEGACY_STATIC": StaticSecret(value=SecretStr("legacy-value")),
    "LEGACY_PLAIN": LookupSecret(url="https://example.test/legacy"),
    "LEGACY_HEADER": LookupSecret(
        url="https://example.test/header",
        headers={"Authorization": "Bearer header-value"},
    ),
}


async def _conversation_an_older_server_left(tmp_path, cipher):
    """A conversation whose meta.json still has the ``secrets`` key of an
    older server, with three kinds of secret that base_state.json lacks.
    Returns the conversations directory, the id, and that key as on disk."""
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    request = _request(workspace_dir).model_copy(
        update={
            "agent": Agent(
                llm=LLM(
                    model="gpt-4o", api_key=SecretStr("agent-key"), usage_id="test-llm"
                ),
                tools=[],
            )
        }
    )
    async with ConversationService(
        conversations_dir=conversations_dir, cipher=cipher
    ) as service:
        info, _ = await service.start_conversation(request)
    meta_file = conversations_dir / info.id.hex / "meta.json"
    meta = json.loads(meta_file.read_text())
    meta["secrets"] = {
        name: source.model_dump(mode="json", context={"cipher": cipher})
        for name, source in LEGACY_SECRETS.items()
    }
    meta_file.write_text(json.dumps(meta))
    return conversations_dir, info.id, meta["secrets"]


@pytest.mark.parametrize(
    "load_cipher", [Cipher("another-key"), None], ids=["another-key", "no-key"]
)
@pytest.mark.asyncio
async def test_legacy_secrets_survive_a_load_that_cannot_decrypt(tmp_path, load_cipher):
    """A load that cannot decrypt the files takes nothing over from an older
    meta.json, and leaves the secrets where they are: the first load under
    the right key still takes them over, with their values."""
    cipher = Cipher("restore-mutations-key")
    (
        conversations_dir,
        conversation_id,
        on_disk,
    ) = await _conversation_an_older_server_left(tmp_path, cipher)
    meta_file = conversations_dir / conversation_id.hex / "meta.json"
    base_state_file = meta_file.parent / "base_state.json"
    saved_state = base_state_file.read_text()

    async with ConversationService(
        conversations_dir=conversations_dir, cipher=load_cipher
    ) as service:
        assert await service.get_event_service(conversation_id) is not None
        # One more write of meta.json in the same session.
        await service.update_conversation(
            conversation_id, UpdateConversationRequest(title="renamed")
        )
    assert base_state_file.read_text() == saved_state
    assert json.loads(meta_file.read_text())["secrets"] == on_disk

    async with ConversationService(
        conversations_dir=conversations_dir, cipher=cipher
    ) as service:
        restored = await service.get_event_service(conversation_id)
        assert restored is not None
        state = await restored.get_state()
        api_key = state.agent.llm.api_key
        assert isinstance(api_key, SecretStr)
        assert api_key.get_secret_value() == "agent-key"
        secrets = state.secret_registry.secret_sources
        assert secrets["START_TOKEN"].get_value() == "start-value"
        assert secrets["LEGACY_STATIC"].get_value() == "legacy-value"
        assert secrets["LEGACY_PLAIN"] == LEGACY_SECRETS["LEGACY_PLAIN"]
        assert secrets["LEGACY_HEADER"] == LEGACY_SECRETS["LEGACY_HEADER"]
    # Taken over: base_state.json owns them now.
    assert "secrets" not in json.loads(meta_file.read_text())


@pytest.mark.asyncio
async def test_plain_value_that_starts_like_cipher_text_does_not_stop_the_take_over(
    tmp_path,
):
    """A header value of the caller's own that only starts like cipher text is
    not an encrypted value this server cannot read: under the right key the
    older secrets are taken over all the same."""
    cipher = Cipher("restore-mutations-key")
    conversations_dir, conversation_id, _ = await _conversation_an_older_server_left(
        tmp_path, cipher
    )
    meta_file = conversations_dir / conversation_id.hex / "meta.json"
    tenant = LookupSecret(
        url="https://example.test/tenant", headers={"X-Tenant": "gAAAAAtenant"}
    )
    meta = json.loads(meta_file.read_text())
    meta["secrets"]["LEGACY_TENANT"] = tenant.model_dump(
        mode="json", context={"cipher": cipher}
    )
    meta_file.write_text(json.dumps(meta))

    async with ConversationService(
        conversations_dir=conversations_dir, cipher=cipher
    ) as service:
        restored = await service.get_event_service(conversation_id)
        assert restored is not None
        secrets = (await restored.get_state()).secret_registry.secret_sources
        assert secrets["LEGACY_TENANT"] == tenant
        assert secrets["LEGACY_STATIC"].get_value() == "legacy-value"
    assert "secrets" not in json.loads(meta_file.read_text())


@pytest.mark.parametrize(
    "load_cipher", [Cipher("another-key"), None], ids=["another-key", "no-key"]
)
@pytest.mark.asyncio
async def test_legacy_token_with_a_stray_character_survives_a_load_that_cannot_decrypt(
    tmp_path, load_cipher
):
    """An older secret whose token got one character outside ASCII, by a hand
    edit, is still read by the key that wrote it. When it is the only token
    in the two files, a load that cannot decrypt must still leave it in
    meta.json, like any other token."""
    cipher = Cipher("restore-mutations-key")
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    # No agent key and no start-time secret: base_state.json holds no token.
    request = _request(workspace_dir).model_copy(update={"secrets": {}})
    async with ConversationService(
        conversations_dir=conversations_dir, cipher=cipher
    ) as service:
        info, _ = await service.start_conversation(request)
    meta_file = conversations_dir / info.id.hex / "meta.json"
    assert "gAAAAA" not in (meta_file.parent / "base_state.json").read_text()
    legacy = LEGACY_SECRETS["LEGACY_STATIC"].model_dump(
        mode="json", context={"cipher": cipher}
    )
    legacy["value"] = legacy["value"][:40] + "\u00e9" + legacy["value"][40:]
    assert cipher.try_decrypt_str(legacy["value"]) == "legacy-value"
    meta = json.loads(meta_file.read_text())
    meta["secrets"] = {"LEGACY_STATIC": legacy}
    meta_file.write_text(json.dumps(meta))

    async with ConversationService(
        conversations_dir=conversations_dir, cipher=load_cipher
    ) as service:
        assert await service.get_event_service(info.id) is not None
        await service.update_conversation(
            info.id, UpdateConversationRequest(title="renamed")
        )
    assert json.loads(meta_file.read_text())["secrets"] == {"LEGACY_STATIC": legacy}

    async with ConversationService(
        conversations_dir=conversations_dir, cipher=cipher
    ) as service:
        restored = await service.get_event_service(info.id)
        assert restored is not None
        secrets = (await restored.get_state()).secret_registry.secret_sources
        assert secrets["LEGACY_STATIC"].get_value() == "legacy-value"
    assert "secrets" not in json.loads(meta_file.read_text())


@pytest.mark.asyncio
async def test_archiving_a_loaded_conversation_keeps_the_legacy_secrets(tmp_path):
    """Archiving writes meta.json for a conversation that is loaded. After a
    load that could not take the legacy secrets over, they stay in the file."""
    cipher = Cipher("restore-mutations-key")
    (
        conversations_dir,
        conversation_id,
        on_disk,
    ) = await _conversation_an_older_server_left(tmp_path, cipher)
    meta_file = conversations_dir / conversation_id.hex / "meta.json"

    async with ConversationService(
        conversations_dir=conversations_dir, cipher=Cipher("another-key")
    ) as service:
        assert await service.get_event_service(conversation_id) is not None
        await service.set_conversation_archived(conversation_id, archived=True)
        archived = json.loads(meta_file.read_text())
        await service.set_conversation_archived(conversation_id, archived=False)
        unarchived = json.loads(meta_file.read_text())

    assert archived["archived_at"] is not None
    assert archived["secrets"] == on_disk
    assert unarchived["archived_at"] is None
    assert unarchived["secrets"] == on_disk


@pytest.mark.asyncio
async def test_server_without_a_key_does_not_take_legacy_cipher_text_for_a_value(
    tmp_path,
):
    """Without a key, a value an older server encrypted in meta.json is still
    cipher text. It is not taken over as the secret's value, also when
    base_state.json holds nothing encrypted."""
    conversations_dir = tmp_path / "conversations"
    workspace_dir = tmp_path / "workspace"
    workspace_dir.mkdir()
    cipher = Cipher("restore-mutations-key")

    async with ConversationService(
        conversations_dir=conversations_dir, cipher=cipher
    ) as service:
        info, _ = await service.start_conversation(
            _request(workspace_dir).model_copy(update={"secrets": {}})
        )

    meta_file = conversations_dir / info.id.hex / "meta.json"
    meta = json.loads(meta_file.read_text())
    meta["secrets"] = {
        "ONLY_IN_META": StaticSecret(value=SecretStr("legacy-value")).model_dump(
            mode="json", context={"cipher": cipher}
        )
    }
    meta_file.write_text(json.dumps(meta))

    async with ConversationService(conversations_dir=conversations_dir) as service:
        restored = await service.get_event_service(info.id)
        assert restored is not None
        secrets = (await restored.get_state()).secret_registry.secret_sources
        assert "ONLY_IN_META" not in secrets
