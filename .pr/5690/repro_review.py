"""Probes for VascoSch92's Nov 23 review of #5690, at least one per comment,
and for the two load-path findings in the Dec 2 review.

Each probe drives public entry points (SDK functions, the agent-server app) and
prints PASS when the finding is fixed and FAIL with what happened otherwise.
The save-after-swap probe documents a follow-up and only reports the state.

Run from the repository root on Linux (the Canvas backend probes start a real
backend process):

    uv run python .pr/5690/repro_review.py
"""

import asyncio
import hashlib
import io
import json
import logging
import os
import shutil
import tarfile
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack, contextmanager
from pathlib import Path
from unittest import mock

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from filelock import FileLock
from pydantic import BaseModel

import openhands.sdk.extensions.installation.manager as manager_module
import openhands.sdk.extensions.installation.metadata as metadata_module
from openhands.agent_server.api import add_domain_error_handler, create_app
from openhands.agent_server.canvas_extensions import installed as canvas_installed
from openhands.agent_server.canvas_extensions.backend import (
    CanvasExtensionBackendManager,
)
from openhands.agent_server.canvas_extensions.manifest import MANIFEST_FILENAME
from openhands.agent_server.canvas_extensions_router import canvas_extensions_router
from openhands.agent_server.config import Config
from openhands.sdk.extensions.installation import (
    InstallationInterface,
    InstallationManager,
    InstallationMetadata,
    InstallationMetadataLockTimeoutError,
    MetadataSession,
)


logging.disable(logging.WARNING)
RESULTS: list[tuple[str, str, str]] = []
NAME = "magic-test"
# Every probe works in its own directory under this root, removed at the end.
ROOT = Path(tempfile.mkdtemp(prefix="oh-5690-probes-"))


def new_root() -> Path:
    return Path(tempfile.mkdtemp(dir=ROOT))


def report(finding: str, ok: bool | None, detail: str) -> None:
    verdict = {True: "PASS", False: "FAIL", None: "INFO"}[ok]
    RESULTS.append((finding, verdict, detail))
    print(f"{verdict:4}  {finding}: {detail}", flush=True)


# --------------------------------------------------------------------------
# Generic extension used by the SDK probes (the shape of the review's repro)
# --------------------------------------------------------------------------


class Ext(BaseModel):
    name: str
    version: str = "1.0.0"
    description: str = "x"


class Iface(InstallationInterface):
    @staticmethod
    def load_from_dir(extension_dir: Path) -> Ext:
        return Ext.model_validate_json((extension_dir / "extension.json").read_text())


def write_ext(directory: Path, version: str = "1.0.0") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "extension.json").write_text(
        Ext(name=directory.name, version=version).model_dump_json()
    )
    return directory


def new_manager() -> tuple[Path, InstallationManager]:
    root = new_root()
    source = write_ext(root / "src" / NAME)
    manager = InstallationManager(
        installation_dir=root / "installed", installation_interface=Iface()
    )
    return source, manager


@contextmanager
def lock_held_elsewhere(installed_dir: Path, timeout: float = 0.2):
    """Another holder keeps the metadata lock; sessions time out after *timeout*."""
    installed_dir.mkdir(parents=True, exist_ok=True)
    held = FileLock(installed_dir / ".metadata.lock", thread_local=False)
    held.acquire()
    try:
        with mock.patch.object(metadata_module, "_LOCK_TIMEOUT_SECONDS", timeout):
            yield
    finally:
        held.release()


def lock_is_free(installed_dir: Path) -> bool:
    """Whether another thread could take the metadata lock right now."""
    free: list[bool] = []

    def probe() -> None:
        lock = FileLock(installed_dir / ".metadata.lock", thread_local=False)
        try:
            lock.acquire(timeout=0)
        except Exception:
            free.append(False)
        else:
            lock.release()
            free.append(True)

    thread = threading.Thread(target=probe)
    thread.start()
    thread.join(5)
    return free == [True]


@contextmanager
def later_lock_acquisitions_time_out():
    """The first metadata lock acquisition works; every later one times out,
    as when another request grabs the lock right after the first session."""
    original = InstallationMetadata._acquire_lock
    calls = {"n": 0}

    def acquire(installed_dir: Path):
        calls["n"] += 1
        if calls["n"] > 1:
            raise InstallationMetadataLockTimeoutError(installed_dir, 0.3)
        return original(installed_dir)

    with mock.patch.object(
        InstallationMetadata, "_acquire_lock", staticmethod(acquire)
    ):
        yield


