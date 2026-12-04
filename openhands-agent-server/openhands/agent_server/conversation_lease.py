import json
import os
import socket
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import NotRequired, TypedDict
from uuid import uuid4

from filelock import FileLock

from openhands.sdk import get_logger
from openhands.sdk.errors import Conflict


logger = get_logger(__name__)

LEASE_FILE_NAME = "owner_lease.json"
LEASE_LOCK_FILE_NAME = ".owner_lease.lock"
DEFAULT_LEASE_TTL_SECONDS = 45.0
# The lock is held for a few milliseconds per write, so a waiter (including the
# event loop) polls at that scale rather than filelock's default 50 ms.
LEASE_LOCK_POLL_SECONDS = 0.002


@dataclass(frozen=True)
class LeaseClaim:
    generation: int
    takeover: bool


class LeasePayload(TypedDict):
    owner_instance_id: str
    generation: int
    expires_at: float
    # Optional fields added for crash-recovery. They are absent in lease
    # files written by older versions of the agent server, so consumers
    # must treat them as optional.
    owner_host: NotRequired[str]
    owner_pid: NotRequired[int]
    owner_started_at: NotRequired[str]


def _current_host() -> str:
    try:
        return socket.gethostname()
    except Exception:
        return ""


def _read_proc_stat(pid: int) -> tuple[str, str] | None:
    """Return ``(state, start_time)`` from ``/proc/<pid>/stat``, or None.

    ``start_time`` is in clock ticks since boot, so together with the PID it
    identifies one process incarnation. Returns None where ``/proc`` is
    unavailable (non-Linux) or the process does not exist.
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return None
    # comm (field 2) may contain spaces and parentheses; fields after it don't.
    fields = stat[stat.rfind(")") + 2 :].split()
    if len(fields) < 20:
        return None
    return fields[0], fields[19]


def _process_started_at(pid: int) -> str | None:
    proc = _read_proc_stat(pid)
    return proc[1] if proc is not None else None


def _is_pid_alive(pid: int) -> bool:
    """Best-effort check for whether ``pid`` is a live process on this host.

    Uses ``os.kill(pid, 0)`` which is portable across POSIX platforms and
    available on Windows since Python 3.2. When liveness cannot be
    determined (permission errors, unsupported platforms, etc.) we
    conservatively report the process as alive so we never steal a lease
    that might still be in use.
    """
    if pid <= 0:
        return False
    proc = _read_proc_stat(pid)
    if proc is not None and proc[0] in ("Z", "X"):
        # A killed process whose parent has not reaped it yet.
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Process exists but is owned by another user.
        return True
    except OSError:
        # Unknown error - be conservative and assume the process is alive.
        return True
    return True


class ConversationLeaseHeldError(RuntimeError):
    def __init__(
        self,
        *,
        conversation_dir: Path,
        owner_instance_id: str,
        expires_at: float,
    ) -> None:
        self.conversation_dir = conversation_dir
        self.owner_instance_id = owner_instance_id
        self.expires_at = expires_at
        super().__init__(
            f"conversation lease is held by {owner_instance_id} until {expires_at}"
        )


class ConversationOwnershipLostError(Conflict, RuntimeError):
    """Another server instance took over this conversation's lease, so the
    guarded write was refused: a conflict, not a server fault."""

    def __init__(
        self,
        *,
        conversation_dir: Path,
        owner_instance_id: str,
        generation: int,
    ) -> None:
        self.conversation_dir = conversation_dir
        self.owner_instance_id = owner_instance_id
        self.generation = generation
        super().__init__(
            "Conversation is owned by another agent server instance; "
            "the write was refused",
            message="conversation ownership was lost before the write completed",
        )


class ConversationLease:
    """Coordinate conversation ownership across multiple service instances.

    The lease file stores the active owner, a monotonically increasing
    generation, and an expiry timestamp so stale owners can be fenced off after
    a takeover.
    """

    def __init__(
        self,
        *,
        conversation_dir: Path,
        owner_instance_id: str,
        ttl_seconds: float = DEFAULT_LEASE_TTL_SECONDS,
    ) -> None:
        self._conversation_dir = conversation_dir
        self._owner_instance_id = owner_instance_id
        self._ttl_seconds = ttl_seconds
        self._lease_path = conversation_dir / LEASE_FILE_NAME
        self._lock_path = conversation_dir / LEASE_LOCK_FILE_NAME

    @contextmanager
    def _locked(self) -> Iterator[None]:
        lock = FileLock(str(self._lock_path))
        with lock.acquire(poll_interval=LEASE_LOCK_POLL_SECONDS):
            yield

    def claim(self) -> LeaseClaim:
        """Claim or renew ownership of the conversation directory."""
        self._conversation_dir.mkdir(parents=True, exist_ok=True)
        with self._locked():
            now = time.time()
            payload = self._read_payload()
            if payload is not None:
                current_owner = payload["owner_instance_id"]
                current_generation = payload["generation"]
                expires_at = payload["expires_at"]
                same_owner = current_owner == self._owner_instance_id
                if (
                    not same_owner
                    and expires_at > now
                    and not self._owner_is_dead(payload)
                ):
                    raise ConversationLeaseHeldError(
                        conversation_dir=self._conversation_dir,
                        owner_instance_id=current_owner,
                        expires_at=expires_at,
                    )
                generation = (
                    current_generation if same_owner else current_generation + 1
                )
                takeover = not same_owner
                if takeover and expires_at > now:
                    logger.info(
                        "Taking over conversation lease in %s from dead owner "
                        "%s (pid=%s host=%s); lease nominally valid until %s",
                        self._conversation_dir,
                        current_owner,
                        payload.get("owner_pid"),
                        payload.get("owner_host"),
                        expires_at,
                    )
            else:
                generation = 1
                takeover = False
            self._write_payload(
                generation=generation,
                expires_at=now + self._ttl_seconds,
            )
            return LeaseClaim(generation=generation, takeover=takeover)

    def _owner_is_dead(self, payload: LeasePayload) -> bool:
        """Return True if the lease's recorded owner process is gone.

        Only considered when the recorded ``owner_host`` matches this
        host: liveness checks for PIDs on other hosts are meaningless.
        Lease files written by older agent-server versions don't include
        host/pid, so this returns False (preserving the legacy
        TTL-only behavior) for them.
        """
        owner_host = payload.get("owner_host")
        owner_pid = payload.get("owner_pid")
        if not owner_host or not isinstance(owner_pid, int):
            return False
        if owner_host != _current_host():
            return False
        if not _is_pid_alive(owner_pid):
            return True
        # A live PID may belong to a new process that reused it, e.g. an
        # agent-server restarted in the same container gets the same PID.
        recorded_start = payload.get("owner_started_at")
        current_start = _process_started_at(owner_pid)
        if recorded_start is None or current_start is None:
            return False
        return recorded_start != current_start

    def renew(self, generation: int) -> None:
        """Extend the current lease while keeping the same generation."""
        with self._locked():
            self._assert_owner_locked(generation)
            self._write_payload(
                generation=generation,
                expires_at=time.time() + self._ttl_seconds,
            )

    @contextmanager
    def guarded_write(self, generation: int) -> Iterator[None]:
        """Hold the lease lock while verifying ownership for a disk write."""
        with self._locked():
            self._assert_owner_locked(generation)
            yield

    def release(self, generation: int) -> None:
        """Release the lease if this instance still owns the generation."""
        with self._locked():
            payload = self._read_payload()
            if payload is None:
                return
            if (
                payload["owner_instance_id"] != self._owner_instance_id
                or payload["generation"] != generation
            ):
                return
            self._lease_path.unlink(missing_ok=True)

    def hold_for_cleanup(self, generation: int) -> Callable[[], None] | None:
        """Keep the lease held under a distinct owner until cleanup finishes."""
        with self._locked():
            try:
                payload = self._assert_owner_locked(generation)
            except ConversationOwnershipLostError:
                return None
            cleanup = ConversationLease(
                conversation_dir=self._conversation_dir,
                owner_instance_id=uuid4().hex,
                ttl_seconds=self._ttl_seconds,
            )
            cleanup._write_payload(
                generation=generation + 1, expires_at=payload["expires_at"]
            )
        return partial(cleanup.release, generation + 1)

    def _assert_owner_locked(self, generation: int) -> LeasePayload:
        payload = self._read_payload()
        if (
            payload is None
            or payload["owner_instance_id"] != self._owner_instance_id
            or payload["generation"] != generation
        ):
            raise ConversationOwnershipLostError(
                conversation_dir=self._conversation_dir,
                owner_instance_id=self._owner_instance_id,
                generation=generation,
            )
        return payload

    def _read_payload(self) -> LeasePayload | None:
        if not self._lease_path.exists():
            return None
        try:
            raw_payload = json.loads(self._lease_path.read_text())
            if not isinstance(raw_payload, dict):
                raise ValueError("lease payload must be an object")

            owner_instance_id = raw_payload.get("owner_instance_id")
            generation = raw_payload.get("generation")
            expires_at = raw_payload.get("expires_at")
            if not isinstance(owner_instance_id, str):
                raise ValueError("lease owner_instance_id must be a string")
            if not isinstance(generation, int):
                raise ValueError("lease generation must be an integer")
            if not isinstance(expires_at, int | float):
                raise ValueError("lease expires_at must be numeric")

            payload: LeasePayload = LeasePayload(
                owner_instance_id=owner_instance_id,
                generation=generation,
                expires_at=float(expires_at),
            )
            owner_host = raw_payload.get("owner_host")
            if isinstance(owner_host, str) and owner_host:
                payload["owner_host"] = owner_host
            owner_pid = raw_payload.get("owner_pid")
            if isinstance(owner_pid, int):
                payload["owner_pid"] = owner_pid
            owner_started_at = raw_payload.get("owner_started_at")
            if isinstance(owner_started_at, str) and owner_started_at:
                payload["owner_started_at"] = owner_started_at
            return payload
        except Exception:
            logger.warning(
                "Failed to parse conversation lease file; treating as stale: %s",
                self._lease_path,
            )
            return None

    def _write_payload(self, *, generation: int, expires_at: float) -> None:
        payload = {
            "owner_instance_id": self._owner_instance_id,
            "generation": generation,
            "expires_at": expires_at,
            "owner_host": _current_host(),
            "owner_pid": os.getpid(),
        }
        started_at = _process_started_at(os.getpid())
        if started_at is not None:
            payload["owner_started_at"] = started_at
        tmp_path = self._lease_path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload))
        tmp_path.replace(self._lease_path)
