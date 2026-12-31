import ast
import re
from importlib.resources import files
from pathlib import Path
from typing import Any

from PyInstaller.utils.hooks import collect_data_files

from openhands.sdk.settings.acp_install_catalog import (
    ACP_INSTALL_CATALOG,
    DEFAULT_PREINSTALLED_ACP_PROVIDERS,
)


REPO_ROOT = Path(__file__).resolve().parents[2]
SERVER_WORKFLOW = REPO_ROOT / ".github" / "workflows" / "server.yml"
AGENT_SERVER_DOCKERFILE = (
    REPO_ROOT
    / "openhands-agent-server"
    / "openhands"
    / "agent_server"
    / "docker"
    / "Dockerfile"
)
AGENT_SERVER_SPEC = (
    REPO_ROOT
    / "openhands-agent-server"
    / "openhands"
    / "agent_server"
    / "agent-server.spec"
)
MANIFEST_IN = REPO_ROOT / "MANIFEST.in"
PLUGIN_FORMAT_SCHEMAS_DIR = (
    REPO_ROOT / "openhands-sdk" / "openhands" / "sdk" / "plugin" / "format" / "schemas"
)
ACP_INSTALL_CATALOG_PY = (
    REPO_ROOT
    / "openhands-sdk"
    / "openhands"
    / "sdk"
    / "settings"
    / "acp_install_catalog.py"
)


def test_server_workflow_passes_git_metadata_build_args() -> None:
    """The published agent-server images should embed git metadata."""
    workflow_text = SERVER_WORKFLOW.read_text(encoding="utf-8")

    assert "OPENHANDS_BUILD_GIT_SHA=${{ env.SDK_SHA }}" in workflow_text
    assert "OPENHANDS_BUILD_GIT_REF=${{ env.SDK_REF }}" in workflow_text


def test_server_workflow_contains_install_acp_providers_expression() -> None:
    """Regression guard for the exact wording of the INSTALL_ACP_PROVIDERS env
    line. This only proves the known-good string is present, not that it
    evaluates correctly in GitHub Actions — see
    test_and_or_shape_preserves_falsy_last_operand for the semantic proof.
    """
    workflow_text = SERVER_WORKFLOW.read_text(encoding="utf-8")

    assert (
        "INSTALL_ACP_PROVIDERS: ${{ github.event_name != 'workflow_dispatch' "
        "&& 'claude-code,codex,gemini-cli' || inputs.install_acp_providers }}"
    ) in workflow_text


def test_server_workflow_contains_install_capabilities_expression() -> None:
    """Regression guard for the exact wording of the INSTALL_CAPABILITIES env
    line. This only proves the known-good string is present, not that it
    evaluates correctly in GitHub Actions — see
    test_and_or_shape_preserves_falsy_last_operand for the semantic proof
    (the shape is identical to INSTALL_ACP_PROVIDERS, just a different
    default/input pair).
    """
    workflow_text = SERVER_WORKFLOW.read_text(encoding="utf-8")

    assert (
        "INSTALL_CAPABILITIES: ${{ github.event_name != 'workflow_dispatch' "
        "&& 'vscode,browser,docker' || inputs.install_capabilities }}"
    ) in workflow_text


def test_and_or_shape_preserves_falsy_last_operand() -> None:
    """GitHub Actions' `&&`/`||` share Python's `and`/`or` short-circuit
    value-return semantics (return an operand, not a coerced bool), so this
    exercises the exact `A && B || C` shape the workflow expression uses.

    A prior version put the maybe-empty dispatch value in B's position:
    `event_name == 'workflow_dispatch' && inputs.value || default`. That
    collapses to `default` whenever `inputs.value` is falsy (e.g. an
    intentional ""), because the trailing `|| default` fires again. Putting
    the maybe-empty value last, gated by the negated condition, avoids the
    second collapse since there is nothing after it to fall through to.
    """

    def resolve(is_dispatch: bool, dispatch_value: str) -> str:
        default = "claude-code,codex,gemini-cli"
        return (not is_dispatch and default) or dispatch_value

    assert (
        resolve(is_dispatch=False, dispatch_value="") == "claude-code,codex,gemini-cli"
    )
    assert resolve(is_dispatch=True, dispatch_value="") == ""
    assert resolve(is_dispatch=True, dispatch_value="codex") == "codex"
    assert (
        resolve(is_dispatch=True, dispatch_value="claude-code,codex,gemini-cli")
        == "claude-code,codex,gemini-cli"
    )


