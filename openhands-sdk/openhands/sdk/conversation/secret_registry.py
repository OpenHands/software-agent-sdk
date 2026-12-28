"""Secrets manager for handling sensitive data in conversations."""

import re
import time
from collections.abc import Callable, Collection, Mapping
from enum import Enum
from threading import RLock
from typing import Any, Final

from pydantic import BaseModel, Field, PrivateAttr, SecretStr

from openhands.sdk.logger import get_logger
from openhands.sdk.secret import SecretSource, SecretValue, StaticSecret
from openhands.sdk.utils.masking import (
    PreserveDataUrls,
    SkipSecretMasking,
    field_has_marker,
    field_is_literal,
)
from openhands.sdk.utils.models import OpenHandsModel


logger = get_logger(__name__)

# Back-off before retrying a failed source; a failed lookup masks nothing anyway.
FAILED_LOOKUP_RETRY_SECONDS: Final[float] = 60.0


def _mask_value(
    value: Any,
    mask: Callable[[str], str],
    *,
    skip_secret_masking: bool = False,
    preserve_data_urls: bool = False,
) -> Any:
    """Recursively mask strings, respecting opaque payload field metadata."""
    match value:
        case Enum():
            # A str-subclass enum is a str, but masking it would downgrade the
            # member to a plain str and break the field's serialization. Its
            # vocabulary is fixed, so it can never hold a secret anyway.
            return value
        case str():
            if skip_secret_masking:
                return value
            if preserve_data_urls and value.startswith("data:") and ";base64," in value:
                return value
            return mask(value)
        case BaseModel():
            return _mask_model(value, mask)
        case list():
            return [
                _mask_value(
                    item,
                    mask,
                    skip_secret_masking=skip_secret_masking,
                    preserve_data_urls=preserve_data_urls,
                )
                for item in value
            ]
        case tuple():
            items = [
                _mask_value(
                    item,
                    mask,
                    skip_secret_masking=skip_secret_masking,
                    preserve_data_urls=preserve_data_urls,
                )
                for item in value
            ]
            # Rebuild a NamedTuple through its own constructor; tuple(items)
            # would downgrade it the same way masking an Enum member does.
            return type(value)(*items) if hasattr(value, "_fields") else tuple(items)
        case set() | frozenset():
            return type(value)(
                _mask_value(
                    item,
                    mask,
                    skip_secret_masking=skip_secret_masking,
                    preserve_data_urls=preserve_data_urls,
                )
                for item in value
            )
        case dict():
            return {
                key: _mask_value(
                    item,
                    mask,
                    skip_secret_masking=skip_secret_masking,
                    preserve_data_urls=preserve_data_urls,
                )
                for key, item in value.items()
            }
        case _:
            return value


def _mask_model[ModelT: BaseModel](model: ModelT, mask: Callable[[str], str]) -> ModelT:
    """Rebuild ``model`` with every nested string masked.

    ``model_copy`` is used rather than a validate round-trip so private
    attributes survive and no field is re-coerced.
    """
    updates = {}
    for name, field in type(model).model_fields.items():
        updates[name] = _mask_value(
            getattr(model, name),
            mask,
            skip_secret_masking=(
                field_has_marker(field, SkipSecretMasking) or field_is_literal(field)
            ),
            preserve_data_urls=field_has_marker(field, PreserveDataUrls),
        )
    return model.model_copy(update=updates)


class StreamOutputMask:
    """Masks text that arrives in pieces.

    A per-chunk masker cannot see a secret split across chunk boundaries, so
    this holds back the shortest suffix that could still grow into one: the
    longest registered value minus one character.
    """

    def __init__(self, pattern: re.Pattern[str] | None, max_len: int) -> None:
        self._pattern = pattern
        self._max_len = max_len
        self._held = ""

    def feed(self, text: str) -> str:
        """Return the masked text that is safe to release now."""
        pattern = self._pattern
        if pattern is None:
            return text
        self._held += text
        return self._release(pattern, max(len(self._held) - self._max_len + 1, 0))

    def flush(self) -> str:
        """Return what is still held back; no more input is coming."""
        pattern = self._pattern
        if pattern is None:
            return ""
        return self._release(pattern, len(self._held))

    def _release(self, pattern: re.Pattern[str], cut: int) -> str:
        out: list[str] = []
        pos = 0
        end = cut
        for match in pattern.finditer(self._held):
            # A match starting before the cut is already maximal: the cut
            # leaves max_len-1 characters of lookahead behind it.
            if match.start() >= cut:
                break
            out.append(self._held[pos : match.start()])
            out.append("<secret-hidden>")
            pos = match.end()
            end = max(end, match.end())
        out.append(self._held[pos:end])
        self._held = self._held[end:]
        return "".join(out)


