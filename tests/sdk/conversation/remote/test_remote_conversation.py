"""Tests for RemoteConversation."""

import uuid
from unittest.mock import Mock, patch

import httpx
import pytest
from pydantic import SecretStr

from openhands.sdk.agent import Agent
from openhands.sdk.agent.acp_agent import ACPAgent
from openhands.sdk.conversation import Conversation
from openhands.sdk.conversation.conversation_stats import ConversationStats
from openhands.sdk.conversation.exceptions import (
    ConversationRunError,
    WebSocketConnectionError,
)
from openhands.sdk.conversation.impl import remote_conversation as remote_module
from openhands.sdk.conversation.impl.remote_conversation import RemoteConversation
from openhands.sdk.conversation.request import StartConversationRequest
from openhands.sdk.conversation.secret_registry import SecretValue
from openhands.sdk.conversation.visualizer import DefaultConversationVisualizer
from openhands.sdk.event import Event, MessageEvent, StreamingDeltaEvent
from openhands.sdk.event.confirmation import (
    ConfirmationDecision,
    ConfirmationDecisionEvent,
)
from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.event.conversation_state import (
    FULL_STATE_KEY,
    ConversationStateUpdateEvent,
)
from openhands.sdk.event.llm_completion_log import LLMCompletionLogEvent
from openhands.sdk.hooks import HookConfig
from openhands.sdk.llm import LLM, Message, Metrics, TextContent
from openhands.sdk.llm.streaming import LLMStreamChunk
from openhands.sdk.security.confirmation_policy import AlwaysConfirm
from openhands.sdk.workspace import LocalWorkspace, RemoteWorkspace