def test_agent_server_binary_copies_openhands_distribution_metadata() -> None:
    """The frozen binary should preserve OpenHands package metadata."""
    spec_text = AGENT_SERVER_SPEC.read_text(encoding="utf-8")

    for distribution in (
        "openhands-agent-server",
        "openhands-sdk",
        "openhands-tools",
        "openhands-workspace",
    ):
        assert f'*copy_metadata("{distribution}")' in spec_text


def test_agent_server_binary_collects_plugin_format_schemas() -> None:
    """Frozen agent-server must ship plugin/MCP JSON schemas next to the module.

    ``openhands.sdk.plugin.format.base._load_schema`` reads
    ``schemas/*.json`` via ``Path(__file__).parent / "schemas"``. The schemas
    are in the SDK wheel, but the published ``*-python`` image builds from an
    sdist governed by ``MANIFEST.in``, then PyInstaller only packs what
    ``agent-server.spec`` explicitly ``collect_data_files``. Both layers are
    required — without either, the onefile binary raises FileNotFoundError for
    ``plugin-1.0.0.schema.json`` at SETTING_UP_SKILLS
    (OpenHands/OpenHands#18418 / software-agent-sdk#5989).
    """
    package = "openhands.sdk.plugin.format"
    schema_names = sorted(p.name for p in PLUGIN_FORMAT_SCHEMAS_DIR.glob("*.json"))
    assert schema_names == ["mcp-1.0.0.schema.json", "plugin-1.0.0.schema.json"]

    # Build context for ghcr.io/openhands/agent-server:*-python comes from the
    # workspace sdist (see docker/build.py::_make_build_context). MANIFEST.in
    # must include the schemas or collect_data_files matches nothing in-image.
    manifest_text = MANIFEST_IN.read_text(encoding="utf-8")
    assert "recursive-include openhands-sdk schemas/*.json" in manifest_text

    schemas = list(files(package).joinpath("schemas").iterdir())
    assert {schema.name for schema in schemas} == set(schema_names)

    bundled = _spec_collected_datas(package)
    dest = f"{package.replace('.', '/')}/schemas"
    for name in schema_names:
        assert (name, dest) in bundled


def _spec_collected_datas(package: str) -> set[tuple[str, str]]:
    """Resolve the spec's ``collect_data_files(package, ...)`` calls as
    PyInstaller would, returning ``(file name, bundle dir)`` pairs."""
    tree = ast.parse(AGENT_SERVER_SPEC.read_text(encoding="utf-8"))
    bundled: set[tuple[str, str]] = set()
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "collect_data_files"
            and node.args
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value == package
        ):
            continue
        kwargs: dict[str, Any] = {}
        for kw in node.keywords:
            assert kw.arg is not None
            kwargs[kw.arg] = ast.literal_eval(kw.value)
        for src, dst in collect_data_files(package, **kwargs):
            bundled.add((Path(src).name, dst))
    return bundled


