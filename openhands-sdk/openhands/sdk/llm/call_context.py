"""Conversation-owned context applied to LLM calls at execution time."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from functools import lru_cache
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from openhands.sdk.logger import get_logger


if TYPE_CHECKING:
    from openhands.sdk.llm.fallback_strategy import FallbackSessionState
    from openhands.sdk.llm.llm_profile_store import LLMProfileStore
    from openhands.sdk.llm.llm_session import LLMSession
    from openhands.sdk.llm.utils.litellm_provider import LLMProvider
    from openhands.sdk.utils.cipher import Cipher


logger = get_logger(__name__)
_TAG_KEY = re.compile(r"[a-z0-9]{1,64}")
_TAG_VALUE = re.compile(r"[!-~](?:[ -~]{0,254}[!-~])?")


@dataclass(frozen=True)
class LLMCallContext:
    """Immutable runtime values that follow LLM calls for one conversation.

    The context belongs to the conversation, not to an :class:`LLM`. Explicitly
    passing it to an LLM call remains the preferred path. A scoped current value
    covers internal components whose public interfaces do not yet accept a
    context, such as condensers.
    """

    prompt_cache_key: str | None = None
    session_id: str | None = None
    # The conversation's LLM sessions by role (``usage_id``). A call records its
    # usage in the session of the calling LLM's role, when the conversation has
    # one. It is a live view owned by the conversation's ``LLMRegistry``, so it
    # takes no part in equality or hashing.
    sessions: Mapping[str, LLMSession] | None = field(
        default=None, compare=False, repr=False
    )
    # The conversation's cipher. A fallback strategy decrypts the profiles it
    # loads with it, so the cipher follows the call instead of living on an
    # ``LLM`` that several conversations may share.
    cipher: Cipher | None = field(default=None, compare=False, repr=False)
    # The conversation's profile store, so a fallback chain configured by
    # profile name resolves in the same store as the primary profile.
    profile_store: LLMProfileStore | None = field(
        default=None, compare=False, repr=False
    )
    # Callback that records SDK-originated observability events (such as LLM
    # fallback attempts) in the owning conversation's event stream.
    event_callback: Callable[[Any], None] | None = field(
        default=None, compare=False, repr=False
    )
    # Conversation-owned sticky fallback pins, shared across LLM calls in this
    # conversation so a successful fallback remains active for the session.
    fallback_state: FallbackSessionState | None = field(
        default=None, compare=False, repr=False
    )

    root_session_id: str | None = None
    tags: tuple[tuple[str, str], ...] = field(default=(), repr=False)

    def for_conversation(
        self,
        conversation_id: str,
        *,
        prompt_cache_key: str | None = None,
        sessions: Mapping[str, LLMSession] | None = None,
        cipher: Cipher | None = None,
    ) -> LLMCallContext:
        """Derive context for a conversation while preserving inheritable fields.

        Conversation identity is always replaced, and so are the sessions: a
        child conversation never records into its parent's. A conversation
        given no ``cipher`` keeps its parent's, so a sub-agent reads the same
        encrypted profiles. Any additional fields added to this dataclass are
        inherited automatically unless this method explicitly gives them
        conversation-local semantics.
        """
        return replace(
            self,
            prompt_cache_key=prompt_cache_key or conversation_id,
            session_id=conversation_id,
            root_session_id=self.root_session_id or conversation_id,
            sessions=sessions,
            cipher=cipher if cipher is not None else self.cipher,
            profile_store=self.profile_store,
            event_callback=None,
            fallback_state=None,
        )


_CURRENT_LLM_CALL_CONTEXT: ContextVar[LLMCallContext | None] = ContextVar(
    "openhands_llm_call_context",
    default=None,
)


@contextmanager
def llm_call_context_scope(context: LLMCallContext) -> Iterator[None]:
    """Make ``context`` available to LLM calls within this execution scope."""
    token = _CURRENT_LLM_CALL_CONTEXT.set(context)
    try:
        yield
    finally:
        _CURRENT_LLM_CALL_CONTEXT.reset(token)


def resolve_llm_call_context(
    explicit: LLMCallContext | None,
) -> LLMCallContext:
    """Resolve context using explicit, scoped, then empty precedence."""
    return explicit or _CURRENT_LLM_CALL_CONTEXT.get() or LLMCallContext()


def apply_llm_call_context(
    options: MutableMapping[str, Any],
    context: LLMCallContext,
    *,
    supports_prompt_cache_key: bool = False,
    openrouter: bool = False,
    codex_subscription: bool = False,
    gateway_provider: LLMProvider | None = None,
) -> None:
    """Apply SDK-owned call context to provider request options in one place.

    ``prompt_cache_key`` is only sent to providers that accept it as an OpenAI
    param (OpenAI Responses/Chat). Anthropic and Gemini reject it with a 400
    ``UnsupportedParamsError`` when litellm validates non-default params.

    ``openrouter`` selects OpenRouter's own affinity parameter: OpenRouter keys
    sticky routing off ``session_id``, so later turns of a conversation return
    to the endpoint holding the warm prompt cache. Without it OpenRouter derives
    the routing key by hashing the opening messages, which agent conversations
    rewrite as they compact, so affinity is lost mid-run.

    ``codex_subscription`` sends the ``session-id`` and ``thread-id`` headers the
    Codex CLI sends. The ChatGPT Codex backend needs them to hold a conversation
    on one cache: with ``prompt_cache_key`` alone most calls start cold.
    """
    if context.prompt_cache_key and supports_prompt_cache_key:
        options["prompt_cache_key"] = context.prompt_cache_key
    if context.session_id:
        existing = options.get("extra_headers") or {}
        options["extra_headers"] = {
            **existing,
            "x-litellm-session-id": context.session_id,
        }
        if codex_subscription:
            options["extra_headers"]["session-id"] = context.session_id
            options["extra_headers"]["thread-id"] = context.session_id
        if openrouter:
            # Merge rather than replace: extra_body may already carry caller
            # routing (e.g. provider.only) that must survive. An explicit
            # session_id from the caller wins over the conversation id.
            extra_body = dict(options.get("extra_body") or {})
            extra_body.setdefault("session_id", context.session_id)
            options["extra_body"] = extra_body

    if attribution := _gateway_attribution_headers(options, context, gateway_provider):
        existing = options.get("extra_headers") or {}
        options["extra_headers"] = {
            **{
                key: value
                for key, value in existing.items()
                if key.lower() != "x-openhands-root-session-id"
                and not key.lower().startswith("x-openhands-tag-")
            },
            **attribution,
        }


def _gateway_base_url(value: str) -> tuple[str, str, int, str]:
    url = urlsplit(value)
    if (
        url.scheme not in {"http", "https"}
        or not url.hostname
        or url.username is not None
        or url.query
        or url.fragment
    ):
        raise ValueError("Expected an HTTP(S) gateway base URL")
    port = url.port
    if port is None:
        port = 443 if url.scheme == "https" else 80
    return url.scheme, url.hostname, port, url.path.rstrip("/")


@lru_cache(maxsize=1)
def _gateway_attribution_routes(
    setting: str,
) -> dict[tuple[str, str, int, str], frozenset[str]]:
    """Parse deployment-owned endpoint and tag allowlists without logging values.

    Configure the final trusted API base. This gate checks the selected route
    before transport. The gateway must keep attribution within its boundary,
    including avoiding redirects to destinations outside that boundary.
    """
    try:
        routes = json.loads(setting)
        if not isinstance(routes, dict):
            raise ValueError("Expected an object")
        result = {}
        for url, keys in routes.items():
            if not isinstance(keys, list) or not all(
                isinstance(key, str) and _TAG_KEY.fullmatch(key) for key in keys
            ):
                raise ValueError("Expected a list of lowercase alphanumeric tag keys")
            base = _gateway_base_url(url)
            if base in result:
                raise ValueError("Duplicate gateway base URL")
            result[base] = frozenset(keys)
        return result
    except ValueError:
        logger.warning("Ignoring invalid OH_LLM_GATEWAY_ATTRIBUTION configuration")
        return {}


def _gateway_attribution_headers(
    options: Mapping[str, Any],
    context: LLMCallContext,
    provider: LLMProvider | None,
) -> dict[str, str]:
    if (
        not context.root_session_id
        or not _TAG_VALUE.fullmatch(context.root_session_id)
        or provider is None
        or provider.name not in {"anthropic", "openai", "openai_like", "litellm_proxy"}
        or not provider.api_base
        or options.keys()
        & {
            "api_base",
            "base_url",
            "custom_llm_provider",
            "model",
            "fallbacks",
            "context_window_fallback_dict",
        }
    ):
        return {}
    setting = os.getenv("OH_LLM_GATEWAY_ATTRIBUTION")
    if not setting:
        return {}
    try:
        base = _gateway_base_url(provider.api_base)
    except ValueError:
        return {}
    keys = _gateway_attribution_routes(setting).get(base)
    if keys is None:
        return {}
    return {
        "x-openhands-root-session-id": context.root_session_id,
        **{
            f"x-openhands-tag-{key}": value
            for key, value in context.tags
            if key in keys and _TAG_VALUE.fullmatch(value)
        },
    }