def on_disk(installed_dir: Path) -> dict:
    return json.loads(
        InstallationMetadata.get_metadata_path(installed_dir).read_text()
    )["extensions"]


# --------------------------------------------------------------------------
# Canvas helpers
# --------------------------------------------------------------------------


def write_canvas(directory: Path, name: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    manifest = {
        "schema_version": 1,
        "name": name,
        "display_name": name,
        "version": "1.0.0",
        "description": "",
        "entrypoint": "dist/index.js",
    }
    (directory / MANIFEST_FILENAME).write_text(json.dumps(manifest))
    (directory / "dist").mkdir(exist_ok=True)
    (directory / "dist" / "index.js").write_text("console.log('ok')")
    return directory


_BACKEND = """#!/usr/bin/python3
import http.server, sys
port = int(sys.argv[1])
class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
    def log_message(self, *args):
        pass
http.server.HTTPServer(("127.0.0.1", port), Handler).serve_forever()
"""


def write_canvas_with_backend(directory: Path, name: str) -> Path:
    write_canvas(directory, name)
    archive = directory / "backend.tar.gz"
    script = _BACKEND.encode()
    with tarfile.open(archive, "w:gz") as tar:
        info = tarfile.TarInfo("server.py")
        info.mode = 0o755
        info.size = len(script)
        tar.addfile(info, io.BytesIO(script))
    checksum = hashlib.sha256(archive.read_bytes()).hexdigest()
    manifest_path = directory / MANIFEST_FILENAME
    manifest = json.loads(manifest_path.read_text())
    artifact = {"path": archive.name, "sha256": checksum}
    manifest["backend"] = {
        "schema_version": 1,
        "artifacts": {"linux-amd64": artifact, "linux-arm64": artifact},
        "argv": ["{artifact_dir}/server.py", "{port}"],
        "health": {"path": "/health", "timeout_seconds": 5, "interval_seconds": 0.05},
    }
    manifest_path.write_text(json.dumps(manifest))
    return directory


# --------------------------------------------------------------------------
# installed.py:132 and L175-180 -- new Canvas entries must be recorded disabled
# --------------------------------------------------------------------------


def probe_canvas_install_disabled_in_one_session() -> None:
    root = new_root()
    installed = root / "installed"
    source = write_canvas(root / "src" / "demo", "demo")
    error = None
    with later_lock_acquisitions_time_out():
        try:
            canvas_installed.install_canvas_extension(
                str(source), installed_dir=installed
            )
        except Exception as e:
            error = type(e).__name__
    enabled = on_disk(installed)["demo"]["enabled"]
    report(
        "installed.py:132 Canvas install",
        error is None and enabled is False,
        f"install raised={error}, on-disk enabled={enabled}",
    )


def probe_canvas_discovery_disabled_in_one_session() -> None:
    root = new_root()
    installed = root / "installed"
    write_canvas(installed / "manual", "manual")
    error = None
    with later_lock_acquisitions_time_out():
        try:
            canvas_installed.list_installed_canvas_extensions(installed_dir=installed)
        except Exception as e:
            error = type(e).__name__
    enabled = on_disk(installed)["manual"]["enabled"]
    report(
        "installed.py:L175 Canvas discovery",
        error is None and enabled is False,
        f"list raised={error}, on-disk enabled={enabled}",
    )


def probe_canvas_toggle_discovers_others_disabled() -> None:
    """Same rule on the toggle path (also a gap on main): enable/disable runs
    sync(), which recorded other untracked Canvas directories as enabled."""
    root = new_root()
    installed = root / "installed"
    source = write_canvas(root / "src" / "demo", "demo")
    canvas_installed.install_canvas_extension(str(source), installed_dir=installed)
    write_canvas(installed / "manual", "manual")
    canvas_installed.disable_canvas_extension("demo", installed_dir=installed)
    enabled = on_disk(installed)["manual"]["enabled"]
    report(
        "_set_enabled discovery (Canvas)",
        enabled is False,
        f"manually placed extension recorded enabled={enabled}",
    )


# --------------------------------------------------------------------------
# canvas_extensions_router.py:592 and L386 -- stop the backend first
# --------------------------------------------------------------------------


async def probe_canvas_backend_ordering() -> None:
    root = new_root()
    installed = root / "installed"
    source = write_canvas_with_backend(root / "src" / "demo", "demo")
    canvas_installed.install_canvas_extension(str(source), installed_dir=installed)
    backend = CanvasExtensionBackendManager(installed, root / "state")
    app = FastAPI()
    add_domain_error_handler(app)
    app.state.canvas_extension_backend_manager = backend
    app.include_router(canvas_extensions_router, prefix="/api")
    base = "/api/canvas-extensions/installed/demo"
    revision = backend.revision("demo")

    with mock.patch.object(
        canvas_installed, "get_installed_canvas_extensions_dir", lambda: installed
    ):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            # L386: the backend starts, then recording the enable times out.
            with lock_held_elsewhere(installed):
                response = await client.patch(
                    base, json={"enabled": True, "revision": revision}
                )
            state = (await backend.status("demo")).state
            report(
                "router L386 enable",
                response.status_code == 503 and state != "ready",
                f"HTTP {response.status_code}, backend state={state}",
            )
            await backend.stop("demo")

            # :592: revoke while the lock is busy.
            enabled = await client.patch(
                base, json={"enabled": True, "revision": revision}
            )
            assert enabled.status_code == 200, enabled.text
            with lock_held_elsewhere(installed):
                response = await client.delete(base + "/backend/secret-grant")
            state = (await backend.status("demo")).state
            report(
                "router :592 revoke",
                state != "ready",
                f"HTTP {response.status_code}, backend state={state}",
            )
            await backend.stop("demo")


# --------------------------------------------------------------------------
# manager.py:362 -- loading must not wait on the lock or write
# --------------------------------------------------------------------------


def probe_load_installed_lock_free() -> None:
    source, manager = new_manager()
    manager.install(str(source))
    metadata_path = InstallationMetadata.get_metadata_path(manager.installation_dir)
    before = metadata_path.read_bytes()
    write_ext(manager.installation_dir / "hand-copied")
    error, names = None, []
    start = time.monotonic()
    with lock_held_elsewhere(manager.installation_dir, timeout=0.5):
        try:
            names = sorted(e.name for e in manager.load_installed())
        except Exception as e:
            error = type(e).__name__
    elapsed = time.monotonic() - start
    unchanged = metadata_path.read_bytes() == before
    report(
        "manager.py:362 load path",
        error is None and elapsed < 0.4 and unchanged,
        f"raised={error}, waited {elapsed:.2f}s, loaded={names}, "
        f"metadata unchanged={unchanged}",
    )


# --------------------------------------------------------------------------
# metadata.py:296 -- a corrupt file must not break every request
# --------------------------------------------------------------------------


def probe_corrupt_metadata_recovers() -> None:
    source, manager = new_manager()
    manager.install(str(source))
    metadata_path = InstallationMetadata.get_metadata_path(manager.installation_dir)
    original = metadata_path.read_bytes()
    torn = original[: len(original) // 2]
    metadata_path.write_bytes(torn)
    error, listed = None, []
    try:
        listed = [i.name for i in manager.list_installed()]
    except Exception as e:
        error = type(e).__name__
    backups = list(manager.installation_dir.glob(".installed.json.corrupt-*"))
    kept = bool(backups) and backups[0].read_bytes() == torn
    report(
        "metadata.py:296 corrupt file",
        error is None and listed == [NAME] and kept,
        f"list raised={error}, listed={listed}, backup with original bytes={kept}",
    )


def probe_unreadable_metadata_status() -> None:
    if os.geteuid() == 0:
        report("metadata.py:296 unreadable file", None, "skipped as root")
        return
    root = new_root()
    plugins = root / "plugins-installed"
    plugin = root / "src" / "demo-plugin"
    (plugin / ".plugin").mkdir(parents=True)
    (plugin / ".plugin" / "plugin.json").write_text(
        json.dumps({"name": "demo-plugin", "version": "1.0.0", "description": "x"})
    )
    with ExitStack() as stack:
        stack.enter_context(
            mock.patch(
                "openhands.sdk.plugin.installed.DEFAULT_INSTALLED_PLUGINS_DIR", plugins
            )
        )
        stack.enter_context(
            mock.patch.dict(os.environ, {"OH_PERSISTENCE_DIR": str(root)})
        )
        client = TestClient(
            create_app(Config(session_api_keys=[])), raise_server_exceptions=False
        )
        assert (
            client.post(
                "/api/plugins/install", json={"source": str(plugin)}
            ).status_code
            == 200
        )
        metadata_path = InstallationMetadata.get_metadata_path(plugins)
        content = metadata_path.read_bytes()
        metadata_path.chmod(0)
        try:
            response = client.get("/api/plugins/installed")
        finally:
            metadata_path.chmod(0o644)
    leaked = str(plugins) in response.text
    report(
        "metadata.py:296 unreadable file",
        response.status_code == 409
        and not leaked
        and metadata_path.read_bytes() == content,
        f"HTTP {response.status_code}, path in response={leaked}",
    )


# --------------------------------------------------------------------------
# manager.py:218 -- the backup check must not run after the lock is released
# --------------------------------------------------------------------------


def probe_backup_check_inside_session() -> None:
    source, manager = new_manager()
    manager.install(str(source))
    write_ext(source, version="2.0.0")
    original_exit = MetadataSession.__exit__
    armed = {"on": False}

    def exit_then_uninstall(self, *args):
        result = original_exit(self, *args)
        if armed["on"]:
            armed["on"] = False
            manager.uninstall(NAME)
        return result

    records: list[str] = []
    handler = logging.Handler()
    handler.emit = lambda record: records.append(record.getMessage())  # type: ignore[method-assign]
    manager_logger = logging.getLogger(manager_module.__name__)
    manager_logger.addHandler(handler)
    logging.disable(logging.NOTSET)
    try:
        with mock.patch.object(MetadataSession, "__exit__", exit_then_uninstall):
            armed["on"] = True
            manager.update(NAME)
    finally:
        logging.disable(logging.WARNING)
        manager_logger.removeHandler(handler)
    restore_errors = [r for r in records if "Could not restore" in r]
    leftovers = [p.name for p in manager.installation_dir.glob(f".{NAME}.installing-*")]
    report(
        "manager.py:218 backup check",
        not restore_errors and not leftovers,
        f"'Could not restore' logs={len(restore_errors)}, leftover staging={leftovers}",
    )


# --------------------------------------------------------------------------
# manager.py:278 -- uninstall must not delete under the lock
# --------------------------------------------------------------------------


def probe_uninstall_deletes_after_lock() -> None:
    source, manager = new_manager()
    manager.install(str(source))
    real_rmtree = shutil.rmtree
    observed: list[bool] = []

    def rmtree(path, *args, **kwargs):
        if manager.installation_dir in Path(path).parents:
            observed.append(lock_is_free(manager.installation_dir))
        return real_rmtree(path, *args, **kwargs)

    with mock.patch.object(manager_module.shutil, "rmtree", rmtree):
        manager.uninstall(NAME)
    gone = not (manager.installation_dir / NAME).exists()
    leftovers = [
        p.name
        for p in manager.installation_dir.iterdir()
        if p.name.startswith(f".{NAME}")
    ]
    report(
        "manager.py:278 uninstall rmtree",
        bool(observed) and all(observed) and gone and not leftovers,
        f"lock free during rmtree={observed}, removed={gone}, leftovers={leftovers}",
    )


# --------------------------------------------------------------------------
# manager.py:210 -- update must not reinstall an extension uninstalled meanwhile
# --------------------------------------------------------------------------


def probe_update_after_concurrent_uninstall() -> None:
    source, manager = new_manager()
    manager.install(str(source))
    manager.disable(NAME)
    real_fetch = manager_module.fetch_with_resolution
    done = {"uninstalled": False}

    def fetch(*args, **kwargs):
        if not done["uninstalled"]:
            done["uninstalled"] = manager.uninstall(NAME)
        return real_fetch(*args, **kwargs)

    with mock.patch.object(manager_module, "fetch_with_resolution", fetch):
        result = manager.update(NAME)
    info = manager.get(NAME)
    report(
        "manager.py:210 update vs uninstall",
        result is None and info is None,
        f"update returned={'info' if result else None}, "
        f"afterwards tracked={info is not None}"
        + (f" enabled={info.enabled}" if info else ""),
    )


# --------------------------------------------------------------------------
# manager.py:214 -- save failing after the swap (follow-up issue, not this PR)
# --------------------------------------------------------------------------


def probe_save_after_swap_followup() -> None:
    source, manager = new_manager()
    manager.install(str(source))
    write_ext(source, version="2.0.0")
    real_save = InstallationMetadata.save_to_dir
    calls = {"n": 0}

    def save(self, installed_dir):
        calls["n"] += 1
        if calls["n"] == 1:
            raise OSError("simulated save failure")
        return real_save(self, installed_dir)

    with mock.patch.object(InstallationMetadata, "save_to_dir", save):
        try:
            manager.update(NAME)
        except OSError:
            pass
    code = Iface.load_from_dir(manager.installation_dir / NAME).version
    recorded = on_disk(manager.installation_dir)[NAME]["version"]
    report(
        "manager.py:214 save after swap (follow-up)",
        None,
        f"code on disk={code}, metadata={recorded}",
    )


# --------------------------------------------------------------------------
# Dec 2, manager.py:401 -- a load during an update must not load a disabled
# extension, and an unreadable metadata file must load nothing
# --------------------------------------------------------------------------

LOAD_DURING_UPDATE_SECONDS = 8.0


def probe_load_during_update_keeps_disabled() -> None:
    source, manager = new_manager()
    manager.install(str(source))
    manager.disable(NAME)
    stop = threading.Event()
    updates: list[int] = [0]
    update_errors: list[str] = []

    def update_back_to_back() -> None:
        while not stop.is_set():
            try:
                manager.update(NAME)
            except Exception as e:
                update_errors.append(type(e).__name__)
                return
            updates[0] += 1

    thread = threading.Thread(target=update_back_to_back, daemon=True)
    thread.start()
    loads = loaded_disabled = 0
    deadline = time.monotonic() + LOAD_DURING_UPDATE_SECONDS
    try:
        while time.monotonic() < deadline:
            loads += 1
            if any(e.name == NAME for e in manager.load_installed()):
                loaded_disabled += 1
    finally:
        stop.set()
        thread.join(30)
    info = manager.get(NAME)
    still_disabled = info is not None and not info.enabled
    report(
        "manager.py:401 load during update (Dec 2)",
        loaded_disabled == 0
        and updates[0] > 0
        and not update_errors
        and still_disabled,
        f"{loaded_disabled} of {loads} loads returned the disabled extension, "
        f"{updates[0]} updates, update errors={update_errors}, "
        f"still disabled={still_disabled}",
    )


def probe_unreadable_metadata_load() -> None:
    finding = "manager.py:401 unreadable file on load (Dec 2)"
    if os.name != "posix" or os.geteuid() == 0:
        report(finding, None, "skipped (needs POSIX, non-root)")
        return
    source, manager = new_manager()
    manager.install(str(source))
    manager.disable(NAME)
    metadata_path = InstallationMetadata.get_metadata_path(manager.installation_dir)
    content = metadata_path.read_bytes()
    error, names = None, []
    metadata_path.chmod(0)
    try:
        names = sorted(e.name for e in manager.load_installed())
    except Exception as e:
        error = type(e).__name__
    finally:
        metadata_path.chmod(0o644)
    unchanged = metadata_path.read_bytes() == content
    report(
        finding,
        error is None and names == [] and unchanged,
        f"raised={error}, loaded={names}, metadata unchanged={unchanged}",
    )


def main() -> None:
    probes: list[Callable[[], object]] = [
        probe_canvas_install_disabled_in_one_session,
        probe_canvas_discovery_disabled_in_one_session,
        probe_canvas_toggle_discovers_others_disabled,
        lambda: asyncio.run(probe_canvas_backend_ordering()),
        probe_load_installed_lock_free,
        probe_corrupt_metadata_recovers,
        probe_unreadable_metadata_status,
        probe_backup_check_inside_session,
        probe_uninstall_deletes_after_lock,
        probe_update_after_concurrent_uninstall,
        probe_save_after_swap_followup,
        probe_load_during_update_keeps_disabled,
        probe_unreadable_metadata_load,
    ]
    try:
        for probe in probes:
            try:
                probe()
            except Exception as e:  # a crashed probe is a failure, not a stop
                name = getattr(probe, "__name__", "probe")
                report(name, False, f"probe crashed: {type(e).__name__}: {e}")
    finally:
        shutil.rmtree(ROOT, ignore_errors=True)
    failed = sum(1 for _, verdict, _ in RESULTS if verdict == "FAIL")
    print(f"\n{len(RESULTS)} probes, {failed} failing")


if __name__ == "__main__":
    main()