def test_python_image_uses_canonical_minimal_runtime() -> None:
    dockerfile_text = AGENT_SERVER_DOCKERFILE.read_text(encoding="utf-8")
    workflow_text = SERVER_WORKFLOW.read_text(encoding="utf-8")

    assert re.search(
        r"(?m)^FROM debian:trixie-slim@sha256:[0-9a-f]{64} AS python-node-runtime$",
        dockerfile_text,
    )
    assert re.search(
        r"(?m)^FROM python:\d+\.\d+\.\d+-slim-trixie AS python-runtime$",
        dockerfile_text,
    )
    assert re.search(
        r"(?m)^FROM node:\d+\.\d+\.\d+-trixie-slim AS node-runtime$",
        dockerfile_text,
    )
    assert "ARG BASE_IMAGE=python-node-runtime" in dockerfile_text
    assert re.search(r"ARG DEBIAN_SNAPSHOT=\d{8}T000000Z", dockerfile_text)
    assert (
        "URIs: https://snapshot.debian.org/archive/debian/${DEBIAN_SNAPSHOT}"
        in dockerfile_text
    )
    assert (
        "URIs: https://snapshot.debian.org/archive/debian-security/${DEBIAN_SNAPSHOT}"
        in dockerfile_text
    )
    assert (
        "from=pip-revendored,source=/etc/ssl/certs/ca-certificates.crt,"
        "target=/tmp/bootstrap-ca.crt" in dockerfile_text
    )
    assert (
        dockerfile_text.count(
            "Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg"
        )
        == 2
    )
    assert "Check-Valid-Until: no" in dockerfile_text
    # The first apt run has no CA bundle yet, so it trusts the bootstrap bundle
    # mounted from pip-revendored while still using the resilient APT_OPTS.
    assert "apt-get $BOOTSTRAP_CA ${APT_OPTS} update" in dockerfile_text
    assert "apt-get $BOOTSTRAP_CA upgrade -y" in dockerfile_text
    # Resilient apt for the pinned snapshot archive: APT_OPTS (retries,
    # timeouts, Retry-Delay, serial queue, Pipeline-Depth=0) is defined once
    # and used at every apt site; python-node-runtime also persists it to
    # apt.conf.d (inherited by derived stages when BASE_IMAGE is this image)
    # and wraps update+install in an invocation-level retry loop, so a
    # multi-minute snapshot.debian.org 503 outage does not fail the build.
    assert "ARG APT_OPTS=" in dockerfile_text
    assert "Acquire::Retries=5" in dockerfile_text
    assert "Acquire::Retry-Delay=10" in dockerfile_text
    assert "Acquire::Pipeline-Depth=0" in dockerfile_text
    assert "80-snapshot-resilience" in dockerfile_text
    assert "for attempt in 1 2 3 4 5" in dockerfile_text
    apt_lines = [
        line.strip()
        for line in dockerfile_text.splitlines()
        if "apt-get" in line and (" update" in line or " install" in line)
    ]
    assert apt_lines
    for line in apt_lines:
        assert "${APT_OPTS}" in line, line
    acp_stage = dockerfile_text.partition("FROM python:3.13-bookworm AS acp-providers")[
        2
    ].partition("####")[0]
    assert "s#http://deb.debian.org/#https://deb.debian.org/#" in acp_stage
    minimal_stage = "FROM ${BASE_IMAGE} AS base-image-minimal"
    full_stage = "FROM base-image-minimal AS base-image"
    minimal_packages = dockerfile_text.partition(minimal_stage)[2].partition(
        full_stage
    )[0]
    full_packages = dockerfile_text.partition(full_stage)[2]
    assert "build-essential" not in minimal_packages
    assert "COPY --from=ghcr.io/astral-sh/uv" not in minimal_packages
    assert "build-essential" in full_packages
    assert "COPY --from=ghcr.io/astral-sh/uv" in full_packages
    assert "nikolaik/python-nodejs" not in dockerfile_text
    assert "base_image: python-node-runtime" in workflow_text
    assert "nikolaik/python-nodejs" not in workflow_text


def test_agent_server_uses_one_pinned_npm_version_for_both_node_runtimes() -> None:
    dockerfile_text = AGENT_SERVER_DOCKERFILE.read_text(encoding="utf-8")

    match = re.search(r"(?m)^ARG NPM_VERSION=(\d+\.\d+\.\d+)$", dockerfile_text)
    assert match
    assert dockerfile_text.count("ARG NPM_VERSION\n") == 2
    assert (
        "node /usr/local/lib/node_modules/npm/bin/npm-cli.js install --global "
        '"npm@${NPM_VERSION}"' in dockerfile_text
    )
    assert (
        '"$ACP_NODE_DIR/bin/npm" install --global "npm@${NPM_VERSION}"'
        in dockerfile_text
    )


def test_agent_server_dockerfile_has_no_hardcoded_acp_packages() -> None:
    """The acp-providers stage must resolve packages/versions from the
    dependency-free catalog at build time, not from Dockerfile-baked arms.
    """
    dockerfile_text = AGENT_SERVER_DOCKERFILE.read_text(encoding="utf-8")
    acp_stage = dockerfile_text.partition("FROM python:3.13-bookworm AS acp-providers")[
        2
    ].partition("####")[0]

    assert 'case "$provider"' not in acp_stage, (
        "acp-providers stage should no longer branch on a hardcoded provider-key list"
    )
    for spec in ACP_INSTALL_CATALOG.values():
        for pkg in spec.packages:
            assert pkg.pinned not in acp_stage, (
                f"{AGENT_SERVER_DOCKERFILE}: found hardcoded package pin "
                f"{pkg.pinned!r} in the acp-providers stage; it should come "
                "from acp_install_catalog.py at build time instead"
            )


