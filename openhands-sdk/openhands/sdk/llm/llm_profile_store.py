# Required: ``LLMProfileStore.list()`` shadows the builtin in the class body,
# so annotations like ``list[dict[str, Any]]`` would fail without deferral.
from __future__ import annotations

import copy
import json
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Protocol, runtime_checkable

from filelock import FileLock, Timeout

from openhands.sdk.errors import Invalid, LockTimeout, Unprocessable
from openhands.sdk.llm.utils.openhands_provider import (
    canonicalize_openhands_llm_payload,
)
from openhands.sdk.logger import get_logger
from openhands.sdk.utils.cipher import FERNET_TOKEN_PREFIX
from openhands.sdk.utils.deprecation import warn_deprecated
from openhands.sdk.utils.path import get_user_persistence_dir
from openhands.sdk.utils.pydantic_secrets import (
    REDACTED_SECRET_VALUE,
    SecretDecryptionError,
    cipher_context,
    client_context,
)


if TYPE_CHECKING:
    from openhands.sdk.llm.llm import LLM
    from openhands.sdk.llm.provider_connection_store import ProviderConnectionStore
    from openhands.sdk.utils.cipher import Cipher

_DEFAULT_PROFILE_DIR: Final[Path] = get_user_persistence_dir() / "profiles"
_LOCK_TIMEOUT_SECONDS: Final[float] = 30.0

# Profile names: 1-64 chars, must start with alphanumeric, then alphanumerics
# or '.', '_', '-'. Blocks empty names, path separators, leading dots
# (hidden files / path traversal), and shell-special characters.
PROFILE_NAME_PATTERN: Final[str] = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
PROFILE_NAME_REGEX: Final[re.Pattern[str]] = re.compile(PROFILE_NAME_PATTERN)


def canonical_profile_name(name: str) -> str:
    """Return the store key ``name`` addresses: ``foo.json`` is profile ``foo``."""
    return name.removesuffix(".json")


logger = get_logger(__name__)


class ProfileLimitExceeded(Exception):
    """Raised when saving would exceed the configured profile limit."""


def _api_key_present(llm: LLM) -> bool:
    """True when ``llm`` carries a non-empty, non-redacted API key."""
    from pydantic import SecretStr

    api_key = llm.api_key
    if api_key is None:
        return False
    value = api_key.get_secret_value() if isinstance(api_key, SecretStr) else api_key
    return bool(value.strip()) and value != REDACTED_SECRET_VALUE