@pytest.mark.parametrize("operation", ["confirmation_policy", "interrupt"])
@patch("openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient")
def test_mutation_updates_state_before_websocket_delivery(
    mock_ws_client: Mock, operation: str
) -> None:
    server_state = {
        "id": str(uuid.uuid4()),
        "execution_status": "idle",
        "confirmation_policy": {"kind": "NeverConfirm"},
    }

    def handle_request(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events/search"):
            return httpx.Response(200, json={"items": [], "next_page_id": None})
        if request.method == "POST":
            if request.url.path.endswith("/confirmation_policy"):
                server_state["confirmation_policy"] = {"kind": "AlwaysConfirm"}
            elif request.url.path.endswith("/interrupt"):
                server_state["execution_status"] = "paused"
        return httpx.Response(200, json=server_state)

    workspace = RemoteWorkspace(host="http://test", working_dir="/tmp")
    agent = Agent(llm=LLM(model="gpt-4o-mini", api_key=SecretStr("test")), tools=[])
    with httpx.Client(
        transport=httpx.MockTransport(handle_request), base_url="http://test"
    ) as client:
        workspace._client = client
        conversation = RemoteConversation(
            agent=agent, workspace=workspace, visualizer=None
        )
        try:
            assert conversation.state.execution_status.value == "idle"
            assert conversation.confirmation_policy_active is False
            if operation == "confirmation_policy":
                conversation.set_confirmation_policy(AlwaysConfirm())
                assert conversation.confirmation_policy_active is True
            else:
                conversation.interrupt()
                assert conversation.state.execution_status.value == "paused"
        finally:
            conversation.close()


@pytest.mark.parametrize("explicit_response", [False, True])
@patch("openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient")
def test_rejection_invalidates_state_before_websocket_delivery(
    mock_ws_client: Mock, explicit_response: bool
) -> None:
    server_state = {
        "id": str(uuid.uuid4()),
        "execution_status": "waiting_for_confirmation",
    }
    reject_count = 0
    fail_get = False

    def handle_request(request: httpx.Request) -> httpx.Response:
        nonlocal reject_count
        if request.url.path.endswith("/events/search"):
            return httpx.Response(200, json={"items": [], "next_page_id": None})
        if request.method == "POST" and request.url.path.endswith(
            "/events/respond_to_confirmation"
        ):
            reject_count += 1
            server_state["execution_status"] = "idle"
        if request.method == "GET" and fail_get:
            return httpx.Response(503)
        return httpx.Response(200, json=server_state)

    workspace = RemoteWorkspace(host="http://test", working_dir="/tmp")
    agent = Agent(llm=LLM(model="gpt-4o-mini", api_key=SecretStr("test")), tools=[])
    with httpx.Client(
        transport=httpx.MockTransport(handle_request), base_url="http://test"
    ) as client:
        workspace._client = client
        conversation = RemoteConversation(
            agent=agent, workspace=workspace, visualizer=None
        )
        try:
            assert (
                conversation.state.execution_status.value == "waiting_for_confirmation"
            )
            fail_get = True
            if explicit_response:
                conversation.respond_to_confirmation(False)
            else:
                conversation.reject_pending_actions()
            deliver = mock_ws_client.call_args.kwargs["callback"]
            deliver(
                ConversationStateUpdateEvent(
                    key=FULL_STATE_KEY,
                    value={"execution_status": "waiting_for_confirmation"},
                )
            )
            with pytest.raises(httpx.HTTPStatusError):
                _ = conversation.state.execution_status
            fail_get = False
            assert conversation.state.execution_status.value == "idle"
            assert reject_count == 1
        finally:
            conversation.close()


class TestRemoteConversation:
    """Test RemoteConversation functionality."""

    def setup_method(self):
        """Set up test environment."""
        self.host: str = "http://localhost:8000"
        self.llm: LLM = LLM(model="gpt-4o-mini", api_key=SecretStr("test-key"))
        self.agent: Agent = Agent(llm=self.llm, tools=[])
        self.mock_client: Mock = Mock(spec=httpx.Client)
        self.workspace: RemoteWorkspace = RemoteWorkspace(
            host=self.host, working_dir="/tmp"
        )

    def setup_mock_client(self, conversation_id: str | None = None):
        """Set up mock client for the workspace with default responses."""
        mock_client_instance = Mock()
        self.workspace._client = mock_client_instance

        # Default conversation ID
        if conversation_id is None:
            conversation_id = str(uuid.uuid4())

        # Create default responses
        mock_conv_response = self.create_mock_conversation_response(conversation_id)
        mock_events_response = self.create_mock_events_response()

        # Mock the request method to return appropriate responses
        def request_side_effect(method, url, **kwargs):
            if method == "POST" and url == "/api/conversations":
                return mock_conv_response
            elif method == "GET" and "/api/conversations/" in url and "/events" in url:
                return mock_events_response
            elif method == "GET" and url.startswith("/api/conversations/"):
                # Return conversation info response with finished status
                # (needed for run() polling to complete)
                response = Mock()
                response.status_code = 200
                response.raise_for_status.return_value = None
                conv_info = mock_conv_response.json.return_value.copy()
                conv_info["execution_status"] = "finished"
                response.json.return_value = conv_info
                return response
            elif method == "POST" and "/events" in url:
                # POST to events endpoint (send_message)
                response = Mock()
                response.status_code = 200
                response.raise_for_status.return_value = None
                response.json.return_value = {}
                return response
            elif method == "POST" and "/run" in url:
                # POST to run endpoint
                response = Mock()
                response.raise_for_status.return_value = None
                response.status_code = 200
                response.json.return_value = {}
                return response
            elif method == "POST" or method == "PUT":
                # Default success response for other POST/PUT requests
                response = Mock()
                response.status_code = 200
                response.raise_for_status.return_value = None
                response.json.return_value = {}
                return response
            else:
                response = Mock()
                response.status_code = 200
                response.raise_for_status.return_value = None
                return response

        mock_client_instance.request.side_effect = request_side_effect
        return mock_client_instance

    def create_mock_conversation_response(self, conversation_id: str | None = None):
        """Create mock conversation creation response."""
        if conversation_id is None:
            conversation_id = str(uuid.uuid4())

        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {
            "id": conversation_id,
            "conversation_id": conversation_id,
        }
        return mock_response

    def create_mock_events_response(self, events: list | None = None):
        """Create mock events API response."""
        if events is None:
            events = []

        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.raise_for_status.return_value = None
        mock_response.json.return_value = {
            "items": events,
            "next_page_id": None,
        }
        return mock_response

    @staticmethod
    def full_state_event(status: str, **values):
        return ConversationStateUpdateEvent(
            key=FULL_STATE_KEY,
            value={"execution_status": status, **values},
        )

    def install_post_run_full_state(
        self,
        mock_client_instance,
        conversation_id: str,
        status: str = "finished",
        **values,
    ):
        """Install a side effect that fires a full-state WS event on the first
        REST GET poll after POST /run.

        The event is fired from the GET side effect (inside
        _wait_for_run_completion, after _run_armed is set) rather than from the
        POST side effect. Firing from POST races _run_armed.set(), which follows
        the POST return, so the event would be silently discarded by
        run_complete_callback's arming guard.
        """
        ws_callback = [lambda event: None]
        original_side_effect = mock_client_instance.request.side_effect
        fired = [False]

        def custom_side_effect(method, url, **kwargs):
            resp = original_side_effect(method, url, **kwargs)
            if (
                not fired[0]
                and method == "GET"
                and url == f"/api/conversations/{conversation_id}"
            ):
                fired[0] = True
                ws_callback[0](self.full_state_event(status, **values))
            return resp

        mock_client_instance.request.side_effect = custom_side_effect
        return ws_callback

    @pytest.mark.parametrize("kind", ["Agent", "ACPAgent"])
    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_attach_uses_server_agent_without_creating_or_changing_settings(
        self, mock_ws_client, kind
    ):
        cid = uuid.uuid4()
        client = self.setup_mock_client(str(cid))
        original = client.request.side_effect
        expected = self.agent if kind == "Agent" else ACPAgent(acp_command=["test-acp"])

        def respond(method, url, **kwargs):
            response = original(method, url, **kwargs)
            if method == "GET" and url == f"/api/conversations/{cid}":
                response.json.return_value["agent"] = expected.model_dump(mode="json")
                response.json.return_value["max_iterations"] = 500
                response.json.return_value["max_budget_per_run"] = 2.5
            return response

        client.request.side_effect = respond
        conversation = RemoteConversation.attach(
            workspace=self.workspace, conversation_id=cid, visualizer=None
        )
        assert type(conversation.agent) is type(expected)
        if kind == "Agent":
            assert conversation.agent.llm.model == expected.llm.model
            assert conversation.agent.tools == expected.tools
        else:
            assert isinstance(conversation.agent, ACPAgent)
            assert isinstance(expected, ACPAgent)
            assert conversation.agent.acp_command == expected.acp_command
        assert conversation.id == cid
        assert conversation.max_budget_per_run == 2.5
        conversation.close()
        assert all(call.args[0] == "GET" for call in client.request.call_args_list)
        client.close.assert_not_called()  # The caller still owns the workspace.

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_attach_registers_conversation_with_workspace(self, mock_ws_client):
        """Attaching registers the conversation so the run callback links it."""
        cid = uuid.uuid4()
        client = self.setup_mock_client(str(cid))
        original = client.request.side_effect

        def respond(method, url, **kwargs):
            response = original(method, url, **kwargs)
            if method == "GET" and url == f"/api/conversations/{cid}":
                response.json.return_value["agent"] = self.agent.model_dump(mode="json")
                response.json.return_value["max_iterations"] = 500
            return response

        client.request.side_effect = respond
        assert self.workspace.conversation_id is None

        conversation = RemoteConversation.attach(
            workspace=self.workspace, conversation_id=cid, visualizer=None
        )

        assert self.workspace.conversation_id == str(cid)
        assert conversation.id == cid
        conversation.close()

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    @patch(
        "openhands.sdk.conversation.impl.remote_conversation._restore_tool_registrations"
    )
    def test_attach_restores_persisted_tool_modules(
        self, restore_tool_registrations, mock_ws_client
    ):
        mock_ws_client.return_value.wait_until_ready.return_value = True
        cid = uuid.uuid4()
        client = self.setup_mock_client(str(cid))
        original = client.request.side_effect

        def respond(method, url, **kwargs):
            response = original(method, url, **kwargs)
            if method == "GET" and url == f"/api/conversations/{cid}":
                response.json.return_value.update(
                    agent=self.agent.model_dump(mode="json"),
                    max_iterations=500,
                    tool_module_qualnames={
                        "TerminalTool": "openhands.tools.terminal.definition"
                    },
                )
            return response

        client.request.side_effect = respond

        conversation = RemoteConversation.attach(
            workspace=self.workspace, conversation_id=cid, visualizer=None
        )

        restore_tool_registrations.assert_called_once_with(
            {"TerminalTool": "openhands.tools.terminal.definition"}
        )
        conversation.close()

    def test_attach_reports_a_missing_tool_module(self):
        with (
            patch.object(
                remote_module.importlib,
                "import_module",
                side_effect=ModuleNotFoundError("No module named 'optional_tools'"),
            ) as import_module,
            pytest.raises(
                ImportError,
                match=(
                    "Cannot attach to a conversation that uses tool "
                    "'OptionalTool'.*optional_tools.definition"
                ),
            ),
        ):
            remote_module._restore_tool_registrations(
                {"OptionalTool": "optional_tools.definition"}
            )

        import_module.assert_called_once_with("optional_tools.definition")

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_constructor_attach_registers_conversation_with_workspace(
        self, mock_ws_client
    ):
        """The automations' attach route registers the conversation it resumed.

        ``Conversation(..., conversation_id=<existing>)`` is how automations
        resume a stable conversation, and it probes the server from
        ``RemoteConversation.__init__`` rather than calling ``attach()``.
        """
        cid = uuid.uuid4()
        client = self.setup_mock_client(str(cid))
        original = client.request.side_effect

        def respond(method, url, **kwargs):
            response = original(method, url, **kwargs)
            if method == "GET" and url == f"/api/conversations/{cid}":
                response.json.return_value["agent"] = self.agent.model_dump(mode="json")
                response.json.return_value["max_iterations"] = 500
            return response

        client.request.side_effect = respond

        conversation = RemoteConversation(
            agent=self.agent,
            workspace=self.workspace,
            conversation_id=cid,
            visualizer=None,
        )

        assert self.workspace.conversation_id == str(cid)
        assert conversation.id == cid
        # Attaching must not create the conversation again.
        assert all(call.args[0] != "POST" for call in client.request.call_args_list)
        conversation.close()

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    @patch(
        "openhands.sdk.conversation.impl.remote_conversation._restore_tool_registrations"
    )
    def test_constructor_attach_restores_persisted_tool_modules(
        self, restore_tool_registrations, mock_ws_client
    ):
        """The ``RemoteConversation(conversation_id=...)`` path must also restore.

        ``Conversation(..., conversation_id=...)`` routes here rather than
        through ``attach``/``create``, so skipping the restore would leave the
        persisted tools unregistered and their events undeserializable.
        """
        mock_ws_client.return_value.wait_until_ready.return_value = True
        cid = uuid.uuid4()
        client = self.setup_mock_client(str(cid))
        original = client.request.side_effect

        def respond(method, url, **kwargs):
            response = original(method, url, **kwargs)
            if method == "GET" and url == f"/api/conversations/{cid}":
                response.json.return_value.update(
                    agent=self.agent.model_dump(mode="json"),
                    max_iterations=500,
                    tool_module_qualnames={
                        "TerminalTool": "openhands.tools.terminal.definition"
                    },
                )
            return response

        client.request.side_effect = respond

        conversation = RemoteConversation(
            agent=self.agent, workspace=self.workspace, conversation_id=cid
        )

        restore_tool_registrations.assert_called_once_with(
            {"TerminalTool": "openhands.tools.terminal.definition"}
        )
        # An attach must not create a conversation.
        assert not [
            call
            for call in client.request.call_args_list
            if call.args[0] == "POST" and call.args[1] == "/api/conversations"
        ]
        conversation.close()

    def test_failed_attach_does_not_register_conversation(self):
        """A rejected attach leaves the workspace's registered ID untouched."""
        cid = uuid.uuid4()
        client = self.setup_mock_client(str(cid))
        client.request.side_effect = None
        client.request.return_value = httpx.Response(
            404, request=httpx.Request("GET", f"{self.host}/api/conversations/{cid}")
        )

        with pytest.raises(httpx.HTTPStatusError):
            RemoteConversation.attach(self.workspace, cid, visualizer=None)
        assert self.workspace.conversation_id is None

        self.workspace.register_conversation("conv-previous")
        with pytest.raises(httpx.HTTPStatusError):
            RemoteConversation.attach(self.workspace, cid, visualizer=None)
        assert self.workspace.conversation_id == "conv-previous"

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    @patch(
        "openhands.sdk.conversation.impl.remote_conversation._restore_tool_registrations"
    )
    def test_create_restores_tools_the_server_added(
        self, restore_tool_registrations, mock_ws_client
    ):
        """A tool the server adds (an experimental feature's) is registered
        locally before the first sync, though the client never imported it."""
        mock_ws_client.return_value.wait_until_ready.return_value = True
        cid = uuid.uuid4()
        client = self.setup_mock_client(str(cid))
        original = client.request.side_effect

        def respond(method, url, **kwargs):
            response = original(method, url, **kwargs)
            if method == "POST" and url == "/api/conversations":
                response.json.return_value.update(
                    tool_module_qualnames={
                        "edit_message": "openhands.tools.message_edit.definition"
                    },
                )
            return response

        client.request.side_effect = respond

        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)

        restore_tool_registrations.assert_called_once_with(
            {"edit_message": "openhands.tools.message_edit.definition"}
        )
        conversation.close()

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_create_from_profile_uses_resolved_agent(self, mock_ws_client):
        cid, profile_id = uuid.uuid4(), uuid.uuid4()
        hooks = HookConfig.model_validate({"stop": [{"hooks": [{"command": "true"}]}]})
        client = self.setup_mock_client(str(cid))
        original = client.request.side_effect
        created = False

        def respond(method, url, **kwargs):
            nonlocal created
            if method == "GET" and url == f"/api/conversations/{cid}" and not created:
                return httpx.Response(
                    404, request=httpx.Request(method, self.host + url)
                )
            response = original(method, url, **kwargs)
            if method == "POST" and url == "/api/conversations":
                payload = kwargs["json"]
                assert payload["agent_profile_id"] == str(profile_id)
                assert "agent" not in payload and payload["secrets"] == {}
                parsed = StartConversationRequest.model_validate(payload)
                assert parsed.agent_profile_id == profile_id
                assert payload["max_iterations"] == 17
                assert payload["max_budget_per_run"] == 2.5
                assert payload["tags"] == {"automationrun": "run-one"}
                assert payload["stuck_detection"] is False
                assert parsed.hook_config == hooks
                assert payload["observability_metadata"] == {"run": "one"}
                assert payload["observability_tags"] == ["automation"]
                assert payload["observability_span_name"] == "scheduled-task"
                assert payload["user_id"] == "operator"
                response.json.return_value["agent"] = self.agent.model_dump(mode="json")
                response.json.return_value["max_iterations"] = 17
                response.json.return_value["max_budget_per_run"] = 2.5
                created = True
            return response

        client.request.side_effect = respond
        conversation = RemoteConversation.create(
            workspace=self.workspace,
            request=StartConversationRequest(
                workspace=LocalWorkspace(working_dir=self.workspace.working_dir),
                conversation_id=cid,
                agent_profile_id=profile_id,
                max_iterations=17,
                max_budget_per_run=2.5,
                tags={"automationrun": "run-one"},
                stuck_detection=False,
                hook_config=hooks,
                observability_metadata={"run": "one"},
                observability_tags=["automation"],
                observability_span_name="scheduled-task",
                user_id="operator",
            ),
            visualizer=None,
        )
        assert client.request.call_args_list[0].args == ("POST", "/api/conversations")
        assert conversation.max_iteration_per_run == 17
        assert conversation.max_budget_per_run == 2.5
        assert conversation.id == cid
        assert conversation.agent.llm.model == self.agent.llm.model
        conversation.set_title("Scheduled run")
        assert any(
            c.args == ("PATCH", f"/api/conversations/{cid}")
            and c.kwargs["json"] == {"title": "Scheduled run"}
            for c in client.request.call_args_list
        )
        conversation.close()

    @pytest.mark.parametrize("status", [403, 404])
    @pytest.mark.parametrize("operation", ["attach", "create"])
    def test_failed_explicit_operation_does_not_try_the_other_operation(
        self, status, operation
    ):
        cid = uuid.uuid4()
        client = self.setup_mock_client(str(cid))
        client.request.side_effect = None
        client.request.return_value = httpx.Response(
            status, request=httpx.Request("GET", f"{self.host}/api/conversations/{cid}")
        )
        with pytest.raises(httpx.HTTPStatusError):
            if operation == "attach":
                RemoteConversation.attach(self.workspace, cid, visualizer=None)
            else:
                RemoteConversation.create(
                    self.workspace,
                    StartConversationRequest(
                        agent=self.agent,
                        workspace=LocalWorkspace(working_dir="/tmp"),
                        conversation_id=cid,
                    ),
                    visualizer=None,
                )
        expected_method = "GET" if operation == "attach" else "POST"
        assert [call.args[0] for call in client.request.call_args_list] == [
            expected_method
        ]

    @pytest.mark.parametrize(
        "budget_response",
        [
            {},
            {"max_budget_per_run": None},
            {"max_budget_per_run": 2.5},
            {"max_budget_per_run": 5.0},
        ],
    )
    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_initialization_new_conversation(
        self, mock_ws_client, budget_response
    ):
        """Test RemoteConversation initialization with new conversation."""
        # Set up mock client
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)
        original_request = mock_client_instance.request.side_effect

        def respond(method, url, **kwargs):
            response = original_request(method, url, **kwargs)
            if method == "POST" and url == "/api/conversations":
                response.json.return_value.update(budget_response)
            return response

        mock_client_instance.request.side_effect = respond

        # Mock WebSocket client
        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        # Create RemoteConversation
        conversation = RemoteConversation(
            agent=self.agent,
            workspace=self.workspace,
            max_iteration_per_run=100,
            max_budget_per_run=2.5,
            stuck_detection=True,
        )

        # Verify WebSocket client was created and started
        mock_ws_client.assert_called_once()
        mock_ws_instance.start.assert_called_once()

        # Verify conversation properties
        assert conversation.id == uuid.UUID(conversation_id)
        assert conversation.workspace.host == self.host
        assert conversation.max_iteration_per_run == 100
        assert conversation.max_budget_per_run == budget_response.get(
            "max_budget_per_run"
        )

        # Verify POST was called to create the conversation
        post_calls = [
            call
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "POST" and call[0][1] == "/api/conversations"
        ]
        assert len(post_calls) == 1, (
            "Should have made exactly one POST call to create conversation"
        )
        assert post_calls[0].kwargs["json"]["max_budget_per_run"] == 2.5

        # Verify GET was called to fetch events (RemoteEventsList initialization)
        # This happens in RemoteEventsList._do_full_sync() which is called
        # during RemoteState initialization
        get_events_calls = [
            call
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "GET" and "/events/search" in call[0][1]
        ]
        assert len(get_events_calls) >= 1, (
            "Should have made at least one GET call to /events/search "
            "to fetch initial events"
        )

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_budget_reads_existing_state_and_tracks_websocket_updates(
        self, mock_ws_client
    ):
        client = self.setup_mock_client()
        original = client.request.side_effect

        def respond(method, url, **kwargs):
            response = original(method, url, **kwargs)
            if method == "POST" and url == "/api/conversations":
                response.json.return_value.update(
                    agent=self.agent.model_dump(mode="json"),
                    execution_status="idle",
                    max_budget_per_run=3.0,
                )
            return response

        client.request.side_effect = respond
        conversation = RemoteConversation(
            agent=self.agent, workspace=self.workspace, visualizer=None
        )
        requests_before_reads = client.request.call_count
        try:
            assert conversation.max_budget_per_run == 3.0
            assert conversation.state.agent.llm.model == self.agent.llm.model
            assert conversation.state.execution_status.value == "idle"

            on_event = mock_ws_client.call_args.kwargs["callback"]
            for budget in (7.0, None):
                on_event(
                    ConversationStateUpdateEvent(key="max_budget_per_run", value=budget)
                )
                assert conversation.max_budget_per_run == budget
                assert conversation.state.max_budget_per_run == budget
                assert conversation.state.execution_status.value == "idle"

            assert client.request.call_count == requests_before_reads
        finally:
            conversation.close()

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_raises_when_websocket_never_ready(
        self, mock_ws_client
    ):
        conversation_id = str(uuid.uuid4())
        self.setup_mock_client(conversation_id=conversation_id)
        mock_ws_instance = Mock()
        mock_ws_instance.wait_until_ready.return_value = False
        mock_ws_client.return_value = mock_ws_instance

        with pytest.raises(WebSocketConnectionError):
            RemoteConversation(agent=self.agent, workspace=self.workspace)

        mock_ws_instance.stop.assert_called_once()

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_can_tolerate_websocket_ready_timeout(
        self, mock_ws_client, monkeypatch
    ):
        conversation_id = str(uuid.uuid4())
        self.setup_mock_client(conversation_id=conversation_id)
        mock_ws_instance = Mock()
        mock_ws_instance.wait_until_ready.return_value = False
        mock_ws_client.return_value = mock_ws_instance
        monkeypatch.setenv("OPENHANDS_REMOTE_WS_READY_REQUIRED", "false")

        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)

        assert conversation.id == uuid.UUID(conversation_id)
        mock_ws_instance.stop.assert_not_called()

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_sends_observability_fields(self, mock_ws_client):
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)
        mock_ws_client.return_value = Mock()

        RemoteConversation(
            agent=self.agent,
            workspace=self.workspace,
            observability_metadata={"repo": "OpenHands/software-agent-sdk"},
            observability_tags=["sdk", "remote"],
            observability_span_name="pr_review_evaluation",
            user_id="test-user-42",
        )

        create_call = next(
            (
                call
                for call in mock_client_instance.request.call_args_list
                if call[0][0] == "POST" and call[0][1] == "/api/conversations"
            ),
            None,
        )
        assert create_call is not None, "No POST /api/conversations call found"
        payload = create_call.kwargs["json"]
        assert payload["observability_metadata"] == {
            "repo": "OpenHands/software-agent-sdk"
        }
        assert payload["observability_tags"] == ["sdk", "remote"]
        assert payload["observability_span_name"] == "pr_review_evaluation"
        assert payload["user_id"] == "test-user-42"

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_plugin_source_redacted_placeholder_kept(
        self, mock_ws_client
    ):
        """The create payload masks inline plugin-source creds but keeps ${VAR}
        placeholders, so the server clones private plugins via secret expansion
        without raw credentials crossing the wire."""
        from openhands.sdk.plugin import PluginSource

        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)
        mock_ws_client.return_value = Mock()

        placeholder = "https://x-token-auth:${MY_TOKEN}@host/org/repo.git"
        RemoteConversation(
            agent=self.agent,
            workspace=self.workspace,
            plugins=[
                PluginSource(source="https://oauth2:LEAKME@host/org/priv.git"),
                PluginSource(source=placeholder),
            ],
        )

        create_call = next(
            call
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "POST" and call[0][1] == "/api/conversations"
        )
        sources = [p["source"] for p in create_call.kwargs["json"]["plugins"]]
        assert "https://****@host/org/priv.git" in sources
        assert placeholder in sources
        assert "LEAKME" not in str(create_call.kwargs["json"]["plugins"])

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_user_id_none_sends_explicit_null(self, mock_ws_client):
        """user_id=None sends an explicit null key (not omitted) so the server
        receives a consistent payload regardless of whether user_id was supplied."""
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)
        mock_ws_client.return_value = Mock()

        RemoteConversation(agent=self.agent, workspace=self.workspace)

        create_call = next(
            (
                call
                for call in mock_client_instance.request.call_args_list
                if call[0][0] == "POST" and call[0][1] == "/api/conversations"
            ),
            None,
        )
        assert create_call is not None, "No POST /api/conversations call found"
        payload = create_call.kwargs["json"]
        assert "user_id" in payload
        assert payload["user_id"] is None

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_llm_completion_log_callback_writes_utf8(self, mock_ws_client, tmp_path):
        llm = LLM(
            model="gpt-4o-mini",
            api_key=SecretStr("test-key"),
            log_completions_to_file=True,
            log_completions_folder=str(tmp_path),
        )
        agent = Agent(llm=llm, tools=[])
        conversation_id = str(uuid.uuid4())
        self.setup_mock_client(conversation_id=conversation_id)

        mock_ws_client.return_value = Mock()
        conversation = RemoteConversation(agent=agent, workspace=self.workspace)
        callback = conversation._create_llm_completion_log_callback()

        real_open = open
        open_calls = []

        def capture_open(*args, **kwargs):
            open_calls.append((args, kwargs))
            return real_open(*args, **kwargs)

        event = LLMCompletionLogEvent(
            filename="completion.json",
            log_data='{"message": "hello 🔐"}',
            usage_id=llm.usage_id,
        )
        with patch("builtins.open", side_effect=capture_open):
            callback(event)

        assert open_calls
        assert open_calls[0][1]["encoding"] == "utf-8"
        assert (tmp_path / "completion.json").read_text(encoding="utf-8") == (
            event.log_data
        )

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_token_callbacks_receive_streamed_deltas(self, mock_ws_client):
        self.setup_mock_client()
        mock_ws_client.return_value = Mock()
        chunks: list[LLMStreamChunk] = []
        events: list[Event] = []

        Conversation(
            agent=self.agent,
            workspace=self.workspace,
            visualizer=None,
            callbacks=[events.append],
            token_callbacks=[chunks.append],
        )
        socket_callback = mock_ws_client.call_args.kwargs["callback"]
        delta = StreamingDeltaEvent(content="Hel", reasoning_content="think")
        socket_callback(delta)
        socket_callback(
            MessageEvent(source="agent", llm_message=Message(role="assistant"))
        )

        assert len(chunks) == 1
        assert chunks[0].choices[0].delta.content == "Hel"
        assert chunks[0].choices[0].delta.reasoning_content == "think"
        assert delta in events

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_acp_remote_conversation_uses_unified_endpoint(self, mock_ws_client):
        acp_agent = ACPAgent(acp_command=["echo", "test"])
        conversation_id = str(uuid.uuid4())
        mock_client_instance = Mock()
        self.workspace._client = mock_client_instance

        mock_conv_response = self.create_mock_conversation_response(conversation_id)
        mock_events_response = self.create_mock_events_response()

        def request_side_effect(method, url, **kwargs):
            if method == "POST" and url == "/api/conversations":
                return mock_conv_response
            if method == "GET" and "/api/conversations/" in url and "/events" in url:
                return mock_events_response
            if method == "GET" and url.startswith("/api/conversations/"):
                response = Mock()
                response.status_code = 200
                response.raise_for_status.return_value = None
                conv_info = mock_conv_response.json.return_value.copy()
                conv_info["execution_status"] = "finished"
                conv_info["agent"] = {
                    "kind": "ACPAgent",
                    "acp_command": ["echo", "test"],
                }
                response.json.return_value = conv_info
                return response
            response = Mock()
            response.status_code = 200
            response.raise_for_status.return_value = None
            response.json.return_value = {}
            return response

        mock_client_instance.request.side_effect = request_side_effect

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        RemoteConversation(agent=acp_agent, workspace=self.workspace)

        post_calls = [
            call
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "POST" and call[0][1] == "/api/conversations"
        ]
        assert len(post_calls) == 1

        get_events_calls = [
            call
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "GET" and "/api/conversations/" in call[0][1]
        ]
        assert len(get_events_calls) >= 1

    @pytest.mark.parametrize(
        "budget_response",
        [{}, {"max_budget_per_run": None}, {"max_budget_per_run": 5.0}],
    )
    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_initialization_existing_conversation(
        self, mock_ws_client, budget_response
    ):
        """Test RemoteConversation initialization with existing conversation."""
        # Mock the workspace client directly
        conversation_id = uuid.uuid4()
        mock_client_instance = self.setup_mock_client(
            conversation_id=str(conversation_id)
        )
        original = mock_client_instance.request.side_effect

        def respond(method, url, **kwargs):
            response = original(method, url, **kwargs)
            if method == "GET" and url == f"/api/conversations/{conversation_id}":
                response.json.return_value.update(budget_response)
            return response

        mock_client_instance.request.side_effect = respond

        # Mock WebSocket client
        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        # Create RemoteConversation with existing ID
        conversation = RemoteConversation(
            agent=self.agent,
            workspace=self.workspace,
            conversation_id=conversation_id,
            max_budget_per_run=2.5,
        )

        # Verify conversation ID is set correctly
        assert conversation.id == conversation_id
        assert conversation.max_budget_per_run == budget_response.get(
            "max_budget_per_run"
        )

        # Verify no POST call was made to create a new conversation
        post_create_calls = [
            call
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "POST" and call[0][1] == "/api/conversations"
        ]
        assert len(post_create_calls) == 0, (
            "Should not create a new conversation when ID is provided"
        )

        # Verify GET call was made to validate existing conversation
        get_conversation_calls = [
            call
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "GET"
            and call[0][1] == f"/api/conversations/{conversation_id}"
        ]
        assert len(get_conversation_calls) == 1, (
            "Should have made exactly one GET call to validate existing conversation"
        )

        # Verify GET was called to fetch events (RemoteEventsList initialization)
        get_events_calls = [
            call
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "GET" and "/events/search" in call[0][1]
        ]
        assert len(get_events_calls) >= 1, (
            "Should have made at least one GET call to /events/search "
            "to fetch initial events"
        )

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_initialization_nonexistent_conversation_creates_new(
        self, mock_ws_client
    ):
        """Test RemoteConversation creates conversation when ID doesn't exist."""
        conversation_id = uuid.uuid4()
        mock_client_instance = Mock()
        self.workspace._client = mock_client_instance

        mock_conv_response = self.create_mock_conversation_response(
            str(conversation_id)
        )
        mock_events_response = self.create_mock_events_response()

        def request_side_effect(method, url, **kwargs):
            # GET for specific conversation returns 404
            if method == "GET" and url == f"/api/conversations/{conversation_id}":
                response = Mock()
                response.status_code = 404
                response.raise_for_status.side_effect = None
                return response
            elif method == "POST" and url == "/api/conversations":
                return mock_conv_response
            elif method == "GET" and "/events/search" in url:
                return mock_events_response
            elif method == "GET" and url.startswith("/api/conversations/"):
                response = Mock()
                response.status_code = 200
                response.raise_for_status.return_value = None
                conv_info = mock_conv_response.json.return_value.copy()
                conv_info["execution_status"] = "finished"
                response.json.return_value = conv_info
                return response
            else:
                response = Mock()
                response.status_code = 200
                response.raise_for_status.return_value = None
                response.json.return_value = {}
                return response

        mock_client_instance.request.side_effect = request_side_effect

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        # Create RemoteConversation with a non-existent ID
        conversation = RemoteConversation(
            agent=self.agent,
            workspace=self.workspace,
            conversation_id=conversation_id,
        )

        # Verify conversation ID is set correctly
        assert conversation.id == conversation_id

        # Verify GET call was made to check if conversation exists
        get_conversation_calls = [
            call
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "GET"
            and call[0][1] == f"/api/conversations/{conversation_id}"
        ]
        assert len(get_conversation_calls) == 1, (
            "Should have made exactly one GET call to check if conversation exists"
        )

        # Verify POST call was made to create the conversation
        post_create_calls = [
            call
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "POST" and call[0][1] == "/api/conversations"
        ]
        assert len(post_create_calls) == 1, (
            "Should have made exactly one POST call to create the conversation"
        )

        # Verify the POST payload contains the conversation_id
        post_call = post_create_calls[0]
        payload = post_call[1].get("json", {})
        assert payload.get("conversation_id") == str(conversation_id), (
            "POST payload should contain the specified conversation_id"
        )

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_existing_different_agent_kind_raises_clear_error(
        self, mock_ws_client
    ):
        conversation_id = uuid.uuid4()
        mock_client_instance = Mock()
        self.workspace._client = mock_client_instance

        def request_side_effect(method, url, **kwargs):
            if method == "GET" and url == f"/api/conversations/{conversation_id}":
                response = Mock()
                response.status_code = 200
                response.raise_for_status.return_value = None
                response.json.return_value = {
                    "id": str(conversation_id),
                    "execution_status": "idle",
                    "agent": {
                        "kind": "ACPAgent",
                        "acp_command": ["echo", "test"],
                    },
                }
                return response
            response = Mock()
            response.status_code = 200
            response.raise_for_status.return_value = None
            response.json.return_value = {}
            return response

        mock_client_instance.request.side_effect = request_side_effect

        with pytest.raises(ValueError, match="different agent kind"):
            RemoteConversation(
                agent=self.agent,
                workspace=self.workspace,
                conversation_id=conversation_id,
            )

        mock_ws_client.assert_not_called()
        post_create_calls = [
            call
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "POST"
        ]
        assert post_create_calls == []

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_send_message_string(self, mock_ws_client):
        """Test sending a string message."""
        # Setup mocks
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        # Create conversation and send message
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        conversation.send_message("Hello, world!")

        # Verify message API call was made (the exact payload structure may vary)
        # Check that a POST was made to the events endpoint
        request_calls = [
            call
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "POST"
            and f"/api/conversations/{conversation_id}/events" in call[0][1]
        ]
        assert len(request_calls) >= 1, (
            "Should have made a POST call to events endpoint"
        )

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_send_message_object(self, mock_ws_client):
        """Test sending a Message object."""
        # Setup mocks
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        # Create conversation and send message
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)

        message = Message(
            role="user",
            content=[TextContent(text="Hello from message object!")],
        )
        conversation.send_message(message)

        # Verify message API call was made (the exact payload structure may vary)
        # Check that a POST was made to the events endpoint
        request_calls = [
            call
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "POST"
            and f"/api/conversations/{conversation_id}/events" in call[0][1]
        ]
        assert len(request_calls) >= 1, (
            "Should have made a POST call to events endpoint"
        )

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_send_message_invalid_role(self, mock_ws_client):
        """Test sending a message with invalid role raises assertion error."""
        # Setup mocks
        mock_client_instance = self.setup_mock_client()

        conversation_id = str(uuid.uuid4())
        mock_conv_response = self.create_mock_conversation_response(conversation_id)
        mock_events_response = self.create_mock_events_response()

        mock_client_instance.post.return_value = mock_conv_response
        mock_client_instance.get.return_value = mock_events_response

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        # Create conversation
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)

        # Try to send message with invalid role
        invalid_message = Message(
            role="assistant",  # Only "user" role is allowed
            content=[TextContent(text="Invalid role message")],
        )

        with pytest.raises(AssertionError, match="Only user messages are allowed"):
            conversation.send_message(invalid_message)

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.generate_conversation_title"
    )
    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_generate_title_reconciles_locally(
        self, mock_ws_client, mock_generate_title
    ):
        """generate_title uses reconciled local events instead of a REST endpoint."""
        conversation_id = str(uuid.uuid4())
        user_event = MessageEvent(
            source="user",
            llm_message=Message(
                role="user", content=[TextContent(text="Hello from remote title")]
            ),
        )
        synced_events: list[dict] = []

        mock_client_instance = Mock()
        self.workspace._client = mock_client_instance
        mock_conv_response = self.create_mock_conversation_response(conversation_id)

        def request_side_effect(method, url, **kwargs):
            if method == "POST" and url == "/api/conversations":
                return mock_conv_response
            if (
                method == "GET"
                and "/api/conversations/" in url
                and "/events/search" in url
            ):
                response = Mock()
                response.status_code = 200
                response.raise_for_status.return_value = None
                response.json.return_value = {
                    "items": list(synced_events),
                    "next_page_id": None,
                }
                return response
            if method == "GET" and url.startswith("/api/conversations/"):
                response = Mock()
                response.status_code = 200
                response.raise_for_status.return_value = None
                conv_info = mock_conv_response.json.return_value.copy()
                conv_info["execution_status"] = "finished"
                response.json.return_value = conv_info
                return response
            if method == "POST" and url.endswith("/events"):
                synced_events[:] = [user_event.model_dump(mode="json")]
                response = Mock()
                response.status_code = 200
                response.raise_for_status.return_value = None
                response.json.return_value = {}
                return response
            response = Mock()
            response.status_code = 200
            response.raise_for_status.return_value = None
            response.json.return_value = {}
            return response

        mock_client_instance.request.side_effect = request_side_effect

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance
        mock_generate_title.return_value = "Remote title"

        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        conversation.send_message("Hello from remote title")

        title = conversation.generate_title(max_length=60)

        assert title == "Remote title"
        mock_generate_title.assert_called_once()
        call_kwargs = mock_generate_title.call_args.kwargs
        assert call_kwargs["llm"] == self.agent.llm
        assert call_kwargs["max_length"] == 60
        reconciled_events = list(call_kwargs["events"])
        assert len(reconciled_events) == 1
        assert (
            reconciled_events[0].llm_message.content[0].text
            == "Hello from remote title"
        )
        assert not any(
            call[0][0] == "POST" and call[0][1].endswith("/generate_title")
            for call in mock_client_instance.request.call_args_list
        )

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_run(self, mock_ws_client):
        """Test running the conversation."""
        # Setup mocks
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)
        ws_callback = self.install_post_run_full_state(
            mock_client_instance, conversation_id
        )

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        # Create conversation and run
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        ws_callback[0] = mock_ws_client.call_args.kwargs["callback"]
        conversation.run()

        # Verify run API call
        request_calls = [
            call
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "POST"
            and f"/api/conversations/{conversation_id}/run" in call[0][1]
        ]
        assert len(request_calls) >= 1, "Should have made a POST call to run endpoint"

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_run_already_running(self, mock_ws_client):
        """Test running when conversation is already running (409 response)."""
        # Setup mocks
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)
        ws_callback = [lambda event: None]

        # Override the default request side_effect to return 409 for /run endpoint.
        # The full-state completion event fires on the first GET poll (after arming)
        # rather than inline with the POST, since _run_armed is set after POST returns.
        original_side_effect = mock_client_instance.request.side_effect
        fired = [False]

        def custom_side_effect(method, url, **kwargs):
            if method == "POST" and "/run" in url:
                mock_run_response = Mock()
                mock_run_response.status_code = 409  # Already running
                mock_run_response.raise_for_status.return_value = None
                return mock_run_response
            resp = original_side_effect(method, url, **kwargs)
            if (
                not fired[0]
                and method == "GET"
                and url == f"/api/conversations/{conversation_id}"
            ):
                fired[0] = True
                ws_callback[0](self.full_state_event("finished"))
            return resp

        mock_client_instance.request.side_effect = custom_side_effect

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        # Create conversation and run
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        ws_callback[0] = mock_ws_client.call_args.kwargs["callback"]
        # With blocking=True (default), it will poll until finished
        conversation.run()  # Should not raise an exception

        # Verify run API call was made
        request_calls = [
            call
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "POST"
            and f"/api/conversations/{conversation_id}/run" in call[0][1]
        ]
        assert len(request_calls) >= 1, "Should have made a POST call to run endpoint"

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_run_non_blocking(self, mock_ws_client):
        """Test running the conversation with blocking=False returns immediately."""
        # Setup mocks
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        # Create conversation and run with blocking=False
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        conversation.run(blocking=False)

        # Verify run API call was made
        request_calls = [
            call
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "POST"
            and f"/api/conversations/{conversation_id}/run" in call[0][1]
        ]
        assert len(request_calls) == 1, "Should have made exactly one POST call"

        # Verify NO polling GET calls were made (only the initial events fetch)
        get_conversation_calls = [
            call
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "GET"
            and call[0][1] == f"/api/conversations/{conversation_id}"
        ]
        # Should be 0 because blocking=False skips polling
        assert len(get_conversation_calls) == 0, (
            "Should not poll for status when blocking=False"
        )

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_run_blocking_polls_until_finished(
        self, mock_ws_client
    ):
        """Test that blocking=True waits for the post-run state snapshot.

        REST FINISHED is only a health signal; the server's full-state
        ConversationStateUpdateEvent is the authoritative run-complete signal.
        """
        # Setup mocks
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)

        # Track poll count and return "running" for first 2 polls, then "finished"
        poll_count = [0]
        original_side_effect = mock_client_instance.request.side_effect
        ws_callback = [lambda event: None]

        def custom_side_effect(method, url, **kwargs):
            if method == "GET" and url == f"/api/conversations/{conversation_id}":
                poll_count[0] += 1
                response = Mock()
                response.raise_for_status.return_value = None
                if poll_count[0] <= 2:
                    response.json.return_value = {
                        "id": conversation_id,
                        "execution_status": "running",
                    }
                else:
                    response.json.return_value = {
                        "id": conversation_id,
                        "execution_status": "finished",
                    }
                    if poll_count[0] == 5:
                        ws_callback[0](self.full_state_event("finished"))
                return response
            return original_side_effect(method, url, **kwargs)

        mock_client_instance.request.side_effect = custom_side_effect

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        # Create conversation and run with blocking=True
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        ws_callback[0] = mock_ws_client.call_args.kwargs["callback"]
        conversation.run(blocking=True, poll_interval=0.01)  # Fast polling for test

        # Verify REST FINISHED alone did not complete the run; the run returned
        # only after the post-run full-state snapshot was delivered.
        assert poll_count[0] == 5, (
            f"Should have polled until the post-run snapshot arrived, got "
            f"{poll_count[0]} poll(s)"
        )

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_run_returns_on_waiting_for_confirmation_snapshot(
        self, mock_ws_client
    ):
        """A post-run non-running full-state snapshot completes blocking run()."""
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)
        ws_callback = [lambda event: None]
        original_side_effect = mock_client_instance.request.side_effect
        first_poll = [True]

        def custom_side_effect(method, url, **kwargs):
            if method == "GET" and url == f"/api/conversations/{conversation_id}":
                if first_poll[0]:
                    # Fire the full-state event on the first REST poll, which runs
                    # inside _wait_for_run_completion() after _run_armed is set.
                    first_poll[0] = False
                    ws_callback[0](self.full_state_event("waiting_for_confirmation"))
                response = Mock()
                response.status_code = 200
                response.raise_for_status.return_value = None
                response.json.return_value = {
                    "id": conversation_id,
                    "execution_status": "waiting_for_confirmation",
                    "stats": {"usage_to_metrics": {}},
                }
                return response
            return original_side_effect(method, url, **kwargs)

        mock_client_instance.request.side_effect = custom_side_effect
        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        ws_callback[0] = mock_ws_client.call_args.kwargs["callback"]

        conversation.run(blocking=True, poll_interval=0.01)

        assert conversation.state.execution_status.value == "waiting_for_confirmation"

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_run_preserves_post_run_snapshot_after_running_poll(
        self, mock_ws_client
    ):
        """An in-flight RUNNING REST poll must not discard a post-run snapshot."""
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)
        ws_callback = [lambda event: None]
        poll_count = [0]
        original_side_effect = mock_client_instance.request.side_effect

        def custom_side_effect(method, url, **kwargs):
            if method == "GET" and url == f"/api/conversations/{conversation_id}":
                poll_count[0] += 1
                ws_callback[0](self.full_state_event("finished"))
                response = Mock()
                response.status_code = 200
                response.raise_for_status.return_value = None
                response.json.return_value = {
                    "id": conversation_id,
                    "execution_status": "running",
                    "stats": {"usage_to_metrics": {}},
                }
                return response
            return original_side_effect(method, url, **kwargs)

        mock_client_instance.request.side_effect = custom_side_effect
        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        ws_callback[0] = mock_ws_client.call_args.kwargs["callback"]

        conversation.run(blocking=True, poll_interval=0.01, timeout=0.1)

        assert poll_count[0] == 1

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_run_ws_finished_is_only_a_hint_not_terminal(
        self, mock_ws_client
    ):
        """A WS-delivered FINISHED status must NOT terminate ``run()`` on its own.

        Regression test for the stop-hook race we observed in retry-16
        (run 25497962453, conversation dd86d184…, agourlay/zip-password-finder):

        Server-side timeline within a single ``LocalConversation.run`` loop:
          1. ``agent.step()`` sets ``execution_status = FINISHED``; that
             status update event is broadcast over the WebSocket.
          2. **Lock released** at end of iteration. Client observes
             FINISHED via WS.
          3. Next loop iteration acquires lock, runs stop hooks, hook
             returns rc=2, status reverts to RUNNING, ``continue``.

        With the old implementation, step 2 caused the client's
        ``_wait_for_run_completion`` to ``return`` immediately on the
        WS-delivered FINISHED — racing the server's hook eval and tearing
        down the agent-server pod (via ``workspace_keepalive`` exit) before
        the agent could consume its iteration budget.

        The fix: per-field WS FINISHED is ignored for completion. Only the
        post-run full-state snapshot is authoritative.
        """
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)

        # REST poll script: the first 3 polls show the server has flipped
        # *back* to RUNNING (the stop-hook revert); subsequent polls show
        # the agent's second finish, which should be honored.
        rest_script = [
            "running",
            "running",
            "running",
            "finished",
            "finished",
            "finished",
            "finished",
        ]
        poll_count = [0]
        original_side_effect = mock_client_instance.request.side_effect
        ws_callback = [lambda event: None]

        def custom_side_effect(method, url, **kwargs):
            if method == "POST" and url == f"/api/conversations/{conversation_id}/run":
                response = original_side_effect(method, url, **kwargs)
                ws_callback[0](
                    ConversationStateUpdateEvent(
                        key="execution_status", value="finished"
                    )
                )
                return response
            if method == "GET" and url == f"/api/conversations/{conversation_id}":
                idx = min(poll_count[0], len(rest_script) - 1)
                status = rest_script[idx]
                poll_count[0] += 1
                response = Mock()
                response.status_code = 200
                response.raise_for_status.return_value = None
                response.json.return_value = {
                    "id": conversation_id,
                    "execution_status": status,
                    "stats": {"usage_to_metrics": {}},
                }
                if poll_count[0] >= len(rest_script):
                    ws_callback[0](self.full_state_event("finished"))
                return response
            return original_side_effect(method, url, **kwargs)

        mock_client_instance.request.side_effect = custom_side_effect
        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        ws_callback[0] = mock_ws_client.call_args.kwargs["callback"]

        conversation.run(blocking=True, poll_interval=0.01)

        # Must have polled past the 3 RUNNING REST responses (race window),
        # then waited for the post-run full-state snapshot. Pre-fix this would
        # have returned on the WS FINISHED injected after the /run trigger with
        # poll_count == 0.
        assert poll_count[0] == len(rest_script), (
            f"Run() returned before the post-run snapshot. poll_count={poll_count[0]}"
        )

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_run_rest_finished_revert_waits_for_full_state(
        self, mock_ws_client
    ):
        """Do not return from REST FINISHED when a hook can still veto it."""
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)

        rest_script = [
            "finished",
            "finished",
            "finished",
            "running",
            "running",
            "finished",
            "finished",
            "finished",
            "finished",
        ]
        poll_count = [0]
        original_side_effect = mock_client_instance.request.side_effect

        def custom_side_effect(method, url, **kwargs):
            if method == "GET" and url == f"/api/conversations/{conversation_id}":
                idx = min(poll_count[0], len(rest_script) - 1)
                status = rest_script[idx]
                poll_count[0] += 1
                response = Mock()
                response.status_code = 200
                response.raise_for_status.return_value = None
                response.json.return_value = {
                    "id": conversation_id,
                    "execution_status": status,
                    "stats": {"usage_to_metrics": {}},
                }
                if poll_count[0] >= len(rest_script):
                    ws_callback[0](self.full_state_event("finished"))
                return response
            return original_side_effect(method, url, **kwargs)

        mock_client_instance.request.side_effect = custom_side_effect
        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance
        ws_callback = [lambda event: None]

        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        ws_callback[0] = mock_ws_client.call_args.kwargs["callback"]

        conversation.run(blocking=True, poll_interval=0.01)

        assert poll_count[0] >= len(rest_script), (
            f"Run() returned before the post-run full-state snapshot. "
            f"poll_count={poll_count[0]}"
        )

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_run_ws_error_still_terminates_immediately(
        self, mock_ws_client
    ):
        """ERROR via WS still raises immediately (not subject to hook reverts)."""
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)

        mock_ws_client.return_value = Mock()
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        error = ConversationErrorEvent(
            source="environment",
            code="LLMAuthenticationError",
            detail="invalid api key",
        )
        ws_callback = mock_ws_client.call_args.kwargs["callback"]

        original_side_effect = mock_client_instance.request.side_effect

        def post_run_seeds_error(method, url, **kwargs):
            resp = original_side_effect(method, url, **kwargs)
            if method == "POST" and url.endswith("/run"):
                conversation.state.events.add_event(error)
                ws_callback(
                    ConversationStateUpdateEvent(key="execution_status", value="error")
                )
            return resp

        mock_client_instance.request.side_effect = post_run_seeds_error

        with pytest.raises(ConversationRunError) as excinfo:
            conversation.run(blocking=True, poll_interval=10.0)

        attached = excinfo.value.conversation_error
        assert attached is not None
        assert attached is error
        classification = attached.classification
        assert classification is not None
        assert classification.kind == "auth"

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_run_stale_pre_run_snapshot_is_ignored(
        self, mock_ws_client
    ):
        """A full-state WS snapshot received before run() POST must not complete run().

        The WS subscription delivers an initial full-state snapshot during
        connect(). If that snapshot carries a non-RUNNING status (e.g. "idle"),
        it must NOT be treated as the post-run completion signal — _run_armed
        is not yet set at that point. run() should only complete once a
        full-state snapshot arrives after the POST /run call.
        """
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)
        ws_callback = [lambda event: None]
        original_side_effect = mock_client_instance.request.side_effect
        poll_count = [0]

        def custom_side_effect(method, url, **kwargs):
            resp = original_side_effect(method, url, **kwargs)
            if method == "GET" and url == f"/api/conversations/{conversation_id}":
                poll_count[0] += 1
                if poll_count[0] == 1:
                    # Fire the real post-run snapshot on the first REST poll (armed).
                    ws_callback[0](self.full_state_event("finished"))
            return resp

        mock_client_instance.request.side_effect = custom_side_effect
        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        ws_callback[0] = mock_ws_client.call_args.kwargs["callback"]

        # Inject a stale "idle" snapshot directly into the queue as if it
        # arrived from the initial subscription, before run() is called.
        # _run_armed is not set yet, so run_complete_callback would discard it,
        # but simulating a direct queue put lets us verify the guard works end-to-end.
        ws_callback[0](self.full_state_event("idle"))
        assert conversation._terminal_status_queue.empty(), (
            "Stale pre-run snapshot must not enter the queue (_run_armed not set)"
        )

        # run() should complete via the first REST poll's full-state event, not
        # the stale pre-run snapshot.
        conversation.run(blocking=True, poll_interval=0.01)
        assert poll_count[0] >= 1

    @pytest.mark.parametrize(
        ("initial_status", "final_status"),
        [
            ("finished", "finished"),
            ("waiting_for_confirmation", "waiting_for_confirmation"),
            ("finished", "waiting_for_confirmation"),
            ("waiting_for_confirmation", "finished"),
        ],
    )
    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_run_rest_hard_fallback_when_ws_silent(
        self, mock_ws_client, initial_status, final_status
    ):
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)
        elapsed = 0
        original_side_effect = mock_client_instance.request.side_effect

        def custom_side_effect(method, url, **kwargs):
            nonlocal elapsed
            resp = original_side_effect(method, url, **kwargs)
            if method == "GET" and url == f"/api/conversations/{conversation_id}":
                elapsed += 10
                resp.json.return_value["execution_status"] = (
                    initial_status if elapsed <= 30 else final_status
                )
            return resp

        mock_client_instance.request.side_effect = custom_side_effect
        mock_ws_client.return_value = Mock()

        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)

        with patch.object(remote_module, "time", Mock(monotonic=lambda: elapsed)):
            conversation.run(blocking=True, poll_interval=0.01, timeout=100)

        assert conversation.state.execution_status.value == final_status
        expected = 40 if initial_status == final_status else 70
        if final_status == "finished":
            expected += 10  # Final snapshot refresh.
        assert elapsed == expected

    @pytest.mark.parametrize("run_active", [False, True, None])
    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_confirmation_wait_respects_server_activity(
        self, mock_ws_client, run_active
    ):
        conversation_id = str(uuid.uuid4())
        client = self.setup_mock_client(conversation_id)
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        deliver = mock_ws_client.call_args.kwargs["callback"]
        original_request = client.request.side_effect
        elapsed = 0

        def request(method, url, **kwargs):
            nonlocal elapsed
            response = original_request(method, url, **kwargs)
            if method == "GET" and url == f"/api/conversations/{conversation_id}":
                elapsed += 10
                response.json.return_value.update(
                    execution_status="waiting_for_confirmation",
                    run_active=run_active if elapsed < 60 else False,
                )
                if run_active is True and elapsed == 10:
                    deliver(self.full_state_event("waiting_for_confirmation"))
            return response

        client.request.side_effect = request
        with patch.object(remote_module, "time", Mock(monotonic=lambda: elapsed)):
            conversation.run(poll_interval=0.01, timeout=100)

        expected = 60 if run_active is True else (40 if run_active is None else 10)
        assert elapsed == expected
        assert conversation.state.execution_status.value == "waiting_for_confirmation"

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_run_does_not_finish_on_approval_decision_leaf(self, mock_ws_client):
        conversation_id = str(uuid.uuid4())
        client = self.setup_mock_client(conversation_id)
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        deliver = mock_ws_client.call_args.kwargs["callback"]
        original_request = client.request.side_effect
        decision = ConfirmationDecisionEvent(
            decision=ConfirmationDecision.APPROVED, action_ids=["pending"]
        )
        approval_started = False
        elapsed = 0

        def request(method, url, **kwargs):
            nonlocal approval_started, elapsed
            response = original_request(method, url, **kwargs)
            if method == "POST" and url.endswith("/events/respond_to_confirmation"):
                approval_started = True
            elif method == "GET" and url == f"/api/conversations/{conversation_id}":
                if approval_started:
                    elapsed += 10
                    if elapsed == 10:
                        deliver(
                            self.full_state_event(
                                "waiting_for_confirmation", leaf_event_id=decision.id
                            )
                        )
                    if elapsed >= 60:
                        deliver(self.full_state_event("finished"))
                        return response
                response.json.return_value.update(
                    execution_status="waiting_for_confirmation",
                    leaf_event_id=decision.id if approval_started else "pending",
                )
            elif (
                method == "GET" and url.endswith("/events/search") and approval_started
            ):
                response.json.return_value["items"] = [decision.model_dump(mode="json")]
            return response

        client.request.side_effect = request
        with patch.object(remote_module, "time", Mock(monotonic=lambda: elapsed)):
            conversation.respond_to_confirmation(True)

        assert elapsed == 60
        assert conversation.state.execution_status.value == "finished"

    @pytest.mark.parametrize(
        ("response_status", "approval_running", "missing_wait_update"),
        [
            (409, False, False),
            (409, True, False),
            (409, False, True),
            (200, False, False),
            (200, True, False),
        ],
    )
    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_legacy_confirmation_fallback(
        self, mock_ws_client, response_status, approval_running, missing_wait_update
    ):
        conversation_id = str(uuid.uuid4())
        client = self.setup_mock_client(conversation_id)
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        deliver = mock_ws_client.call_args.kwargs["callback"]
        prior_status = ConversationStateUpdateEvent(
            key="execution_status", value="running"
        )
        pending = MessageEvent(
            source="agent",
            llm_message=Message(
                role="assistant", content=[TextContent(text="Pending")]
            ),
        )
        state_update = (
            prior_status
            if missing_wait_update
            else ConversationStateUpdateEvent(
                key="execution_status",
                value="running" if approval_running else "waiting_for_confirmation",
            )
        )
        recorded_events = (
            [state_update, pending] if missing_wait_update else [pending, state_update]
        )
        deliver(
            self.full_state_event("waiting_for_confirmation", leaf_event_id=pending.id)
        )
        original_request = client.request.side_effect
        run_started = False
        elapsed = 0

        def request(method, url, **kwargs):
            nonlocal run_started, elapsed
            response = original_request(method, url, **kwargs)
            if method == "POST" and url.endswith("/run"):
                run_started = True
                response.status_code = response_status
            elif method == "GET" and url == f"/api/conversations/{conversation_id}":
                if run_started:
                    elapsed += 10
                    if approval_running and elapsed >= 60:
                        deliver(self.full_state_event("finished"))
                        return response
                response.json.return_value.update(
                    execution_status="waiting_for_confirmation",
                    leaf_event_id=pending.id,
                )
            elif method == "GET" and url.endswith("/events/search"):
                response.json.return_value["items"] = [
                    event.model_dump(mode="json") for event in recorded_events
                ]
            return response

        client.request.side_effect = request
        with patch.object(remote_module, "time", Mock(monotonic=lambda: elapsed)):
            conversation.run(poll_interval=0.01, timeout=100)

        assert elapsed == (60 if approval_running else 40)
        assert conversation.state.execution_status.value == (
            "finished" if approval_running else "waiting_for_confirmation"
        )

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_run_full_state_updates_cached_state(
        self, mock_ws_client
    ):
        """Post-run full-state snapshots update cached state before run() returns."""
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)

        stale_info = {
            "id": conversation_id,
            "execution_status": "finished",
            "stats": {"usage_to_metrics": {}},
        }
        final_info = {
            "id": conversation_id,
            "execution_status": "finished",
            "stats": {
                "usage_to_metrics": {
                    "test-llm": {
                        "model_name": "gpt-4o-mini",
                        "accumulated_cost": 1.25,
                        "accumulated_token_usage": {
                            "model": "gpt-4o-mini",
                            "prompt_tokens": 120,
                            "completion_tokens": 30,
                            "cache_read_tokens": 0,
                            "cache_write_tokens": 0,
                            "reasoning_tokens": 0,
                            "context_window": 200000,
                            "per_turn_token": 150,
                            "response_id": "",
                        },
                    }
                }
            },
        }

        poll_count = [0]
        original_side_effect = mock_client_instance.request.side_effect
        ws_callback = [lambda event: None]

        def custom_side_effect(method, url, **kwargs):
            if method == "GET" and url == f"/api/conversations/{conversation_id}":
                poll_count[0] += 1
                response = Mock()
                response.status_code = 200
                response.raise_for_status.return_value = None
                if poll_count[0] <= 2:
                    response.json.return_value = {
                        "id": conversation_id,
                        "execution_status": "running",
                        "stats": {"usage_to_metrics": {}},
                    }
                elif poll_count[0] <= 4:
                    response.json.return_value = stale_info
                else:
                    response.json.return_value = final_info
                    ws_callback[0](
                        ConversationStateUpdateEvent(
                            key=FULL_STATE_KEY,
                            value=final_info,
                        )
                    )
                return response
            return original_side_effect(method, url, **kwargs)

        mock_client_instance.request.side_effect = custom_side_effect

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        ws_callback[0] = mock_ws_client.call_args.kwargs["callback"]
        conversation.state._cached_state = {
            "id": conversation_id,
            "execution_status": "running",
            "stats": {"usage_to_metrics": {}},
        }

        conversation.run(blocking=True, poll_interval=0.01)

        assert poll_count[0] >= 1
        assert "test-llm" in conversation.state.stats.usage_to_metrics
        assert conversation.state.stats.usage_to_metrics[
            "test-llm"
        ].accumulated_cost == pytest.approx(1.25)

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_run_error_status_raises(self, mock_ws_client):
        """Test that error status raises ConversationRunError."""
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)

        original_side_effect = mock_client_instance.request.side_effect

        def custom_side_effect(method, url, **kwargs):
            if method == "GET" and url == f"/api/conversations/{conversation_id}":
                response = Mock()
                response.raise_for_status.return_value = None
                response.json.return_value = {
                    "id": conversation_id,
                    "execution_status": "error",
                }
                return response
            return original_side_effect(method, url, **kwargs)

        mock_client_instance.request.side_effect = custom_side_effect

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        with pytest.raises(ConversationRunError) as exc_info:
            conversation.run(poll_interval=0.01)
        assert "error" in str(exc_info.value).lower()

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_run_stuck_status_raises(self, mock_ws_client):
        """Test that stuck status raises ConversationRunError."""
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)

        original_side_effect = mock_client_instance.request.side_effect

        def custom_side_effect(method, url, **kwargs):
            if method == "GET" and url == f"/api/conversations/{conversation_id}":
                response = Mock()
                response.raise_for_status.return_value = None
                response.json.return_value = {
                    "id": conversation_id,
                    "execution_status": "stuck",
                }
                return response
            return original_side_effect(method, url, **kwargs)

        mock_client_instance.request.side_effect = custom_side_effect

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        with pytest.raises(ConversationRunError) as exc_info:
            conversation.run(poll_interval=0.01)
        assert "stuck" in str(exc_info.value).lower()

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_run_404_raises(self, mock_ws_client):
        """Test that 404s during polling raise ConversationRunError."""
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)

        original_side_effect = mock_client_instance.request.side_effect

        def custom_side_effect(method, url, **kwargs):
            if method == "GET" and url == f"/api/conversations/{conversation_id}":
                request = httpx.Request("GET", f"http://localhost{url}")
                return httpx.Response(404, request=request, text="Not Found")
            return original_side_effect(method, url, **kwargs)

        mock_client_instance.request.side_effect = custom_side_effect

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        with pytest.raises(ConversationRunError) as exc_info:
            conversation.run(poll_interval=0.01)
        assert "not found" in str(exc_info.value).lower()

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_run_timeout(self, mock_ws_client):
        """Test that run() raises ConversationRunError on timeout."""
        from openhands.sdk.conversation.exceptions import ConversationRunError

        # Setup mocks
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)

        # Always return "running" status to trigger timeout
        original_side_effect = mock_client_instance.request.side_effect

        def custom_side_effect(method, url, **kwargs):
            if method == "GET" and url == f"/api/conversations/{conversation_id}":
                response = Mock()
                response.raise_for_status.return_value = None
                response.json.return_value = {
                    "id": conversation_id,
                    "execution_status": "running",
                }
                return response
            return original_side_effect(method, url, **kwargs)

        mock_client_instance.request.side_effect = custom_side_effect

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        # Create conversation and run with very short timeout
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)

        with pytest.raises(ConversationRunError) as exc_info:
            conversation.run(blocking=True, poll_interval=0.01, timeout=0.05)

        # Verify the error contains timeout information
        assert "timed out" in str(exc_info.value).lower()

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_set_confirmation_policy(self, mock_ws_client):
        """Test setting confirmation policy."""
        # Setup mocks
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        # Create conversation and set policy
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        policy = AlwaysConfirm()
        conversation.set_confirmation_policy(policy)

        # Verify policy API call
        request_calls = [
            call
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "POST"
            and f"/api/conversations/{conversation_id}/confirmation_policy"
            in call[0][1]
        ]
        assert len(request_calls) >= 1, (
            "Should have made a POST call to confirmation_policy endpoint"
        )

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_reject_pending_actions(self, mock_ws_client):
        """Test rejecting pending actions."""
        # Setup mocks
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        # Create conversation and reject actions
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        conversation.reject_pending_actions("Custom rejection reason")

        # Verify reject API call
        request_calls = [
            call
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "POST"
            and f"/api/conversations/{conversation_id}/events/respond_to_confirmation"
            in call[0][1]
        ]
        assert len(request_calls) >= 1, (
            "Should have made a POST call to respond_to_confirmation endpoint"
        )

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_pause(self, mock_ws_client):
        """Test pausing the conversation."""
        # Setup mocks
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        # Create conversation and pause
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        conversation.pause()

        # Verify pause API call
        request_calls = [
            call
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "POST"
            and f"/api/conversations/{conversation_id}/pause" in call[0][1]
        ]
        assert len(request_calls) >= 1, "Should have made a POST call to pause endpoint"

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_interrupt(self, mock_ws_client):
        """interrupt() must POST to /interrupt, not degrade to /pause."""
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        conversation.interrupt()

        posts = [
            call[0][1]
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "POST"
        ]
        assert any(
            f"/api/conversations/{conversation_id}/interrupt" in url for url in posts
        ), "Should have made a POST call to interrupt endpoint"
        assert not any(
            f"/api/conversations/{conversation_id}/pause" in url for url in posts
        ), "interrupt() must not degrade to the pause endpoint"

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_load_plugin(self, mock_ws_client):
        """load_plugin() POSTs the plugin reference to the server."""
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        conversation.load_plugin("review-bot@team")

        matching_calls = [
            call
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "POST"
            and f"/api/conversations/{conversation_id}/load_plugin" in call[0][1]
        ]
        assert len(matching_calls) == 1
        assert matching_calls[0].kwargs["json"] == {"plugin_ref": "review-bot@team"}

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_update_secrets(self, mock_ws_client):
        """Test updating secrets."""
        # Setup mocks
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        # Create conversation and update secrets
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)

        # Test with string secrets
        from typing import cast

        from openhands.sdk.conversation.secret_registry import SecretValue

        secrets = cast(
            dict[str, SecretValue],
            {
                "api_key": "secret_value",
                "token": "another_secret",
            },
        )
        conversation.update_secrets(secrets)

        # Verify secrets API call
        request_calls = [
            call
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "POST"
            and f"/api/conversations/{conversation_id}/secrets" in call[0][1]
        ]
        assert len(request_calls) >= 1, (
            "Should have made a POST call to secrets endpoint"
        )

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_update_secrets_callable(self, mock_ws_client):
        """Test updating secrets with callable values."""
        # Setup mocks
        conversation_id = str(uuid.uuid4())
        mock_client_instance = self.setup_mock_client(conversation_id=conversation_id)

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        # Create conversation and update secrets with callable
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)

        def get_secret():
            return "callable_secret_value"

        secrets: dict[str, SecretValue] = {
            "api_key": "string_secret",
            "callable_secret": get_secret,  # type: ignore[dict-item]
        }
        conversation.update_secrets(secrets)

        # Verify secrets API call with resolved callable
        request_calls = [
            call
            for call in mock_client_instance.request.call_args_list
            if call[0][0] == "POST"
            and f"/api/conversations/{conversation_id}/secrets" in call[0][1]
        ]
        assert len(request_calls) >= 1, (
            "Should have made a POST call to secrets endpoint"
        )

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_close(self, mock_ws_client):
        """Test closing the conversation."""
        # Setup mocks
        mock_client_instance = self.setup_mock_client()

        conversation_id = str(uuid.uuid4())
        mock_conv_response = self.create_mock_conversation_response(conversation_id)
        mock_events_response = self.create_mock_events_response()

        mock_client_instance.post.return_value = mock_conv_response
        mock_client_instance.get.return_value = mock_events_response

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        # Create conversation and close
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        conversation.close()

        # Verify WebSocket client was stopped
        mock_ws_instance.stop.assert_called_once()

        # Verify HTTP client was NOT closed because it's shared with the workspace.
        # The workspace owns the client and will close it during its own cleanup.
        mock_client_instance.close.assert_not_called()

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_close_reports_accumulated_cost_to_workspace(self, mock_ws_client):
        """Closing hands the accumulated LLM cost to the workspace."""
        self.setup_mock_client()
        mock_ws_client.return_value = Mock()
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        metrics = Metrics(model_name="gpt-4o-mini")
        metrics.add_cost(0.75)
        stats = ConversationStats(usage_to_metrics={"agent": metrics})
        conversation.state.update_state_from_event(
            self.full_state_event("finished", stats=stats.model_dump(mode="json"))
        )

        conversation.close()

        assert self.workspace.accumulated_cost == 0.75

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_close_does_not_fetch_state_to_read_cost(self, mock_ws_client):
        """Closing never fetches state over HTTP — the server may already be gone."""
        mock_client_instance = self.setup_mock_client()
        mock_ws_client.return_value = Mock()
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        mock_client_instance.request.reset_mock()

        conversation.close()

        assert mock_client_instance.request.call_args_list == []

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_close_leaves_cost_unreported_when_state_has_no_stats(self, mock_ws_client):
        """An unknown cost stays unreported rather than being reported as 0.0."""
        self.setup_mock_client()
        mock_ws_client.return_value = Mock()
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)
        conversation.state.update_state_from_event(
            ConversationStateUpdateEvent(key="execution_status", value="finished")
        )

        conversation.close()

        assert self.workspace.accumulated_cost is None

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_close_reports_streamed_cost_on_error_only_wakeup(self, mock_ws_client):
        """The failure path reports this run's spend, not the subscribe snapshot.

        ERROR/STUCK wake run() from a per-field update, so close() runs before
        the server's post-run full-state snapshot lands. Cost is still correct
        because the agent server streams a "stats" update after every LLM
        response (EventService._setup_stats_streaming).
        """
        self.setup_mock_client()
        mock_ws_client.return_value = Mock()
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)

        # Subscribe-time full-state snapshot: stats exist, but cost is still 0.
        conversation.state.update_state_from_event(
            self.full_state_event(
                "running", stats=ConversationStats().model_dump(mode="json")
            )
        )
        # Server streams stats after the run's LLM response.
        metrics = Metrics(model_name="gpt-4o-mini")
        metrics.add_cost(0.75)
        conversation.state.update_state_from_event(
            ConversationStateUpdateEvent(
                key="stats",
                value=ConversationStats(usage_to_metrics={"agent": metrics}),
            )
        )
        # Run fails: only the per-field status update arrives before close().
        conversation.state.update_state_from_event(
            ConversationStateUpdateEvent(key="execution_status", value="error")
        )

        conversation.close()

        assert self.workspace.accumulated_cost == 0.75

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_cleanup_lifecycle_flags(self, mock_ws_client):
        """RemoteConversation cleanup updates declared lifecycle flags.

        Verifies that close() updates flags and is idempotent.
        """
        conversation_id = uuid.uuid4()
        self.setup_mock_client(str(conversation_id))

        conversation = RemoteConversation(
            agent=self.agent,
            workspace=self.workspace,
            conversation_id=conversation_id,
        )
        assert conversation.cleanup_initiated is False
        assert conversation.cleanup_complete is False

        conversation.close()
        assert conversation.cleanup_initiated is True
        assert conversation.cleanup_complete is True

        # close() is idempotent
        conversation.close()
        assert conversation.cleanup_complete is True

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_stuck_detector_not_implemented(self, mock_ws_client):
        """Test that stuck_detector property raises NotImplementedError."""
        # Setup mocks
        mock_client_instance = self.setup_mock_client()

        conversation_id = str(uuid.uuid4())
        mock_conv_response = self.create_mock_conversation_response(conversation_id)
        mock_events_response = self.create_mock_events_response()

        mock_client_instance.post.return_value = mock_conv_response
        mock_client_instance.get.return_value = mock_events_response

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        # Create conversation
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)

        # Accessing stuck_detector should raise NotImplementedError
        with pytest.raises(
            NotImplementedError, match="stuck detection is not available"
        ):
            _ = conversation.stuck_detector

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_with_callbacks(self, mock_ws_client):
        """Test RemoteConversation with custom callbacks."""
        # Setup mocks
        mock_client_instance = self.setup_mock_client()

        conversation_id = str(uuid.uuid4())
        mock_conv_response = self.create_mock_conversation_response(conversation_id)
        mock_events_response = self.create_mock_events_response()

        mock_client_instance.post.return_value = mock_conv_response
        mock_client_instance.get.return_value = mock_events_response

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        # Create custom callback
        callback_calls = []

        def custom_callback(event):
            callback_calls.append(event)

        # Create conversation with callback
        _conversation = RemoteConversation(
            agent=self.agent,
            workspace=self.workspace,
            callbacks=[custom_callback],
        )

        # Verify WebSocket client was created with callback
        # The callback should be a composed callback that includes the custom callback
        mock_ws_client.assert_called_once()
        call_args = mock_ws_client.call_args
        assert "callback" in call_args[1]  # Should have a callback parameter

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_with_visualize(self, mock_ws_client):
        """Test RemoteConversation with visualizer=DefaultConversationVisualizer()."""
        # Setup mocks
        mock_client_instance = self.setup_mock_client()

        conversation_id = str(uuid.uuid4())
        mock_conv_response = self.create_mock_conversation_response(conversation_id)
        mock_events_response = self.create_mock_events_response()

        mock_client_instance.post.return_value = mock_conv_response
        mock_client_instance.get.return_value = mock_events_response

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        # Create a custom visualizer instance
        custom_visualizer = DefaultConversationVisualizer()

        # Create conversation with visualizer=DefaultConversationVisualizer()
        conversation = RemoteConversation(
            agent=self.agent,
            workspace=self.workspace,
            visualizer=custom_visualizer,
        )

        # Verify the custom visualizer instance is used directly
        assert conversation._visualizer is custom_visualizer

        # Verify the visualizer's on_event callback is in the callbacks list
        assert custom_visualizer.on_event in conversation._callbacks

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_host_url_normalization(self, mock_ws_client):
        """Test that host URL is normalized correctly."""
        # Setup mocks
        mock_client_instance = self.setup_mock_client()

        conversation_id = str(uuid.uuid4())
        mock_conv_response = self.create_mock_conversation_response(conversation_id)
        mock_events_response = self.create_mock_events_response()

        mock_client_instance.post.return_value = mock_conv_response
        mock_client_instance.get.return_value = mock_events_response

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        # Test with trailing slash
        host_with_slash = "http://localhost:8000/"
        workspace_with_slash = RemoteWorkspace(host=host_with_slash, working_dir="/tmp")
        workspace_with_slash._client = mock_client_instance
        conversation = RemoteConversation(
            agent=self.agent, workspace=workspace_with_slash
        )

        # Verify trailing slash was removed and workspace host was normalized
        assert conversation.workspace.host == "http://localhost:8000"

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_execute_tool_not_implemented(self, mock_ws_client):
        """Test that execute_tool raises NotImplementedError for RemoteConversation."""
        # Setup mocks
        mock_client_instance = self.setup_mock_client()

        conversation_id = str(uuid.uuid4())
        mock_conv_response = self.create_mock_conversation_response(conversation_id)
        mock_events_response = self.create_mock_events_response()

        mock_client_instance.post.return_value = mock_conv_response
        mock_client_instance.get.return_value = mock_events_response

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        # Create conversation
        conversation = RemoteConversation(agent=self.agent, workspace=self.workspace)

        # Create a dummy action (using a simple mock)
        from unittest.mock import MagicMock

        mock_action = MagicMock()

        # Verify execute_tool raises NotImplementedError
        with pytest.raises(NotImplementedError) as exc_info:
            conversation.execute_tool("any_tool", mock_action)

        assert "not yet supported for RemoteConversation" in str(exc_info.value)

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_remote_conversation_calls_register_conversation(self, mock_ws_client):
        """Test RemoteConversation.__init__ calls workspace.register_conversation."""
        conversation_id = str(uuid.uuid4())
        self.setup_mock_client(conversation_id=conversation_id)

        mock_ws_instance = Mock()
        mock_ws_client.return_value = mock_ws_instance

        # Patch register_conversation at the class level to verify it gets called
        with patch.object(RemoteWorkspace, "register_conversation") as mock_register:
            # Create RemoteConversation - this should call register_conversation
            _conversation = RemoteConversation(
                agent=self.agent,
                workspace=self.workspace,
            )

            # Verify register_conversation was called with the conversation ID
            mock_register.assert_called_once_with(conversation_id)

    @patch(
        "openhands.sdk.conversation.impl.remote_conversation.WebSocketCallbackClient"
    )
    def test_reconnect_replays_missed_events_to_callbacks_once(self, mock_ws_client):
        """Events stored while the socket was down reach callbacks on reconnect."""

        def user_message(text: str) -> MessageEvent:
            return MessageEvent(
                source="user",
                llm_message=Message(role="user", content=[TextContent(text=text)]),
            )

        history = user_message("history")
        live = user_message("live")
        missed_1 = user_message("missed 1")
        missed_2 = user_message("missed 2")
        after = user_message("after")
        server_events = [history]

        mock_client_instance = self.setup_mock_client()
        default_side_effect = mock_client_instance.request.side_effect

        def request_side_effect(method, url, **kwargs):
            if method == "GET" and url.endswith("/events/search"):
                return self.create_mock_events_response(
                    [event.model_dump(mode="json") for event in server_events]
                )
            return default_side_effect(method, url, **kwargs)

        mock_client_instance.request.side_effect = request_side_effect
        mock_ws_client.return_value = Mock()
        seen: list[str] = []

        conversation = RemoteConversation(
            agent=self.agent,
            workspace=self.workspace,
            callbacks=[
                lambda e: seen.append(e.id) if isinstance(e, MessageEvent) else None
            ],
        )
        ws_callback = mock_ws_client.call_args.kwargs["callback"]
        on_reconnect = mock_ws_client.call_args.kwargs["on_reconnect"]

        server_events.append(live)
        ws_callback(live)
        # The socket drops; the server records two events nobody streams.
        server_events.extend([missed_1, missed_2])

        on_reconnect()
        # The new subscription may still deliver an event the replay covered.
        ws_callback(missed_2)
        server_events.append(after)
        ws_callback(after)

        assert seen == [live.id, missed_1.id, missed_2.id, after.id]
        assert [e.id for e in conversation.state.events] == [
            history.id,
            live.id,
            missed_1.id,
            missed_2.id,
            after.id,
        ]
