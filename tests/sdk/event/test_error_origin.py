from types import FunctionType

from openhands.sdk.event.conversation_error import ConversationErrorEvent
from openhands.sdk.event.error_origin import error_origin_fields
from openhands.sdk.event.llm_convertible import AgentErrorEvent


def first_site(message: str) -> None:
    raise ValueError(message)


def second_site(message: str) -> None:
    raise ValueError(message)


def _caught_error(site, message: str, module: str) -> ValueError:
    func = FunctionType(site.__code__, {"__name__": module})
    try:
        func(message)
    except ValueError as exc:
        return exc
    raise AssertionError("Expected a ValueError")


def test_key_groups_by_code_location_and_keeps_message_private():
    first = error_origin_fields(
        _caught_error(first_site, "/private/workspace/input", "openhands.sdk.fakes")
    )
    repeated = error_origin_fields(
        _caught_error(first_site, "another-message-token", "openhands.sdk.fakes")
    )
    different = error_origin_fields(
        _caught_error(second_site, "/private/workspace/input", "openhands.sdk.fakes")
    )

    assert first == repeated
    assert first.get("origin") == "openhands.sdk.fakes.first_site"
    assert first.get("grouping_key") != different.get("grouping_key")
    grouping_key = first.get("grouping_key")
    assert grouping_key is not None
    assert len(grouping_key) == 32
    assert error_origin_fields(_caught_error(first_site, "x", "external_tool")) == {}


def test_old_payloads_keep_optional_fields_unset_and_new_payloads_round_trip():
    fields = error_origin_fields(_caught_error(first_site, "x", "openhands.sdk.fakes"))
    original_events = [
        ConversationErrorEvent(source="environment", code="ValueError", detail="x"),
        AgentErrorEvent(tool_name="tool", tool_call_id="call", error="x"),
    ]
    for event in original_events:
        legacy = event.model_dump(mode="json")
        assert "origin" not in legacy
        assert "grouping_key" not in legacy
        restored = type(event).model_validate(legacy)
        assert restored.origin is None and restored.grouping_key is None

        current = type(event).model_validate({**legacy, **fields})
        reloaded = type(event).model_validate_json(current.model_dump_json())
        assert reloaded.origin == fields.get("origin")
        assert reloaded.grouping_key == fields.get("grouping_key")
        assert reloaded.classification == restored.classification
