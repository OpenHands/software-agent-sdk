"""Origin-bound metadata for replaying a Chat Completions assistant turn."""

import hashlib
import json
from collections.abc import Sequence

from litellm.types.utils import (
    Delta,
    Message as ProviderMessage,
    ModelResponseStream,
    StreamingChoices,
)
from pydantic import BaseModel, Field


type ReplayValue = (
    str | int | float | bool | None | list[ReplayValue] | dict[str, ReplayValue]
)


class ChatReplay(BaseModel):
    # Fingerprint instead of a stored base URL (it can contain credentials).
    route: str
    reasoning_details: list[dict[str, ReplayValue]] = Field(
        default_factory=list, repr=False
    )


def chat_route(provider: str | None, model: str, base_url: str | None) -> str:
    identity = json.dumps(["chat", provider, model, (base_url or "").rstrip("/")])
    return hashlib.sha256(identity.encode()).hexdigest()


def read_details(message: ProviderMessage | Delta) -> list[dict] | None:
    # LiteLLM wraps non-streaming extras but leaves them on streaming deltas.
    for fields in (message.model_extra, message.provider_specific_fields):
        raw = (fields or {}).get("reasoning_details")
        if (
            isinstance(raw, list)
            and raw
            and all(isinstance(block, dict) for block in raw)
        ):
            return raw
    return None


def merge_reasoning_details(chunks: Sequence[ModelResponseStream]) -> list[dict] | None:
    """OpenRouter streams text/data/summary fragments by block index, not by turn."""
    blocks: dict[int, dict] = {}
    for chunk in chunks:
        for choice in chunk.choices:
            if not isinstance(choice, StreamingChoices) or choice.index != 0:
                continue
            details = read_details(choice.delta)
            if not details:
                continue
            for position, detail in enumerate(details):
                index = detail.get("index", position)
                if type(index) is not int or index < 0:
                    return None
                block = blocks.setdefault(index, {})
                for key, value in detail.items():
                    if key in ("text", "data", "summary", "signature") and isinstance(
                        value, str
                    ):
                        previous = block.get(key, "")
                        if not isinstance(previous, str):
                            return None
                        block[key] = previous + value
                    elif value is not None:
                        block[key] = value
    return [blocks[i] for i in sorted(blocks)] or None
