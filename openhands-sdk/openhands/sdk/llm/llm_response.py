"""LLMResponse type for LLM completion responses.

This module provides the LLMResponse type that wraps LLM completion responses
with OpenHands-native types, eliminating the need for consumers to work directly
with LiteLLM types.
"""

import warnings
from typing import ClassVar

from litellm import ResponsesAPIResponse
from litellm.types.utils import ModelResponse
from pydantic import BaseModel, ConfigDict

from openhands.sdk.llm.message import Message
from openhands.sdk.llm.utils.metrics import MetricsSnapshot
from openhands.sdk.llm.utils.provider_usage import ProviderUsage


# Suppress Pydantic serializer warnings from litellm
# These warnings occur when Pydantic serializes litellm's ModelResponse objects
# that have mismatched field counts, which is expected behavior in litellm
warnings.filterwarnings("ignore", message="Pydantic serializer warnings")


__all__ = ["LLMResponse"]


class LLMResponse(BaseModel):
    """Result of an LLM completion request.

    This type provides a clean interface for LLM completion results, exposing
    only OpenHands-native types to consumers while preserving access to the
    raw LiteLLM response for internal use.

    Attributes:
        message: The completion message converted to OpenHands Message type
        metrics: Snapshot of metrics from the completion request
        attempt_id: SDK-generated ID shared by this attempt, its token usage and
            the events it produced. Use it when a provider reuses response IDs.
        provider_usage: Observed counters and provider labels, when available.
            Missing counters are unknown. SDK totals can include estimates.
        raw_response: The original LiteLLM response (ModelResponse or
            ResponsesAPIResponse) for internal use
    """

    message: Message
    metrics: MetricsSnapshot
    raw_response: ModelResponse | ResponsesAPIResponse
    attempt_id: str | None = None
    provider_usage: ProviderUsage | None = None

    model_config: ClassVar[ConfigDict] = ConfigDict(arbitrary_types_allowed=True)

    @property
    def continues_turn(self) -> bool:
        """Whether the provider explicitly marked this reply nonfinal."""
        return (self.raw_response.model_extra or {}).get("end_turn") is False

    @property
    def id(self) -> str:
        """Get the response ID from the underlying LLM response.

        This property provides a clean interface to access the response ID,
        supporting both completion mode (ModelResponse) and response API modes
        (ResponsesAPIResponse).

        Returns:
            The response ID from the LLM response
        """
        return self.raw_response.id
