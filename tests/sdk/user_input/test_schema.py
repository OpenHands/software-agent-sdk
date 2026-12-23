"""The user-input schema, shown on the five kinds of request it must carry.

Expected shapes come from MCP elicitation (spec 2026-07-28) and from what each
asker sends today: ``ask_user``'s action, ``request_secret``'s parameters, an
automation manifest's ``config_schema``.
"""

import pytest
from pydantic import TypeAdapter, ValidationError

from openhands.sdk.user_input import (
    AskedByAgent,
    AskedByMcpServer,
    BooleanInput,
    ChoiceInput,
    Form,
    FormRequest,
    MultiChoiceInput,
    NumberInput,
    Option,
    SecretInput,
    TextInput,
    UrlRequest,
    UserInputAnswer,
    UserInputRequest,
)


# ── 1. ask_user ──────────────────────────────────────────────────────────────

ASK_USER = UserInputRequest(
    asked_by=AskedByAgent(tool="ask_user"),
    action_id="evt-ask-1",
    request=FormRequest(
        message="Pick the database for the new service",
        form=Form(
            properties={
                "choice": ChoiceInput(
                    options=[
                        Option(
                            const="Postgres",
                            title="Postgres",
                            description="Reuses the cluster we already run.",
                        ),
                        Option(
                            const="SQLite",
                            title="SQLite",
                            description="No server; fine below one writer.",
                        ),
                    ],
                    recommended="Postgres",
                ),
                "words": TextInput(title="Or in your own words", multiline=True),
            }
        ),
    ),
)


def test_ask_user_dumps_as_mcp_json_schema_plus_extensions():
    schema = ASK_USER.request.model_dump(exclude_none=True, exclude_defaults=True)
    choice = schema["requestedSchema"]["properties"]["choice"]
    assert choice["oneOf"][0] == {
        "const": "Postgres",
        "title": "Postgres",
        "description": "Reuses the cluster we already run.",
    }
    assert choice["recommended"] == "Postgres"
    assert "default" not in choice


def test_ask_user_answers():
    tap = UserInputAnswer(action="accept", content={"choice": "SQLite"})
    words = UserInputAnswer(action="accept", content={"words": "Neither, use S3"})
    tap.check(ASK_USER.request)
    words.check(ASK_USER.request)
    with pytest.raises(ValueError, match="not one of the options"):
        UserInputAnswer(action="accept", content={"choice": "Mongo"}).check(
            ASK_USER.request
        )
    with pytest.raises(ValueError, match="not one of the options"):
        UserInputAnswer(action="accept", content={"choice": ["SQLite"]}).check(
            ASK_USER.request
        )


def test_empty_accept_is_refused_and_decline_means_skip():
    with pytest.raises(ValueError, match="at least one field"):
        UserInputAnswer(action="accept", content={}).check(ASK_USER.request)
    with pytest.raises(ValueError, match="at least one field"):
        UserInputAnswer(action="accept").check(ASK_USER.request)
    UserInputAnswer(action="decline").check(ASK_USER.request)


def test_recommended_must_be_an_option():
    with pytest.raises(ValidationError, match="recommended"):
        ChoiceInput(options=[Option(const="a", title="A")], recommended="b")


def test_coordinator_passes_on_a_workers_question():
    relayed = ASK_USER.model_copy(
        update={"for_conversation": "conv-worker", "for_request": "req-7"}
    )
    assert relayed.for_conversation == "conv-worker"
    with pytest.raises(ValidationError, match="for_request needs for_conversation"):
        UserInputRequest.model_validate(
            ASK_USER.model_dump() | {"for_request": "req-7"}
        )


# ── 2. request_secret ────────────────────────────────────────────────────────

REQUEST_SECRET = UserInputRequest(
    asked_by=AskedByAgent(tool="request_secret"),
    action_id="evt-secret-1",
    request=FormRequest(
        message="I need a GitHub token to push the branch.",
        form=Form(
            properties={
                "GITHUB_TOKEN": SecretInput(
                    description="Needs the repo scope for enyst/insider."
                )
            },
            required=["GITHUB_TOKEN"],
        ),
    ),
)


def test_request_secret_answer_carries_the_saved_name_not_the_value():
    saved = UserInputAnswer(action="accept", content={"GITHUB_TOKEN": "GH_PUSH"})
    saved.check(REQUEST_SECRET.request)
    declined = UserInputAnswer(action="decline")
    declined.check(REQUEST_SECRET.request)
    field = REQUEST_SECRET.request.model_dump()["requestedSchema"]["properties"]
    assert field["GITHUB_TOKEN"]["format"] == "secret"