def test_agent_server_runtime_pins_cannot_drift_between_sites() -> None:
    """Duplicated hand pins are validated, not assumed to agree.

    npm already has a scheduled refresher, and code-server now has one too;
    Node and uv are still refreshed by hand, and each lives in more than one
    Dockerfile site. Fail here when the copies disagree instead of letting
    one half of the image quietly lag behind the other.
    """
    dockerfile_text = AGENT_SERVER_DOCKERFILE.read_text(encoding="utf-8")

    node_image = re.findall(
        r"(?m)^FROM node:(\d+\.\d+\.\d+)-trixie-slim", dockerfile_text
    )
    node_tarballs = re.findall(r"node-v(\d+\.\d+\.\d+)-linux-", dockerfile_text)
    assert len(node_image) == 1 and len(node_tarballs) >= 1
    assert set(node_tarballs) == {node_image[0]}, (
        f"Node pin drift: image stage has {node_image}, "
        f"tarball sites have {sorted(set(node_tarballs))}"
    )

    # The editor's Node floor is templated, so the tarball regex above does
    # not see it. Keep it from falling behind the runtime pin it tracks.
    floor = re.search(
        r"(?m)^ARG CODE_SERVER_NODE_MIN_VERSION=(\d+\.\d+\.\d+)$", dockerfile_text
    )
    assert floor
    floor_version = tuple(int(part) for part in floor.group(1).split("."))
    image_version = tuple(int(part) for part in node_image[0].split("."))
    assert floor_version >= image_version, (
        f"CODE_SERVER_NODE_MIN_VERSION {floor.group(1)} is below the "
        f"node-runtime pin {node_image[0]}; raise it and its digests together"
    )

    uv_tags = re.findall(r"ghcr\.io/astral-sh/uv:(\d+\.\d+\.\d+)", dockerfile_text)
    assert len(uv_tags) >= 2 and len(set(uv_tags)) == 1, (
        f"uv pin drift across Dockerfile stages: {uv_tags}"
    )


def test_agent_server_code_server_block_uses_floors_not_exact_pins() -> None:
    """The editor block must stay forward-compatible as upstream moves.

    The bundled Node and bundled undici checks are minimum-version floors:
    a future code-server release that ships something newer must pass
    without a Dockerfile edit, while anything older fails the build. The
    release refresher owns CODE_SERVER_VERSION and both arch digests.
    """
    dockerfile_text = AGENT_SERVER_DOCKERFILE.read_text(encoding="utf-8")

    for pattern in (
        r'(?m)^ARG CODE_SERVER_VERSION="\d+\.\d+\.\d+"$',
        r"(?m)^ARG CODE_SERVER_AMD64_SHA256=[0-9a-f]{64}$",
        r"(?m)^ARG CODE_SERVER_ARM64_SHA256=[0-9a-f]{64}$",
        r"(?m)^ARG CODE_SERVER_NODE_MIN_VERSION=\d+\.\d+\.\d+$",
        r"(?m)^ARG CODE_SERVER_NODE_AMD64_SHA256=[0-9a-f]{64}$",
        r"(?m)^ARG CODE_SERVER_NODE_ARM64_SHA256=[0-9a-f]{64}$",
        r"(?m)^ARG CODE_SERVER_UNDICI_MIN_VERSION=\d+\.\d+\.\d+$",
        r"(?m)^ARG CODE_SERVER_UNDICI_SHA256=[0-9a-f]{64}$",
    ):
        assert re.search(pattern, dockerfile_text), pattern
    assert dockerfile_text.count("ARG CODE_SERVER_VERSION=") == 1
    # Exact-equality assertions on bundled versions would break on the
    # next upstream release; the block must compare against the floors.
    assert 'test "$("${CODE_SERVER_ROOT}/lib/node" --version)"' not in dockerfile_text
    assert dockerfile_text.count("sort -V") >= 3
    assert dockerfile_text.count("CODE_SERVER_NODE_MIN_VERSION") >= 3
    assert dockerfile_text.count("CODE_SERVER_UNDICI_MIN_VERSION") >= 4


def test_agent_server_node_pin_clears_every_declared_engine_floor() -> None:
    """The acp-providers stage installs every selected provider under one Node,
    so its pin must satisfy the highest `engines.node` any of them declares.

    Below the floor a CLI can still *start* and fail much later inside its own
    dependencies, so npm's EBADENGINE warning is the only build-time signal —
    and warnings do not fail a build.
    """
    dockerfile_text = AGENT_SERVER_DOCKERFILE.read_text(encoding="utf-8")
    match = re.search(r"nodejs\.org/dist/v(\d+\.\d+\.\d+)/", dockerfile_text)
    assert match, f"{AGENT_SERVER_DOCKERFILE}: no pinned Node download URL found"
    pinned = tuple(int(part) for part in match.group(1).split("."))

    for spec in ACP_INSTALL_CATALOG.values():
        if spec.min_node_version is None:
            continue
        required = tuple(int(part) for part in spec.min_node_version.split("."))
        assert pinned >= required, (
            f"{AGENT_SERVER_DOCKERFILE}: pins Node {match.group(1)}, but provider "
            f"{spec.key!r} declares engines.node >={spec.min_node_version}"
        )


