"""SendMessageRequest, the payload a client posts to send a message.

Usage: send_message_request.py

Builds `SendMessageRequest` with and without `message_id` and
`sender_conversation_id`, dumps each as JSON, tries a `message_id` that is not
a UUID, and reads the field's description from the JSON schema. No
conversation, no model.
"""

import uuid

from pydantic import ValidationError
from sdk_verify import emit

from openhands.sdk.conversation.message_request import SendMessageRequest


chosen = uuid.uuid4()
plain = SendMessageRequest(content=[{"type": "text", "text": "hi"}])
with_id = SendMessageRequest.model_validate(
    {"content": [{"type": "text", "text": "hi"}], "message_id": str(chosen)}
)
try:
    SendMessageRequest.model_validate({"message_id": "not-a-uuid"})
    bad = None
except ValidationError as exc:
    bad = [".".join(str(p) for p in e["loc"]) + ": " + e["type"] for e in exc.errors()]
schema = SendMessageRequest.model_json_schema()
emit(
    {
        "plain_keys": sorted(plain.model_dump(mode="json")),
        "with_id_keys": sorted(with_id.model_dump(mode="json")),
        "with_id_value": with_id.model_dump(mode="json")["message_id"],
        "with_id_is_uuid": isinstance(with_id.message_id, uuid.UUID),
        "id_matches": with_id.message_id == chosen,
        "message_role": with_id.create_message().role,
        "bad_id": bad,
        "schema_has_message_id": "message_id" in schema["properties"],
        "schema_description_mentions_resend": "not saved again"
        in schema["properties"]["message_id"].get("description", ""),
    }
)