def test_only_accept_carries_content():
    with pytest.raises(ValidationError, match="Only an accept"):
        UserInputAnswer(action="cancel", content={"GITHUB_TOKEN": "x"})


# ── 3. An MCP server's form elicitation, as the server sends it ──────────────

MCP_FORM_PARAMS = {
    "mode": "form",
    "message": "Please provide your contact information",
    "requestedSchema": {
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "Your full name"},
            "email": {"type": "string", "format": "email"},
            "age": {"type": "number", "minimum": 18},
            "newsletter": {"type": "boolean", "default": False},
            "color": {"type": "string", "enum": ["Red", "Green", "Blue"]},
            "tags": {
                "type": "array",
                "minItems": 1,
                "maxItems": 2,
                "items": {
                    "anyOf": [
                        {"const": "#FF0000", "title": "Red"},
                        {"const": "#00FF00", "title": "Green"},
                    ]
                },
            },
        },
        "required": ["name", "email"],
    },
}


def test_mcp_form_elicitation_parses_as_sent():
    request = UserInputRequest(
        asked_by=AskedByMcpServer(server="crm", tool="create_contact"),
        action_id="evt-mcp-1",
        request=MCP_FORM_PARAMS,  # pyright: ignore[reportArgumentType]
    )
    assert isinstance(request.request, FormRequest)
    fields = request.request.form.properties
    assert isinstance(fields["name"], TextInput)
    assert isinstance(fields["age"], NumberInput)
    assert isinstance(fields["newsletter"], BooleanInput)
    assert isinstance(fields["color"], ChoiceInput)
    assert [o.const for o in fields["color"].options] == ["Red", "Green", "Blue"]
    assert isinstance(fields["tags"], MultiChoiceInput)


def test_mcp_form_without_mode_is_a_form():
    params = {k: v for k, v in MCP_FORM_PARAMS.items() if k != "mode"}
    request = TypeAdapter(UserInputRequest).validate_python(
        {
            "asked_by": {"type": "mcp_server", "server": "crm", "tool": "t"},
            "action_id": "evt",
            "request": params,
        }
    )
    assert isinstance(request.request, FormRequest)


def test_mcp_answer_is_checked_against_the_form():
    form = FormRequest.model_validate(MCP_FORM_PARAMS)
    UserInputAnswer(
        action="accept",
        content={"name": "Ada", "email": "ada@example.com", "tags": ["#FF0000"]},
    ).check(form)
    with pytest.raises(ValueError) as e:
        UserInputAnswer(
            action="accept", content={"name": "Ada", "age": 12, "tags": []}
        ).check(form)
    assert "'email' is required" in str(e.value)
    assert "'age' is below 18" in str(e.value)
    assert "'tags' needs at least 1 picked" in str(e.value)


# ── 4. A URL request ─────────────────────────────────────────────────────────


def test_url_request_accepts_without_content():
    request = UserInputRequest(
        asked_by=AskedByMcpServer(server="linear", tool="create_issue"),
        action_id="evt-mcp-2",
        request=UrlRequest(
            message="Connect your Linear account to continue.",
            url="https://mcp.linear.example/connect",
        ),
    )
    UserInputAnswer(action="accept").check(request.request)
    with pytest.raises(ValueError, match="carries no content"):
        UserInputAnswer(action="accept", content={"x": "y"}).check(request.request)
    with pytest.raises(ValidationError):
        UrlRequest(message="Open", url="javascript:alert(1)")


# ── 5. An automation's config_schema, outside any conversation ───────────────

CONFIG_SCHEMA = {
    "type": "object",
    "properties": {
        "repo": {"type": "string", "title": "Repository"},
        "max_issues": {"type": "integer", "minimum": 1, "default": 10},
        "dry_run": {"type": "boolean", "default": True},
        "cadence": {"type": "string", "enum": ["daily", "weekly"]},
    },
    "required": ["repo"],
}


def test_automation_config_schema_is_a_form():
    form = Form.model_validate(CONFIG_SCHEMA)
    assert isinstance(form.properties["max_issues"], NumberInput)
    form.check({"repo": "enyst/insider", "max_issues": 5, "cadence": "weekly"})
    with pytest.raises(ValueError, match="whole number"):
        form.check({"repo": "enyst/insider", "max_issues": 2.5})


def test_required_must_name_a_field():
    with pytest.raises(ValidationError, match="unknown fields"):
        Form.model_validate(CONFIG_SCHEMA | {"required": ["owner"]})
