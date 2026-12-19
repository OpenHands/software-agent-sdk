# Required: ``AgentProfileStore.list()`` shadows the builtin in the class body,
# so annotations like ``list[dict[str, Any]]`` would fail without deferral.
from __future__ import annotations

import json
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Protocol, runtime_checkable
from uuid import UUID, uuid4

from filelock import FileLock, Timeout

from openhands.sdk.errors import Invalid, LockTimeout
from openhands.sdk.logger import get_logger
from openhands.sdk.profiles.agent_profile import validate_agent_profile
from openhands.sdk.utils.path import get_user_persistence_dir


if TYPE_CHECKING:
    from contextlib import AbstractContextManager

    from openhands.sdk.profiles.agent_profile import (
        ACPAgentProfile,
        OpenHandsAgentProfile,
    )

_DEFAULT_PROFILE_DIR: Final[Path] = get_user_persistence_dir() / "agent-profiles"
_LOCK_TIMEOUT_SECONDS: Final[float] = 30.0

# Profile names: 1-64 chars, must start with alphanumeric, then alphanumerics
# or '.', '_', '-'. Blocks empty names, path separators, leading dots
# (hidden files / path traversal), and shell-special characters. Identical to
# ``LLMProfileStore.PROFILE_NAME_PATTERN`` so the two stores share a naming
# contract (an ``llm_profile_ref`` is an LLM-store key).
PROFILE_NAME_PATTERN: Final[str] = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$"
PROFILE_NAME_REGEX: Final[re.Pattern[str]] = re.compile(PROFILE_NAME_PATTERN)

logger = get_logger(__name__)


def canonical_profile_name(name: str) -> str:
    """Return the store key for ``name``: a trailing ``.json`` is dropped.

    The file store keys a profile by its file stem, so ``x.json`` and ``x``
    name the same profile.
    """
    return name.removesuffix(".json")


class ProfileLimitExceeded(Exception):
    """Raised when saving would exceed the configured profile limit."""


