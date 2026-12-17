"""Custom title prompts: what `generate_title_from_message(..., prompt=...)`
sends to the title model when the first user message itself contains the
placeholder text `{max_length}` or `{conversation_content}`.

A real `LLM` talks to the local `S02/fake_provider.py`, which answers every
request with a title and records the request body; the program reports the
user prompt each template produced. No key is needed.

Usage: title_prompt.py
"""

from pydantic import SecretStr
from S02.fake_provider import FakeProvider
from sdk_verify import emit

from openhands.sdk import LLM
from openhands.sdk.conversation.title_utils import generate_title_from_message


MESSAGE = "Explain f'limit={max_length}' and {conversation_content}."
TEMPLATES = {
    "default": None,
    "no_content_placeholder": "Write a title under {max_length} characters.",
    "content_only": "Title: {conversation_content}",
    "both": "Limit {max_length}: {conversation_content}",
}


def user_prompt(body: dict) -> str:
    message = next(m for m in body["messages"] if m["role"] == "user")
    content = message["content"]
    return content if isinstance(content, str) else content[0]["text"]


out: dict = {"message": MESSAGE}
with FakeProvider([{"text": "QA title"}] * len(TEMPLATES)) as server:
    llm = LLM(
        model="openai/gpt-4o-mini",
        base_url=server.url,
        api_key=SecretStr("local-test-key"),
        num_retries=0,
        usage_id="titler",
    )
    for name, template in TEMPLATES.items():
        title = generate_title_from_message(MESSAGE, llm, 50, prompt=template)
        sent = user_prompt(server.requests[-1]["body"])
        out[name] = {
            "title": title,
            "sent": sent,
            "message_kept": MESSAGE in sent,
        }
emit(out)