def _raise_if_undecryptable(profile_path: Path, cipher: Cipher) -> None:
    """Refuse to overwrite a profile holding secrets ``cipher`` cannot decrypt.

    After a key change the stored token is still recoverable with the original
    key; overwriting the file would replace it with whatever the caller loaded
    under the new key (``null``). An unreadable file is left to ``save``.
    """
    try:
        data = json.loads(profile_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return
    if not isinstance(data, dict):
        return
    for value in data.values():
        if (
            isinstance(value, str)
            and value.startswith(FERNET_TOKEN_PREFIX)
            and cipher.try_decrypt_str(value) is None
        ):
            raise SecretDecryptionError(
                f"Profile `{profile_path.stem}` holds a secret that cannot be "
                "decrypted with any configured key. Restore the key it was "
                "saved under as OH_SECRET_KEY, add it to OH_PREVIOUS_SECRET_KEYS, "
                "or delete the profile."
            )


@runtime_checkable
class LLMProfileLoader(Protocol):
    """Minimal load-only contract consumed by ``openhands.sdk.launch.resolve``.

    The resolver reads an LLM profile by name via ``load`` only, so an alternate
    backend — e.g. a cloud adapter over the ``org.llm_profiles`` column — need
    implement just this, not the full file-backed :class:`LLMProfileStore`.
    Decrypting stored secrets is the loader's job: a file-backed store is bound
    to its cipher at construction, so ``load`` takes no cipher.
    """

    def load(self, name: str) -> LLM: ...


@runtime_checkable
class LLMProfileMutator(Protocol):
    """Delete/rename contract used by the cross-store FK helpers.

    ``profile_refs.delete_llm_profile`` / ``rename_llm_profile`` touch the LLM
    store only through ``delete`` / ``rename``, so a cloud adapter over
    ``org.llm_profiles`` can drive the same guarded FK lifecycle without being a
    full :class:`LLMProfileStore`.
    """

    def delete(self, name: str) -> None: ...

    def rename(self, old_name: str, new_name: str) -> None: ...


class LLMProfileStore:
    """Standalone utility for persisting LLM configurations."""

    def __init__(
        self,
        base_dir: Path | str | None = None,
        *,
        provider_store: ProviderConnectionStore | None = None,
        cipher: Cipher | None = None,
    ) -> None:
        """Initialize the profile store.

        Args:
            base_dir: Path to the directory where the profiles are stored.
                If `None` is provided, the default directory is used, i.e.,
                `~/.openhands/profiles`.
            provider_store: Store of shared provider connections used to
                resolve a profile's ``provider_connection_id`` at load time.
                When `None` (the default), a :class:`ProviderConnectionStore`
                is created in a ``provider-connections`` directory *sibling to*
                ``base_dir`` so that every ``LLMProfileStore`` — including
                custom-directory and bare standalone SDK instances — resolves
                connections from the same location it reads profiles from. Pass
                an explicit store to use an unrelated directory (e.g. the
                agent-server's config-scoped directory) or a test double.
            cipher: Cipher for secrets stored at rest. ``load`` decrypts with
                it and ``save(include_secrets=True)`` encrypts with it. Every
                read and write of this store uses the same cipher, so no call
                site can drop it. ``None`` stores secrets in plain text.
        """
        self._cipher = cipher
        self.base_dir = Path(base_dir) if base_dir is not None else _DEFAULT_PROFILE_DIR
        # ensure directory existence
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._file_lock = FileLock(self.base_dir / ".profiles.lock")
        if provider_store is None:
            from openhands.sdk.llm.provider_connection_store import (
                ProviderConnectionStore,
            )

            # Derive the connections directory from base_dir rather than $HOME,
            # so a custom-directory profile store reads its linked credentials
            # from the same location it reads profiles from. For the default
            # ~/.openhands/profiles this resolves to ~/.openhands/provider-
            # connections, matching ProviderConnectionStore's own default.
            self._provider_store: ProviderConnectionStore | None = (
                ProviderConnectionStore(
                    base_dir=self.base_dir.parent / "provider-connections"
                )
            )
        else:
            self._provider_store = provider_store

    def with_cipher(self, cipher: Cipher | None) -> LLMProfileStore:
        """Return this store bound to ``cipher``.

        The returned store shares the directory, file lock and provider
        connection store, so it is cheap to make per request.
        """
        if cipher is self._cipher:
            return self
        bound = copy.copy(self)
        bound._cipher = cipher
        return bound

    def _call_cipher(self, method: str, cipher: Cipher | None) -> Cipher | None:
        """The cipher a call uses: the deprecated per-call one, else the store's."""
        if cipher is None:
            return self._cipher
        warn_deprecated(
            f"LLMProfileStore.{method}(cipher=...)",
            deprecated_in="1.65.0",
            removed_in="1.70.0",
            details="Bind the cipher once with LLMProfileStore(cipher=...) "
            "or LLMProfileStore.with_cipher(cipher).",
            stacklevel=4,
        )
        return cipher

    @contextmanager
    def _acquire_lock(self, timeout: float = _LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
        """Acquire file lock for safe concurrent access.

        Args:
            timeout: Maximum time to wait for lock acquisition in seconds.

        Raises:
            TimeoutError: If the lock cannot be acquired within the timeout.
        """
        try:
            with self._file_lock.acquire(timeout=timeout):
                yield
        except Timeout:
            logger.error(f"[Profile Store] Failed to acquire lock within {timeout}s")
            raise LockTimeout(
                "Profile store is busy. Please retry.",
                message=f"Profile store lock acquisition timed out after {timeout}s",
            )

    def list(self) -> list[str]:
        """Returns a list of all profiles stored.

        Returns:
            List of profile filenames (e.g., ["default.json", "gpt4.json"]).
        """
        with self._acquire_lock():
            return [p.name for p in self.base_dir.glob("*.json")]

    def _get_profile_path(self, name: str) -> Path:
        """Get the full path for a profile name.

        Args:
            name: Profile name (must match ``PROFILE_NAME_PATTERN``).

        Raises:
            ValueError: If name does not match the allowed pattern.
        """
        clean_name = canonical_profile_name(name)
        if not PROFILE_NAME_REGEX.match(clean_name):
            raise Invalid(
                f"Invalid profile name: {name!r}. "
                "Profile names must be 1-64 characters, start with a letter "
                "or digit, and contain only letters, digits, '.', '_', or '-'."
            )
        return self.base_dir / f"{clean_name}.json"

    def save(
        self,
        name: str,
        llm: LLM,
        include_secrets: bool = False,
        *,
        cipher: Cipher | None = None,
        max_profiles: int | None = None,
    ) -> None:
        """Save a profile to the profile directory.

        Overwrites an existing profile of the same name. When ``max_profiles``
        is set, raises ``ProfileLimitExceeded`` if creating a *new* profile
        would exceed the limit. The check happens under the same lock as the
        save, so it is race-free against other ``save`` calls in this process.

        Args:
            name: Name of the profile to save.
            llm: LLM instance to save
            include_secrets: Whether to include the profile secrets. Defaults to False.
            cipher: Deprecated; bind the cipher on the store instead. When
                given, it overrides the store's cipher for this call.
            max_profiles: Optional cap on the number of profiles.

        Raises:
            ProfileLimitExceeded: If ``max_profiles`` would be exceeded.
            SecretDecryptionError: If the store has a cipher and the existing
                profile holds a secret it cannot decrypt (a key change), so
                overwriting it would lose that secret.
            Unprocessable: If ``llm`` is a subscription LLM whose model is not
                an OpenAI model ID, which ``load`` would refuse.
            TimeoutError: If the lock cannot be acquired.
        """
        if llm.auth_type == "subscription":
            from openhands.sdk.llm.auth.openai import (
                normalize_openai_subscription_model,
            )

            try:
                normalize_openai_subscription_model(llm.model)
            except ValueError as e:
                raise Unprocessable(f"Cannot save profile `{name}`: {e}") from e

        cipher = self._call_cipher("save", cipher)
        profile_path = self._get_profile_path(name)

        with self._acquire_lock():
            if max_profiles is not None and not profile_path.exists():
                # Only count files visible via list_summaries (valid names),
                # so stray invalid files don't consume slots.
                count = sum(
                    1
                    for p in self.base_dir.glob("*.json")
                    if PROFILE_NAME_REGEX.match(p.stem)
                )
                if count >= max_profiles:
                    raise ProfileLimitExceeded(
                        f"Profile limit reached ({max_profiles})."
                    )

            if profile_path.exists():
                if cipher is not None:
                    _raise_if_undecryptable(profile_path, cipher)
                logger.info(
                    f"[Profile Store] Profile `{name}` already exists. Overwriting."
                )

            # Rule 5c: a profile that references a provider connection owns no
            # inline credentials — the connection is the single source of truth,
            # so clear any api_key / base_url before persisting to avoid a stale
            # copy that could later disagree with the connection.
            if llm.provider_connection_id:
                llm = llm.model_copy(update={"api_key": None, "base_url": None})

            if not include_secrets:
                context = client_context("redact")
            elif cipher:
                context = cipher_context(cipher)
            else:
                context = client_context("plaintext")

            profile_json = json.dumps(llm.to_persisted(context=context), indent=2)
            with tempfile.NamedTemporaryFile(
                mode="w", dir=self.base_dir, suffix=".tmp", delete=False
            ) as tmp:
                tmp.write(profile_json)
                tmp_path = Path(tmp.name)

            try:
                Path.replace(tmp_path, profile_path)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise
            logger.info(f"[Profile Store] Saved profile `{name}` at {profile_path}")

    def load(
        self,
        name: str,
        *,
        cipher: Cipher | None = None,
        resolve_provider: bool = True,
        strict: bool = False,
    ) -> LLM:
        """Load an LLM instance from the given profile name.

        Args:
            name: Name of the profile to load.
            cipher: Deprecated; bind the cipher on the store instead. When
                given, it overrides the store's cipher for this call.
            resolve_provider: When True (default) and the profile references a
                provider connection, its shared ``api_key`` / ``base_url`` are
                applied to the returned LLM (read-at-use). Set False to inspect
                the profile as stored without touching the provider store — used
                by display paths so a dangling reference never fails a read.
            strict: A secret the cipher cannot decrypt loads as ``None`` by
                default. With ``strict=True`` (paths that write the loaded LLM
                elsewhere) the load raises ``SecretDecryptionError`` instead.

        Returns:
            An LLM instance constructed from the profile configuration, with
            provider-connection credentials applied when ``resolve_provider``.

        Raises:
            FileNotFoundError: If the profile name does not exist.
            ValueError: If the profile file is corrupted or invalid.
            SecretDecryptionError: With ``strict``, if a stored secret cannot
                be decrypted with the cipher.
            ProviderConnectionNotFound: If the profile references a provider
                connection that no longer exists and carries no inline key.
            TimeoutError: If the lock cannot be acquired.
        """
        cipher = self._call_cipher("load", cipher)
        profile_path = self._get_profile_path(name)

        with self._acquire_lock():
            if not profile_path.exists():
                existing = [p.name for p in self.base_dir.glob("*.json")]
                raise FileNotFoundError(
                    f"Profile `{name}` not found. "
                    f"Available profiles: {', '.join(existing) or 'none'}"
                )

            try:
                from openhands.sdk.llm.llm import LLM

                context = cipher_context(cipher, strict=strict)

                llm_instance = LLM.load_from_json(str(profile_path), context=context)
            except SecretDecryptionError:
                raise
            except Exception as e:
                # Re-raise as ValueError for clearer error handling
                raise Invalid(f"Failed to load profile `{name}`: {e}") from e

            logger.info(f"[Profile Store] Loaded profile `{name}` from {profile_path}")

        if resolve_provider:
            llm_instance = self._resolve_provider_connection(
                name, llm_instance, cipher=cipher
            )
        return llm_instance

    def resolve_provider_connection(
        self, llm: LLM, *, cipher: Cipher | None = None
    ) -> LLM:
        """Apply a referenced provider connection's credentials to ``llm``.

        Shared entry point for the read-at-use resolution that :meth:`load`
        applies at profile-load time. Callers that install a caller-supplied
        LLM (e.g. the ``/switch_llm`` endpoint, which receives a profile config
        forwarded by the frontend) use this so a profile linked to a provider
        connection runs with the connection's ``api_key`` / ``base_url`` instead
        of a keyless config. ``profile_name`` is unknown here, so error messages
        reference the connection id directly. The connection's key is
        decrypted with the store's cipher; a per-call ``cipher`` is deprecated.

        See :meth:`_resolve_provider_connection` for the resolution rules.
        """
        cipher = self._call_cipher("resolve_provider_connection", cipher)
        return self._resolve_provider_connection(None, llm, cipher=cipher)

    def _resolve_provider_connection(
        self, profile_name: str | None, llm: LLM, *, cipher: Cipher | None
    ) -> LLM:
        """Apply a referenced provider connection's credentials to ``llm``.

        Rules:
        - no ``provider_connection_id`` -> unchanged (byte-identical old path).
        - no provider store configured -> unchanged (inert field).
        - connection found -> its ``api_key`` / ``base_url`` win (``base_url``
          is applied as-is, including ``None``).
        - connection missing -> raise :class:`ProviderConnectionNotFound`.

        The inline-key fallback below is not a recovery path for the usual
        "linked profile, connection later deleted" case: :meth:`save` strips
        inline creds from any linked profile, so on disk there is no inline key
        to fall back to and this raises. It only applies to an LLM whose
        ``provider_connection_id`` was set without going through :meth:`save`
        (e.g. constructed in memory).
        """
        connection_id = llm.provider_connection_id
        if not connection_id or self._provider_store is None:
            return llm

        from openhands.sdk.llm.provider_connection_store import (
            ProviderConnectionNotFound,
        )

        connection = self._provider_store.get(connection_id, cipher=cipher)
        if connection is None:
            if _api_key_present(llm):
                logger.warning(
                    "[Profile Store] Profile %r references missing provider "
                    "connection %r; falling back to the profile's inline key.",
                    profile_name,
                    connection_id,
                )
                return llm
            owner = (
                f"Profile {profile_name!r}"
                if profile_name is not None
                else "LLM config"
            )
            raise ProviderConnectionNotFound(
                f"{owner} references provider connection "
                f"{connection_id!r}, which does not exist. Update the profile or "
                "recreate the connection."
            )

        updates: dict[str, Any] = {"base_url": connection.base_url}
        api_key = connection.api_key_value()
        if api_key is not None:
            from pydantic import SecretStr

            updates["api_key"] = SecretStr(api_key)
        return llm.model_copy(update=updates)

    def delete(self, name: str) -> None:
        """Delete an existing profile.

        If the profile is not present in the profile directory, it does nothing.

        Args:
            name: Name of the profile to delete.

        Raises:
            TimeoutError: If the lock cannot be acquired.
        """
        profile_path = self._get_profile_path(name)

        with self._acquire_lock():
            if not profile_path.exists():
                logger.info(f"[Profile Store] Profile `{name}` not found. Skipping.")
                return

            profile_path.unlink()
            logger.info(f"[Profile Store] Deleted profile `{name}`")

    def rename(self, old_name: str, new_name: str) -> None:
        """Atomically rename a profile.

        Raises FileNotFoundError if ``old_name`` is missing, FileExistsError
        if ``new_name`` is taken. When the names resolve to the same path,
        the call is a no-op but still verifies the profile exists.
        """
        old_path = self._get_profile_path(old_name)
        new_path = self._get_profile_path(new_name)

        with self._acquire_lock():
            if not old_path.exists():
                raise FileNotFoundError(f"Profile `{old_name}` not found")
            if old_path == new_path:
                return
            if new_path.exists():
                raise FileExistsError(f"Profile `{new_name}` already exists")
            old_path.rename(new_path)
            logger.info(f"[Profile Store] Renamed profile `{old_name}` to `{new_name}`")

    def list_summaries(self) -> list[dict[str, Any]]:
        """List profile metadata without instantiating LLM objects.

        Reads JSON directly to avoid ``LLM._set_env_side_effects`` mutating
        ``os.environ``. Files with invalid names, corrupted JSON, or non-dict
        top-level values are skipped with a warning.

        A linked provider connection's key presence is read without a cipher:
        this method only reports whether a key is set, never its plaintext, so
        an encrypted-at-rest key still reads as present without decryption.
        """
        summaries: list[dict[str, Any]] = []
        with self._acquire_lock():
            for path in sorted(self.base_dir.glob("*.json")):
                name = path.stem
                if not PROFILE_NAME_REGEX.match(name):
                    logger.warning(
                        f"[Profile Store] Skipping profile with invalid name {name!r}"
                    )
                    continue
                try:
                    data = json.loads(path.read_text())
                except (OSError, json.JSONDecodeError) as e:
                    logger.warning(
                        f"[Profile Store] Skipping corrupted profile {name!r}: {e}"
                    )
                    continue
                if not isinstance(data, dict):
                    logger.warning(
                        f"[Profile Store] Skipping non-dict profile {name!r}"
                    )
                    continue
                data = canonicalize_openhands_llm_payload(data)
                api_key = data.get("api_key")
                api_key_set = (
                    isinstance(api_key, str)
                    and bool(api_key.strip())
                    and api_key != REDACTED_SECRET_VALUE
                )
                connection_id = data.get("provider_connection_id")
                # A profile linked to a provider connection carries no inline
                # key (cleared on save), so its effective key presence lives on
                # the connection.
                provider_connection_broken = False
                if isinstance(connection_id, str) and self._provider_store is not None:
                    connection = self._provider_store.get(connection_id)
                    if connection is None:
                        provider_connection_broken = True
                    elif not api_key_set:
                        api_key_set = connection.api_key_value() is not None
                summaries.append(
                    {
                        "name": name,
                        "model": data.get("model"),
                        "base_url": data.get("base_url"),
                        "provider_connection_id": connection_id,
                        "provider_connection_broken": provider_connection_broken,
                        "api_key_set": api_key_set,
                    }
                )
        return summaries