def test_agent_server_dockerfile_acp_stage_uses_install_catalog() -> None:
    dockerfile_text = AGENT_SERVER_DOCKERFILE.read_text(encoding="utf-8")

    assert (
        "COPY openhands-sdk/openhands/sdk/settings/acp_install_catalog.py "
        "/tmp/acp_install_catalog.py" in dockerfile_text
    )
    assert "python3 /tmp/acp_install_catalog.py" in dockerfile_text
    # The COPY path above is relative to the build context root; confirm it
    # actually resolves, matching the relpath build.py stages for the
    # empty-context `base-image-minimal` fast path.
    assert ACP_INSTALL_CATALOG_PY.is_file()


def test_default_preinstalled_acp_providers_matches_dockerfile_and_workflow() -> None:
    """DEFAULT_PREINSTALLED_ACP_PROVIDERS is the single source for the
    default `INSTALL_ACP_PROVIDERS` value baked into the Dockerfile ARG and
    the server workflow's non-dispatch default; both are plain text (a
    Dockerfile/workflow can't import Python), so this guards them from
    drifting apart.
    """
    default_csv = ",".join(DEFAULT_PREINSTALLED_ACP_PROVIDERS)
    assert default_csv == "claude-code,codex,gemini-cli"

    dockerfile_text = AGENT_SERVER_DOCKERFILE.read_text(encoding="utf-8")
    assert f"ARG INSTALL_ACP_PROVIDERS={default_csv}" in dockerfile_text

    workflow_text = SERVER_WORKFLOW.read_text(encoding="utf-8")
    assert f"'{default_csv}'" in workflow_text


def test_server_workflow_publishes_python_slim_without_optional_extras() -> None:
    workflow_text = SERVER_WORKFLOW.read_text(encoding="utf-8")

    slim_entries = re.findall(
        r"- variant: python-slim\n"
        r"\s+custom_tags: python\n"
        r"\s+image_flavor: slim\n"
        r"\s+acp_provider_flavor: none\n"
        r"\s+install_capabilities: browser,docker\n"
        r"\s+enable_vscode: 'false'\n"
        r"\s+target: binary\n"
        r"\s+arch: (amd64|arm64)",
        workflow_text,
    )
    assert slim_entries == ["amd64", "arm64"]
    assert 'elif [ -n "${{ matrix.install_capabilities }}" ]; then' in workflow_text
    assert "ENABLE_VSCODE=${{ env.ENABLE_VSCODE }}" in workflow_text
    assert (
        "INSTALL_ACP_PROVIDERS=${{ steps.prep.outputs.install_acp_providers }}"
        in workflow_text
    )
    assert (
        "INSTALL_CAPABILITIES=${{ steps.prep.outputs.install_capabilities }}"
        in workflow_text
    )
    assert (
        "scope=agent-server-${{ matrix.variant }}-${{ matrix.arch }}" in workflow_text
    )
    assert (
        "variant: [python, python-slim, python-minimal, java, golang]" in workflow_text
    )


def test_server_workflow_publishes_binary_minimal_without_baked_extras() -> None:
    workflow_text = SERVER_WORKFLOW.read_text(encoding="utf-8")

    minimal_entries = re.findall(
        r"- variant: python-minimal\n"
        r"\s+custom_tags: python\n"
        r"\s+image_flavor: minimal\n"
        r"\s+acp_provider_flavor: none\n"
        r"\s+target: binary-minimal\n"
        r"\s+arch: (amd64|arm64)\n"
        r"\s+base_image: python-node-runtime",
        workflow_text,
    )
    assert minimal_entries == ["amd64", "arm64"]
    assert "TARGET: ${{ matrix.target || 'binary' }}" in workflow_text
    assert 'if [ "${{ matrix.target }}" = "binary-minimal" ]; then' in workflow_text
    assert 'echo "install_capabilities=" >> $GITHUB_OUTPUT' in workflow_text