class SecretRegistry(OpenHandsModel):
    """Manages secrets and injects them into bash commands when needed.

    The secret registry stores a mapping of secret keys to SecretSources
    that retrieve the actual secret values. When a bash command is about to be
    executed, it scans the command for any secret keys and injects the corresponding
    environment variables.

    Secret sources will redact / encrypt their sensitive values as appropriate when
    serializing, depending on the content of the context. If a context is present
    and contains a 'cipher' object, this is used for encryption. If it contains a
    boolean 'expose_secrets' flag set to True, secrets are dunped in plain text.
    Otherwise secrets are redacted.

    Additionally, it tracks the latest exported values to enable consistent masking
    even when callable secrets fail on subsequent calls.
    """

    secret_sources: dict[str, SecretSource] = Field(default_factory=dict)
    _exported_values: dict[str, str] = PrivateAttr(default_factory=dict)
    # In-memory masking history (exported + rotated values); not persisted across
    # conversation save/resume.
    _masked_values: set[str] = PrivateAttr(default_factory=set)
    _exported_values_lock: RLock = PrivateAttr(default_factory=RLock)
    _failed_lookups: dict[str, float] = PrivateAttr(default_factory=dict)

    def track_exported_values(self, values: Mapping[str, str]) -> None:
        """Track values for output masking, retaining prior rotated values."""
        with self._exported_values_lock:
            for k, v in values.items():
                if not v:
                    continue
                prev = self._exported_values.get(k)
                if prev:
                    self._masked_values.add(prev)
                self._exported_values[k] = v
                self._masked_values.add(v)

    def get_masked_values(self) -> frozenset[str]:
        """Return all non-empty secret values currently tracked for output masking.

        Includes exported and rotated values tracked in memory for this registry
        instance; rotated history is not persisted across conversation save/resume.
        """
        with self._exported_values_lock:
            values = {v for v in self._masked_values if v}
            values.update(v for v in self._exported_values.values() if v)
            return frozenset(values)

    def track_masked_values(self, values: Collection[str]) -> None:
        """Record historical secret values that must remain masked in output."""
        with self._exported_values_lock:
            self._masked_values.update(v for v in values if v)

    def _record_resolved_value(
        self, name: str, source: SecretSource, value: str
    ) -> None:
        """Cache ``value`` under ``name`` only if ``source`` is still current,
        and always retain ``value`` in ``_masked_values``.
        """
        if not value:
            return
        with self._exported_values_lock:
            if self.secret_sources.get(name) == source:
                prev = self._exported_values.get(name)
                if prev:
                    self._masked_values.add(prev)
                self._exported_values[name] = value
            self._masked_values.add(value)

    def update_secrets(
        self,
        secrets: Mapping[str, SecretValue],
    ) -> None:
        """Add or update secrets in the manager.

        Args:
            secrets: Dictionary mapping secret keys to either string values
                    or callable functions that return string values
        """
        secret_sources = {name: _wrap_secret(value) for name, value in secrets.items()}
        with self._exported_values_lock:
            for name, new_source in secret_sources.items():
                if self.secret_sources.get(name) != new_source:
                    prev = self._exported_values.pop(name, None)
                    if prev:
                        self._masked_values.add(prev)
                    self._failed_lookups.pop(name, None)
            self.secret_sources.update(secret_sources)

    def find_secrets_in_text(self, text: str) -> set[str]:
        """Find all secret keys mentioned in the given text.

        Args:
            text: The text to search for secret keys

        Returns:
            Set of secret keys found in the text
        """
        found_keys = set()
        for key in self.secret_sources.keys():
            if key.lower() in text.lower():
                found_keys.add(key)
        return found_keys

    def get_secrets_as_env_vars(self, command: str) -> dict[str, str]:
        """Get secrets that should be exported as environment variables for a command.

        Args:
            command: The bash command to check for secret references

        Returns:
            Dictionary of environment variables to export (key -> value)
        """
        found_secrets = self.find_secrets_in_text(command)

        if not found_secrets:
            return {}

        logger.debug(f"Found secrets in command: {found_secrets}")

        env_vars = {}
        for key in found_secrets:
            try:
                with self._exported_values_lock:
                    source = self.secret_sources.get(key)
                if source is None:
                    continue
                value = source.get_value()
                if value:
                    env_vars[key] = value
                    self._record_resolved_value(key, source, value)
            except Exception as e:
                logger.error(f"Failed to retrieve secret for key '{key}': {e}")
                continue

        logger.debug(f"Prepared {len(env_vars)} secrets as environment variables")
        return env_vars

    def get_all_secrets_as_env_vars(
        self, exclude: Collection[str] | None = None
    ) -> dict[str, str]:
        """Resolve every registered secret to an env-var mapping.

        Unlike :meth:`get_secrets_as_env_vars`, which name-scans a single
        command and injects only the secrets it references, this resolves the
        whole registry. It is for opaque consumers (e.g. an ACP CLI subprocess)
        that cannot be name-scanned per command and must receive their
        credentials upfront. Resolved values are tracked for output masking, and
        lookup failures are skipped rather than raised.

        Note: this injects the *whole* registry; least-privilege scoping
        (provider creds + an explicit allowlist only) is deferred to #1039
        task 6.

        Args:
            exclude: Secret names to skip — e.g. keys a higher-precedence tier
                will set anyway, or file-content secrets materialised to disk
                (avoids a wasted, possibly remote, ``get_value()``).

        Returns:
            Dictionary of environment variables to export (key -> value),
            omitting empty values and excluded names.
        """
        skip = set(exclude or ())
        env_vars: dict[str, str] = {}
        for name in self.secret_sources:
            if name in skip:
                continue
            value = self.get_secret_value(name)
            if value:
                env_vars[name] = value
        return env_vars

    def resolve_uncached_values(self) -> None:
        """Resolve every source whose value is not cached yet, for masking.

        ``get_value()`` may do blocking network I/O, so a failed lookup backs off
        for ``FAILED_LOOKUP_RETRY_SECONDS`` instead of retrying on every output
        and every ACP chunk. Callers that hold the conversation's state lock can
        run this first with the lock released, so that masking under the lock
        finds every value cached and does no lookup there.
        """
        now = time.monotonic()
        with self._exported_values_lock:
            pending = [
                (key, source)
                for key, source in self.secret_sources.items()
                if key not in self._exported_values
                and not (
                    (failed_at := self._failed_lookups.get(key)) is not None
                    and now - failed_at < FAILED_LOOKUP_RETRY_SECONDS
                )
            ]
        for key, source in pending:
            if not self._resolve_source_value(key, source):
                with self._exported_values_lock:
                    if (
                        self.secret_sources.get(key) == source
                        and key not in self._exported_values
                    ):
                        self._failed_lookups[key] = now

    def mask_secrets_in_output(self, text: str) -> str:
        """Mask secret values in the given text.

        Masks the last resolved value of every registered secret, not only the
        exported ones: a value can reach the output without the command ever
        referencing its name (e.g. a token in a git remote URL). Cached values
        are not re-resolved, so a rotated secret masks its previous value.
        Every character inside an occurrence of a value is hidden, overlapping
        occurrences included.

        Args:
            text: The text to mask secrets in

        Returns:
            Text with secret values replaced by <secret-hidden>
        """
        if not text:
            return text

        self.resolve_uncached_values()

        return _mask_occurrences(text, self.get_masked_values())

    def compile_stream_mask(self) -> StreamOutputMask:
        """Return a streaming masker over the values resolved *so far*.

        For hot paths that cannot afford :meth:`mask_secrets_in_output`, which
        resolves uncached sources first — ``get_value()`` may block on network
        I/O, and on the sync agent path that runs under the state lock. Masks
        less in exchange: use it for progress, not for the durable record.
        """
        values = self.get_masked_values()
        if not values:
            return StreamOutputMask(None, 0)
        # Longest first so an overlapping shorter value cannot mask half of a
        # longer one and leave the rest in cleartext.
        pattern = re.compile(
            "|".join(re.escape(v) for v in sorted(values, key=len, reverse=True))
        )
        return StreamOutputMask(pattern, max(len(v) for v in values))

    def mask_secrets_in_model[ModelT: BaseModel](self, model: ModelT) -> ModelT:
        """Return ``model`` with secret values masked in every nested string.

        Masking one known text field is not enough for tool output:
        ``Observation.to_llm_content`` is overridable, and several tools build
        what the model sees out of their own fields rather than ``content``.
        Walking the whole model is what keeps tool #14 covered by default.
        """
        return _mask_model(model, self.mask_secrets_in_output)

    def get_secret_infos(self) -> list[dict[str, str | None]]:
        """Get secret information (name, description, scope) for prompt inclusion.

        Returns:
            List of dictionaries with 'name', 'description', 'scope', and
            'scope_description' keys. Returns an empty list if no secrets are
            registered. Values default to None when not available on a source.
        """
        if not self.secret_sources:
            return []
        secret_infos = []
        for name, source in self.secret_sources.items():
            description = source.description
            secret_infos.append(
                {
                    "name": name,
                    "description": description,
                    "scope": source.scope,
                    "scope_description": source.scope_description,
                }
            )
        return secret_infos

    def get_secret_value(self, name: str) -> str | None:
        """Look up a single secret value by name.

        This method retrieves the value of a specific secret. It's designed
        to be passed as a callback to functions that need secret lookup
        (e.g., expand_mcp_variables) without exposing all secrets at once.

        Retrieved values are tracked in _exported_values for consistent masking
        in command outputs.

        Args:
            name: The name of the secret to retrieve.

        Returns:
            The secret value if found and successfully retrieved, None otherwise.

        Note:
            Returns None for both missing secrets and retrieval failures.
            Retrieval errors (network, auth, etc.) are logged as warnings.
        """
        with self._exported_values_lock:
            source = self.secret_sources.get(name)
        if source is None:
            return None
        return self._resolve_source_value(name, source)

    def _resolve_source_value(self, name: str, source: SecretSource) -> str | None:
        """Resolve ``source`` for ``name``, recording its value only if ``source``
        is still current while always retaining it in ``_masked_values``.
        """
        try:
            value = source.get_value()
            if value:
                self._record_resolved_value(name, source, value)
            return value
        except (OSError, TimeoutError) as e:
            # Network/IO errors - likely transient, log and return None
            logger.warning(
                f"Transient error retrieving secret '{name}' "
                f"(may retry later): {type(e).__name__}: {e}"
            )
            return None
        except (ValueError, KeyError, TypeError) as e:
            # Configuration/data errors - likely permanent
            logger.warning(
                f"Configuration error for secret '{name}': {type(e).__name__}: {e}"
            )
            return None
        except Exception as e:
            # Unexpected errors - log with full details for debugging
            logger.warning(
                f"Unexpected error retrieving secret '{name}': {type(e).__name__}: {e}"
            )
            return None