class AgentProfileStore:
    """Standalone utility for persisting ``AgentProfile`` launch specs.

    Mirrors :class:`~openhands.sdk.llm.llm_profile_store.LLMProfileStore`: one
    JSON file per profile under ``~/.openhands/agent-profiles``, the filename is
    the (renameable) profile ``name``, and the stable ``id`` (uuid) lives inside
    the file. The profile is secret-free at rest — every field is a reference
    (``llm_profile_ref``, ``mcp_server_refs``), a deny-list of names
    (``disabled_skills``), or a plain value, so no cipher/encryption is needed to
    persist or load one (#4017).
    """

    def __init__(self, base_dir: Path | str | None = None) -> None:
        """Initialize the profile store.

        Args:
            base_dir: Directory where profiles are stored. ``None`` uses the
                default ``~/.openhands/agent-profiles``.
        """
        self.base_dir = Path(base_dir) if base_dir is not None else _DEFAULT_PROFILE_DIR
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._file_lock = FileLock(self.base_dir / ".agent-profiles.lock")

    @contextmanager
    def _acquire_lock(self, timeout: float = _LOCK_TIMEOUT_SECONDS) -> Iterator[None]:
        """Acquire the store file lock for safe concurrent access.

        ``filelock.FileLock`` is re-entrant within a thread, so FK helpers may
        nest this around the per-method calls without deadlocking.
        """
        try:
            with self._file_lock.acquire(timeout=timeout):
                yield
        except Timeout:
            logger.error(f"[AgentProfile Store] Failed to acquire lock in {timeout}s")
            raise LockTimeout(
                "Profile store is busy. Please retry.",
                message=(
                    f"Agent profile store lock acquisition timed out after {timeout}s"
                ),
            )

    def lock(
        self, timeout: float = _LOCK_TIMEOUT_SECONDS
    ) -> AbstractContextManager[None]:
        """Public, re-entrant store lock for the FK helpers (``profile_refs``).

        Re-entrant because ``filelock.FileLock`` counts acquisitions per thread,
        so a holder may nest it (e.g. ``save_profile_preserving_identity`` over
        ``save``). Part of :class:`AgentProfileStoreProtocol` so a non-file store
        (e.g. a DB-backed cloud store) can supply its own re-entrant transaction
        guard under the same name. Delegates to :meth:`_acquire_lock`.
        """
        return self._acquire_lock(timeout)

    def list(self) -> list[str]:
        """Return the filenames of all stored profiles (e.g. ``["a.json"]``)."""
        with self._acquire_lock():
            return [p.name for p in self.base_dir.glob("*.json")]

    def _get_profile_path(self, name: str) -> Path:
        """Resolve a profile name to its file path, validating the name.

        Raises:
            ValueError: If ``name`` does not match ``PROFILE_NAME_PATTERN``.
        """
        clean_name = canonical_profile_name(name)
        if not PROFILE_NAME_REGEX.match(clean_name):
            raise Invalid(
                f"Invalid profile name: {name!r}. "
                "Profile names must be 1-64 characters, start with a letter "
                "or digit, and contain only letters, digits, '.', '_', or '-'."
            )
        return self.base_dir / f"{clean_name}.json"

    def _atomic_write(self, path: Path, text: str) -> None:
        """Write ``text`` to ``path`` via a temp file + atomic ``Path.replace``.

        Callers must hold :meth:`_acquire_lock`. Shared with ``profile_refs`` so
        the cascade rewrite reuses the same crash-safe write.
        """
        with tempfile.NamedTemporaryFile(
            mode="w", dir=self.base_dir, suffix=".tmp", delete=False
        ) as tmp:
            tmp.write(text)
            tmp_path = Path(tmp.name)
        try:
            Path.replace(tmp_path, path)
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    def save(
        self,
        profile: OpenHandsAgentProfile | ACPAgentProfile,
        *,
        max_profiles: int | None = None,
    ) -> None:
        """Save a profile under its own ``name``, overwriting any namesake.

        The profile is secret-free at rest, so it dumps in the clear with no
        cipher/encryption needed. When ``max_profiles`` is set, creating a
        *new* profile beyond the cap raises ``ProfileLimitExceeded`` under the
        same lock as the write.

        Raises:
            ValueError: If ``profile.name`` is not a valid profile name.
            ProfileLimitExceeded: If ``max_profiles`` would be exceeded.
            FileExistsError: If the file is stored under a name that differs
                only in case (case-insensitive filesystem).
            TimeoutError: If the lock cannot be acquired.
        """
        profile_path = self._get_profile_path(profile.name)
        payload = profile.model_dump(mode="json")
        # Keep the stored name equal to the file stem (as ``rename`` does), so
        # ``x.json`` and ``x`` are one profile with one name.
        payload["name"] = profile_path.stem

        with self._acquire_lock():
            # On a case-insensitive filesystem ``Foo`` opens ``foo.json``.
            if profile_path.exists() and profile_path.name not in {
                p.name for p in self.base_dir.iterdir()
            }:
                raise FileExistsError(
                    f"Profile `{profile.name}` collides with an existing profile "
                    "whose name differs only in case"
                )
            if max_profiles is not None and not profile_path.exists():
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
                logger.info(
                    f"[AgentProfile Store] Overwriting profile `{profile.name}`."
                )

            self._atomic_write(profile_path, json.dumps(payload, indent=2))
            logger.info(
                f"[AgentProfile Store] Saved profile `{profile.name}` at {profile_path}"
            )

    def load(
        self,
        name: str,
    ) -> OpenHandsAgentProfile | ACPAgentProfile:
        """Load and validate the profile stored under ``name``.

        All fields are references or plain values, so no cipher is needed to
        load one.

        Raises:
            FileNotFoundError: If ``name`` does not exist.
            ValueError: If the file is corrupted or fails validation.
            TimeoutError: If the lock cannot be acquired.
        """
        profile_path = self._get_profile_path(name)

        with self._acquire_lock():
            if not profile_path.exists():
                existing = [p.name for p in self.base_dir.glob("*.json")]
                raise FileNotFoundError(
                    f"Profile `{name}` not found. "
                    f"Available profiles: {', '.join(existing) or 'none'}"
                )

            try:
                data = json.loads(profile_path.read_text())
                profile = validate_agent_profile(data)
            except Exception as e:
                raise Invalid(f"Failed to load profile `{name}`: {e}") from e

            logger.info(
                f"[AgentProfile Store] Loaded profile `{name}` from {profile_path}"
            )
            return profile

    def delete(self, name: str) -> None:
        """Delete a profile, or no-op if it is absent.

        Raises:
            TimeoutError: If the lock cannot be acquired.
        """
        profile_path = self._get_profile_path(name)

        with self._acquire_lock():
            if not profile_path.exists():
                logger.info(
                    f"[AgentProfile Store] Profile `{name}` not found. Skipping."
                )
                return
            profile_path.unlink()
            logger.info(f"[AgentProfile Store] Deleted profile `{name}`")

    def rename(self, old_name: str, new_name: str) -> None:
        """Atomically rename a profile, keeping the in-file ``name`` in sync.

        Unlike a bare file move this also rewrites the persisted ``name`` field
        (a surgical raw-JSON edit). The stable ``id`` is preserved.

        Raises:
            FileNotFoundError: If ``old_name`` is missing.
            FileExistsError: If ``new_name`` is taken.
            ValueError: If either name is invalid.
        """
        old_path = self._get_profile_path(old_name)
        new_path = self._get_profile_path(new_name)
        new_stem = new_path.stem

        with self._acquire_lock():
            if not old_path.exists():
                raise FileNotFoundError(f"Profile `{old_name}` not found")
            if old_path == new_path:
                return
            # On a case-insensitive filesystem a case-only rename finds the
            # source file itself under the new name.
            case_only = new_path.exists() and new_path.samefile(old_path)
            if new_path.exists() and not case_only:
                raise FileExistsError(f"Profile `{new_name}` already exists")

            try:
                data = json.loads(old_path.read_text())
            except json.JSONDecodeError as e:
                raise Invalid(str(e)) from e
            if isinstance(data, dict):
                data["name"] = new_stem
            self._atomic_write(new_path, json.dumps(data, indent=2))
            if case_only:
                # Replacing the file kept the old spelling; renaming fixes it.
                old_path.rename(new_path)
            else:
                old_path.unlink()
            logger.info(
                f"[AgentProfile Store] Renamed profile `{old_name}` to `{new_name}`"
            )

    def set_llm_profile_ref(
        self, name: str, new_ref: str, old_ref: str | None = None
    ) -> None:
        """Surgically repoint one OpenHands profile's LLM profile refs.

        The single-profile write primitive behind ``profile_refs.cascade_rename``.
        Self-locks (re-entrant), so the read-modify-write is atomic whether called
        standalone or nested under the FK helpers' :meth:`lock`. A raw-JSON edit
        (only the ref field changes), so the stable ``id`` is untouched. No-op
        when the profile is missing, non-dict, or an ACP profile (which carries
        no ref).
        """
        path = self._get_profile_path(name)
        with self._acquire_lock():
            if not path.exists():
                return
            try:
                data = json.loads(path.read_text())
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                return
            if not isinstance(data, dict):
                return
            if data.get("agent_kind", "openhands") != "openhands":
                return
            default_ref = data.get("llm_profile_ref")
            old_key = canonical_profile_name(old_ref or default_ref or "")
            rewrote_default = (
                isinstance(default_ref, str)
                and canonical_profile_name(default_ref) == old_key
            )
            if rewrote_default:
                data["llm_profile_ref"] = new_ref
            refs = data.get("available_llm_profile_refs")
            if isinstance(refs, list):
                rewritten = [
                    new_ref
                    if isinstance(ref, str) and canonical_profile_name(ref) == old_key
                    else ref
                    for ref in refs
                ]
                if rewrote_default and new_ref not in rewritten:
                    rewritten.insert(0, new_ref)
                data["available_llm_profile_refs"] = list(dict.fromkeys(rewritten))
            self._atomic_write(path, json.dumps(data, indent=2))

    def list_summaries(self) -> list[dict[str, Any]]:
        """Project profile metadata without instantiating secrets.

        Reads JSON directly and returns
        ``{id, name, agent_kind, revision, llm_profile_ref,
        available_llm_profile_refs, mcp_server_refs}`` per profile (LLM refs
        are ``None`` for ACP profiles). Files
        with invalid names, corrupt JSON, or non-dict top-level values are
        skipped with a warning.
        """
        summaries: list[dict[str, Any]] = []
        with self._acquire_lock():
            for path in sorted(self.base_dir.glob("*.json")):
                name = path.stem
                if not PROFILE_NAME_REGEX.match(name):
                    logger.warning(
                        f"[AgentProfile Store] Skipping invalid name {name!r}"
                    )
                    continue
                try:
                    data = json.loads(path.read_text())
                except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
                    logger.warning(
                        f"[AgentProfile Store] Skipping corrupted profile {name!r}: {e}"
                    )
                    continue
                if not isinstance(data, dict):
                    logger.warning(
                        f"[AgentProfile Store] Skipping non-dict profile {name!r}"
                    )
                    continue
                agent_kind = data.get("agent_kind", "openhands")
                summaries.append(
                    {
                        "id": data.get("id"),
                        "name": name,
                        "agent_kind": agent_kind,
                        "revision": data.get("revision"),
                        "llm_profile_ref": (
                            data.get("llm_profile_ref")
                            if agent_kind == "openhands"
                            else None
                        ),
                        "available_llm_profile_refs": (
                            data.get("available_llm_profile_refs")
                            if agent_kind == "openhands"
                            else None
                        ),
                        "mcp_server_refs": data.get("mcp_server_refs"),
                    }
                )
        return summaries

    def name_for_id(self, profile_id: str | UUID) -> str | None:
        """Return the stored name for a stable profile id, or ``None`` if not found.

        Scans ``list_summaries()`` under the lock so the lookup is consistent
        with the on-disk state at the time of the call.  Mirrors the id→name
        resolution that used to be open-coded by each caller.
        """
        target = str(profile_id)
        for summary in self.list_summaries():
            if str(summary.get("id")) == target:
                return str(summary["name"])
        return None


