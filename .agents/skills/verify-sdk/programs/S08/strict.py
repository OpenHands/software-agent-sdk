"""Strict plugin fetch: fetch_plugin_strict() and preflight_plugin().

Usage: strict.py

A local git plugin pinned to a tag (`allow_local=True`), the same source
without `allow_local`, a tag that does not exist, a source whose `${VAR}`
has no secret, a closed port, and an http git URL served by a local HTTP
server that answers 502 to every request, with and without a pinned ref.
Each failure reports `PluginSourceError.code` and `.status_code`. No model
call is made.
"""

import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from build import claude_code_plugin, git_repo, head
from sdk_verify import emit, run_paths

from openhands.sdk.plugin import PluginSourceError, preflight_plugin
from openhands.sdk.plugin.strict_fetch import fetch_plugin_strict


base = run_paths()["run"] / "strict"
out: dict = {"ok": True}


def failure(call) -> dict:
    try:
        call()
    except PluginSourceError as error:
        return {
            "code": error.code,
            "status": error.status_code,
            "message": error.message[:300],
        }
    return {"code": None, "status": None, "message": "no error"}


class BadGateway(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        self.send_response(502)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_POST = do_GET

    def log_message(self, *args) -> None:
        pass


# A pinned local plugin through both public entry points.
plugin_root = claude_code_plugin(base / "plug", "strictplug")
url = git_repo(plugin_root, tag="v1")
with preflight_plugin(url, ref="v1", allow_local=True) as checked:
    out["preflight"] = {
        "resolved_is_head": checked.resolved_ref == head(plugin_root),
        "manifest_name": checked.manifest.get("name"),
        "skills": checked.skills,
        "source": checked.source,
    }
    preflight_path = checked.path
out["preflight"]["checkout_removed"] = not preflight_path.exists()
fetched = fetch_plugin_strict(
    source=url, ref="v1", allow_local=True, use_cache=False, work_dir=base / "work"
)
out["fetch_resolved_is_head"] = fetched.resolved_ref == head(plugin_root)

out["file_not_allowed"] = failure(lambda: fetch_plugin_strict(source=url, ref="v1"))
out["missing_tag"] = failure(
    lambda: fetch_plugin_strict(source=url, ref="v9", allow_local=True, use_cache=False)
)
out["missing_secret"] = failure(
    lambda: fetch_plugin_strict(source="https://${GIT_TOKEN}@example.invalid/p.git")
)

with socket.socket() as probe:
    probe.bind(("127.0.0.1", 0))
    closed = probe.getsockname()[1]
out["closed_port_pinned"] = failure(
    lambda: fetch_plugin_strict(
        source=f"http://127.0.0.1:{closed}/p.git", ref="v1", use_cache=False
    )
)

server = ThreadingHTTPServer(("127.0.0.1", 0), BadGateway)
threading.Thread(target=server.serve_forever, daemon=True).start()
bad_gateway = f"http://127.0.0.1:{server.server_address[1]}/p.git"
out["bad_gateway_unpinned"] = failure(
    lambda: fetch_plugin_strict(source=bad_gateway, use_cache=False)
)
out["bad_gateway_pinned"] = failure(
    lambda: fetch_plugin_strict(source=bad_gateway, ref="v1", use_cache=False)
)


def preflight_bad_gateway() -> None:
    with preflight_plugin(bad_gateway, ref="v1"):
        pass


out["bad_gateway_pinned_preflight"] = failure(preflight_bad_gateway)
server.shutdown()
emit(out)
