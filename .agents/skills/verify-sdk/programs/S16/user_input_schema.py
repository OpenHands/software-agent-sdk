"""The user-input request schema (`openhands.sdk.user_input`) on its own.

Usage: user_input_schema.py

Parses an MCP elicitation `requestedSchema` (untitled `enum`, titled `oneOf`,
integer, boolean, multi-select, a `format: secret` field) as a form request
with no `mode`, dumps it back, parses a URL request, and checks answers
against both. Reports the field kinds, the round trip, each refusal's message
and what each answer check says. No conversation, no model.
"""

from sdk_verify import emit

from openhands.sdk.user_input import (
    AskedByMcpServer,
    UserInputAnswer,
    UserInputRequest,
)


def attempt(fn):
    try:
        fn()
        return None
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"[:300]


mcp_request = {
    "asked_by": {"type": "mcp_server", "server": "deploy", "tool": "release"},
    "action_id": "call-1",
    "request": {
        "message": "Pick the release settings",
        "requestedSchema": {
            "type": "object",
            "properties": {
                "env": {"type": "string", "enum": ["staging", "prod"]},
                "region": {
                    "type": "string",
                    "oneOf": [
                        {"const": "eu", "title": "Europe"},
                        {"const": "us", "title": "United States"},
                    ],
                },
                "replicas": {"type": "integer", "minimum": 1, "maximum": 5},
                "notify": {"type": "boolean"},
                "tags": {
                    "type": "array",
                    "items": {"enum": ["a", "b", "c"]},
                    "maxItems": 2,
                },
                "note": {"type": "string", "maxLength": 5},
                "token": {"type": "string", "format": "secret"},
            },
            "required": ["env", "replicas"],
        },
    },
}
request = UserInputRequest.model_validate(mcp_request)
form = request.request.form
dumped = request.model_dump(mode="json")
reparsed = UserInputRequest.model_validate(dumped)

url_request = UserInputRequest.model_validate(
    {
        "asked_by": {"type": "acp_agent", "provider": "claude-code"},
        "action_id": "call-2",
        "request": {
            "mode": "url",
            "message": "Sign in",
            "url": "https://example.com/login",
        },
    }
)


def check(answer: dict, req=request) -> str | None:
    return attempt(lambda: UserInputAnswer.model_validate(answer).check(req.request))


good = {
    "env": "prod",
    "region": "eu",
    "replicas": 3,
    "notify": True,
    "tags": ["a", "c"],
    "note": "hi",
    "token": "DEPLOY_TOKEN",
}
emit(
    {
        "mode": request.request.mode,
        "asked_by": type(request.asked_by).__name__,
        "asked_by_is_mcp": isinstance(request.asked_by, AskedByMcpServer),
        "kinds": {k: v.input_kind for k, v in form.properties.items()},
        "env_options": [o.title for o in form.properties["env"].options],
        "dumped_schema_key": "requestedSchema" in dumped["request"],
        "dumped_region_key": "oneOf"
        in dumped["request"]["requestedSchema"]["properties"]["region"],
        "round_trip_equal": reparsed == request,
        "url_mode": url_request.request.mode,
        "answers": {
            "good": check({"action": "accept", "content": good}),
            "bad": check(
                {
                    "action": "accept",
                    "content": {
                        "env": "dev",
                        "replicas": 2.5,
                        "tags": ["a", "b", "c"],
                        "note": "toolong",
                        "extra": "x",
                    },
                }
            ),
            "missing_required": check({"action": "accept", "content": {"env": "prod"}}),
            "blank_accept": check({"action": "accept", "content": {"note": " "}}),
            "decline": check({"action": "decline"}),
            "decline_with_content": check(
                {"action": "decline", "content": {"env": "prod"}}
            ),
            "url_accept": check({"action": "accept"}, url_request),
            "url_with_content": check(
                {"action": "accept", "content": {"x": "y"}}, url_request
            ),
        },
        "refusals": {
            "recommended_not_option": attempt(
                lambda: UserInputRequest.model_validate(
                    {
                        **mcp_request,
                        "request": {
                            "message": "m",
                            "requestedSchema": {
                                "properties": {
                                    "c": {
                                        "type": "string",
                                        "enum": ["x"],
                                        "recommended": "y",
                                    }
                                }
                            },
                        },
                    }
                )
            ),
            "duplicate_options": attempt(
                lambda: UserInputRequest.model_validate(
                    {
                        **mcp_request,
                        "request": {
                            "message": "m",
                            "requestedSchema": {
                                "properties": {
                                    "c": {"type": "string", "enum": ["x", "x"]}
                                }
                            },
                        },
                    }
                )
            ),
            "required_unknown": attempt(
                lambda: UserInputRequest.model_validate(
                    {
                        **mcp_request,
                        "request": {
                            "message": "m",
                            "requestedSchema": {
                                "properties": {"c": {"type": "boolean"}},
                                "required": ["d"],
                            },
                        },
                    }
                )
            ),
            "url_not_http": attempt(
                lambda: UserInputRequest.model_validate(
                    {
                        **mcp_request,
                        "request": {
                            "mode": "url",
                            "message": "m",
                            "url": "file:///etc",
                        },
                    }
                )
            ),
            "for_request_alone": attempt(
                lambda: UserInputRequest.model_validate(
                    {**mcp_request, "for_request": "r1"}
                )
            ),
            "extra_field": attempt(
                lambda: UserInputRequest.model_validate({**mcp_request, "surprise": 1})
            ),
        },
    }
)