@runtime_checkable
class AgentProfileStoreProtocol(Protocol):
    """Structural contract shared by :class:`AgentProfileStore` and any alternative
    backend (e.g. a multi-tenant cloud DB store).

    The store-agnostic helpers (``profile_refs``,
    :func:`save_profile_preserving_identity`) are typed against this Protocol.
    :meth:`lock` must be **re-entrant**: the FK helpers nest it around
    :meth:`list_summaries` / :meth:`set_llm_profile_ref`.
    """

    def lock(self, timeout: float = ...) -> AbstractContextManager[None]: ...

    def list(self) -> list[str]: ...

    def list_summaries(self) -> list[dict[str, Any]]: ...

    def save(
        self,
        profile: OpenHandsAgentProfile | ACPAgentProfile,
        *,
        max_profiles: int | None = ...,
    ) -> None: ...

    def load(self, name: str) -> OpenHandsAgentProfile | ACPAgentProfile: ...

    def delete(self, name: str) -> None: ...

    def rename(self, old_name: str, new_name: str) -> None: ...

    def set_llm_profile_ref(
        self, name: str, new_ref: str, old_ref: str | None = ...
    ) -> None: ...

    def name_for_id(self, profile_id: str | UUID) -> str | None: ...


def _existing_identity(
    store: AgentProfileStoreProtocol, name: str
) -> tuple[UUID | None, int | None]:
    """Return the stored ``(id, revision)`` of the profile under ``name``.

    Reads :meth:`~AgentProfileStoreProtocol.list_summaries` (no secret
    instantiation). A malformed stored id is treated as "no prior identity".
    """
    for summary in store.list_summaries():
        if summary.get("name") != name:
            continue
        sid = summary.get("id")
        rev = summary.get("revision")
        try:
            parsed = UUID(str(sid)) if sid is not None else None
        except (ValueError, TypeError):
            parsed = None
        return parsed, rev if isinstance(rev, int) else None
    return None, None


def save_profile_preserving_identity(
    store: AgentProfileStoreProtocol,
    profile: OpenHandsAgentProfile | ACPAgentProfile,
    *,
    max_profiles: int | None = None,
) -> OpenHandsAgentProfile | ACPAgentProfile:
    """Save ``profile`` with the server-managed id/revision policy.

    * **overwrite** a namesake → keep its stable ``id``, ``revision = prev + 1``;
    * **create** → mint a fresh ``uuid4`` (ignoring any client-supplied id).

    Runs under :meth:`~AgentProfileStoreProtocol.lock` so concurrent creates of
    the same name can't both mint an id and clobber each other. Returns the saved
    profile.

    Raises:
        ProfileLimitExceeded: If ``max_profiles`` would be exceeded.
    """
    name = canonical_profile_name(profile.name)
    if name != profile.name:
        profile = profile.model_copy(update={"name": name})
    with store.lock():
        existing_id, existing_rev = _existing_identity(store, profile.name)
        if existing_id is not None:
            profile = profile.model_copy(
                update={"id": existing_id, "revision": (existing_rev or 0) + 1}
            )
        else:
            profile = profile.model_copy(update={"id": uuid4()})
        store.save(profile, max_profiles=max_profiles)
    return profile
