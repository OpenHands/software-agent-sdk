"""A refreshable credential (`api_key_provider`) on RemoteWorkspace and
AsyncRemoteWorkspace, against the repo's agent server started on localhost and
a capture server that records the headers a workspace sends.

The provider is a token source a program owns: it returns whatever credential
is current. The agent server is restarted on the same port with a new session
key (a rotation), and the same workspace object keeps working once its
provider returns the new key, while a workspace holding the old static key is
refused.
"""

import asyncio

from sdk_verify import emit, run_paths
from servers import AgentServer, CaptureServer

from openhands.sdk.workspace import (
    AsyncRemoteWorkspace,
    AuthScheme,
    CredentialProvider,
    CredentialProviderError,
    RemoteWorkspace,
    Workspace,
)


run = run_paths()["run"]
SECRET = "verify-secret-key-0123456789abcdef"
remote_dir = run / "credential-workspace"
remote_dir.mkdir(exist_ok=True)
result: dict = {"ok": True}
result["exports"] = [
    name
    for name, value in (
        ("AuthScheme", AuthScheme),
        ("CredentialProvider", CredentialProvider),
        ("CredentialProviderError", CredentialProviderError),
    )
    if value is not None
]
result["error_is_runtime_error"] = issubclass(CredentialProviderError, RuntimeError)


class TokenSource:
    """What a program's provider wraps: the credential that is current now."""

    def __init__(self, value: str) -> None:
        self.value = value
        self.calls = 0
        self.fail: Exception | None = None

    def __call__(self) -> str:
        self.calls += 1
        if self.fail is not None:
            raise self.fail
        return self.value


def server(key: str, port: int | None = None) -> AgentServer:
    s = AgentServer(
        run / "agent-server", {"SESSION_API_KEY": key, "OH_SECRET_KEY": SECRET}
    )
    if port is not None:  # restart on the same address, as a rotation does
        s.port, s.base_url = port, f"http://127.0.0.1:{port}"
    return s


def out(r) -> str:
    return (r.stdout or "").strip()


# Headers on the wire: one request per call, the provider consulted each time.
with CaptureServer() as cap:
    tokens = TokenSource("tok-1")
    bearer = RemoteWorkspace(
        host=cap.base_url,
        working_dir=str(remote_dir),
        api_key_provider=tokens,
        auth_scheme="bearer",
    )
    bearer.get_server_info()
    tokens.value = "tok-2"
    bearer.get_server_info()
    session = RemoteWorkspace(
        host=cap.base_url,
        working_dir=str(remote_dir),
        api_key="static-key",
        api_key_provider=TokenSource("from-provider"),
    )
    session.get_server_info()
    sent = [r["headers"] for r in cap.requests]
    result["bearer_auth"] = [h.get("authorization") for h in sent[:2]]
    result["bearer_session_header"] = [h.get("x-session-api-key") for h in sent[:2]]
    result["session_header"] = sent[2].get("x-session-api-key")
    result["session_authorization"] = sent[2].get("authorization")
    # A provider that fails sends nothing and raises CredentialProviderError.
    before = len(cap.requests)
    tokens.fail = RuntimeError("token endpoint down")
    try:
        bearer.get_server_info()
        result["failing_provider_error"] = None
    except CredentialProviderError as exc:
        result["failing_provider_error"] = str(exc)
    tokens.fail = None
    tokens.value = ""
    try:
        bearer.get_server_info()
        result["empty_provider_error"] = None
    except CredentialProviderError as exc:
        result["empty_provider_error"] = str(exc)
    result["requests_while_failing"] = len(cap.requests) - before
    tokens.value = "tok-3"
    bearer.get_server_info()
    result["recovered_auth"] = cap.requests[-1]["headers"].get("authorization")

# Serialization never carries the provider.
dumped = bearer.model_dump()
result["dump_has_provider"] = "api_key_provider" in dumped
result["dump_auth_scheme"] = dumped.get("auth_scheme")
result["json_mentions_provider"] = "api_key_provider" in bearer.model_dump_json()

# A real agent server, its key rotated under a live workspace.
K1, K2 = "verify-key-one", "verify-key-two"
first = server(K1)
with first:
    port = first.port
    source = TokenSource(K1)
    ws = Workspace(
        host=first.base_url,
        working_dir=str(remote_dir),
        api_key="stale-wrong-key",
        api_key_provider=source,
    )
    result["factory_type"] = type(ws).__name__
    result["client_has_static_header"] = "X-Session-API-Key" in ws.client.headers
    r = ws.execute_command("echo cred-one", cwd=str(remote_dir))
    result["before"] = {"exit": r.exit_code, "out": out(r)}
    result["calls_for_one_command"] = source.calls
    client_id = id(ws._client)
    static = RemoteWorkspace(
        host=first.base_url, working_dir=str(remote_dir), api_key=K1
    )
    result["static_before"] = static.execute_command("true").exit_code

with server(K2, port):
    stale = ws.execute_command("echo still-old")
    result["provider_old_key"] = {"exit": stale.exit_code, "stderr": stale.stderr[:120]}
    source.value = K2  # the program's token source refreshed
    r = ws.execute_command("echo cred-two", cwd=str(remote_dir))
    result["after"] = {"exit": r.exit_code, "out": out(r)}
    result["same_client"] = id(ws._client) == client_id
    denied = static.execute_command("echo static")
    result["static_after"] = {"exit": denied.exit_code, "stderr": denied.stderr[:120]}

    async def async_ops() -> dict:
        tokens = TokenSource(K2)
        async with AsyncRemoteWorkspace(
            host=f"http://127.0.0.1:{port}",
            working_dir=str(remote_dir),
            api_key_provider=tokens,
        ) as aws:
            r = await aws.execute_command("echo async-cred", cwd=str(remote_dir))
            return {"exit": r.exit_code, "out": out(r), "calls": tokens.calls}

    result["async"] = asyncio.run(async_ops())

emit(result)