def _mask_occurrences(text: str, values: Collection[str]) -> str:
    """Hide every character of ``text`` inside an occurrence of any of ``values``.

    Replacing one value at a time cannot do this: a replacement can consume
    characters that another occurrence needs (``ab`` and ``bc`` in ``abc``, or
    ``00`` in ``000``), which leaves the rest of that occurrence in cleartext.
    So find every occurrence first, overlapping ones included, and hide each
    run of overlapping occurrences as one ``<secret-hidden>``.
    """
    spans: list[tuple[int, int]] = []
    for value in values:
        start = text.find(value)
        while start != -1:
            spans.append((start, start + len(value)))
            start = text.find(value, start + 1)
    if not spans:
        return text
    spans.sort()

    out: list[str] = []
    kept = 0
    run_start, run_end = spans[0]
    for start, end in spans[1:]:
        if start < run_end:
            run_end = max(run_end, end)
            continue
        out.append(text[kept:run_start])
        out.append("<secret-hidden>")
        kept = run_end
        run_start, run_end = start, end
    out.append(text[kept:run_start])
    out.append("<secret-hidden>")
    out.append(text[run_end:])
    return "".join(out)


def _wrap_secret(value: SecretValue) -> SecretSource:
    """Convert the value given to a secret source"""
    if isinstance(value, SecretSource):
        return value
    if isinstance(value, str):
        return StaticSecret(value=SecretStr(value))
    raise ValueError("Invalid SecretValue")
