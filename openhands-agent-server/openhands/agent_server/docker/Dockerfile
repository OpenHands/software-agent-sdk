# syntax=docker/dockerfile:1.7

# NOTE: LC_ALL/LANG must be set to C.UTF-8 for libtmux to work correctly with
# PyInstaller builds. Without proper locale, tmux converts UTF-8 separator
# characters to underscores, breaking libtmux's format parsing.
ARG BASE_IMAGE=python-node-runtime
ARG USERNAME=openhands
ARG UID=10001
ARG GID=10001
ARG PORT=8000
ARG NPM_VERSION=12.2.2
# Opt-in build flag for the Vertex AI extra (`openhands-sdk[vertex]`). Off by
# default to keep the published image lean. Pass `--build-arg ENABLE_VERTEX=1`
# to bundle google-cloud-aiplatform so the resulting binary supports
# `vertex_ai/*` partner models (MiniMax, Qwen, Kimi MaaS endpoints).
ARG ENABLE_VERTEX=0
# Comma-separated ACP provider keys (see ACP_INSTALL_CATALOG in
# openhands-sdk/openhands/sdk/settings/acp_install_catalog.py) to bake into the
# acp-providers stage below. The default reproduces the full provider set
# shipped today (DEFAULT_PREINSTALLED_ACP_PROVIDERS); an unknown key fails the
# build rather than silently installing nothing.
ARG INSTALL_ACP_PROVIDERS=claude-code,codex,gemini-cli
# Comma-separated capability keys to include in the `base-image` stage below
# (`base-image-minimal` is unaffected). The default reproduces today's full
# contents; an unknown key fails the build. The GitHub CLI is expected to
# join this list later (see OpenHands/software-agent-sdk#4645) — the parsing
# below is written so that's a one-case addition, not a signature change.
ARG INSTALL_CAPABILITIES=vscode,browser,docker
ARG ENABLE_VSCODE=true

####################################################################################
# Canonical Python + Node runtime
#
# Start from Debian itself and copy only the language runtimes from their official
# images. The final stage installs only the shared libraries required by Python
# and Node; developer and package-manager tooling is added by the agent-server
# stages below when needed. Package upgrades resolve against a dated snapshot so
# newly published Debian packages have a three-day observation period.
####################################################################################
# npm and pip are upgraded in their source stages, so the final image gets only
# the upgraded copies instead of the originals plus overlays in later layers.
FROM node:24.22.3-trixie-slim AS node-runtime
ARG NPM_VERSION
RUN node /usr/local/lib/node_modules/npm/bin/npm-cli.js install --global "npm@${NPM_VERSION}"

# pip 26.2.2 vendors urllib3 2.7.0 (CVE-2026-97689) and msgpack 1.1.2
# (GHSA-6v7p-g79w-8964), and no pip release vendors the fixed versions yet.
# Its pkg_resources (setuptools 70.3.0: CVE-2025-47273, CVE-2026-59890) is
# removed, as setuptools dropped it in 82.0.0 but fixed CVE-2026-59890 in 83.0.0.
# pip imports it only for _PIP_USE_IMPORTLIB_METADATA=0, which raises ImportError.
# Re-vendor with pip's own tooling so its import rewrites, patches, and
# bom.cdx.json stay consistent; the source archive is used because the sdist
# omits tools/vendoring/patches. Drop this stage once pip ships the fixes;
# tests/agent_server/docker_runtime/test_pip_revendoring_retirement.py flags it.
# 3.13.17 bundles pip 26.2.2, whose vendored certifi already distrusts the
# compromised eMudhra roots. 3.13.15 bundles pip 26.2.1, which still trusts
# emSign ECC Root CA - G3, and this stage's `venv` + `pip install vendoring`
# fetches from PyPI before the re-vendored wheel exists (GHSA-6q48-6c7w-9gw2).
FROM python:3.13.17-trixie AS pip-revendored
ADD --checksum=sha256:b505949bb27827b32f54c9f1f5ca660a6fae3fde61cbe0a971975a3ed34a7ee1 \
    https://github.com/pypa/pip/archive/refs/tags/26.2.2.tar.gz /tmp/pip.tar.gz
RUN set -eux; \
    mkdir /tmp/pip; \
    tar -xzf /tmp/pip.tar.gz -C /tmp/pip --strip-components=1; \
    cd /tmp/pip; \
    sed -i -E \
        -e 's/^( +)urllib3==2\.7\.0$/\1urllib3==2.8.0/' \
        -e 's/^msgpack==1\.1\.2$/msgpack==1.2.3/' \
        -e '/^setuptools==70\.3\.0$/d' \
        src/pip/_vendor/vendor.txt; \
    grep -qx '    urllib3==2.8.0' src/pip/_vendor/vendor.txt; \
    grep -qx 'msgpack==1.2.3' src/pip/_vendor/vendor.txt; \
    if grep -q '^setuptools==' src/pip/_vendor/vendor.txt; then exit 1; fi; \
    rm tools/vendoring/patches/pkg_resources.patch; \
    python -m venv /tmp/vendoring; \
    /tmp/vendoring/bin/pip install --no-cache-dir vendoring==1.4.0; \
    /tmp/vendoring/bin/vendoring sync; \
    python -m pip wheel --no-deps --no-cache-dir --wheel-dir /dist .

FROM python:3.13.15-slim-trixie AS python-runtime
# Install the single re-vendored wheel, whatever its version: it replaces the
# pip bundled with the base image, whose version need not match it.
RUN --mount=type=bind,from=pip-revendored,source=/dist,target=/tmp/pip-dist \
    python3 -m pip install --no-deps --no-index --no-cache-dir --force-reinstall \
        --disable-pip-version-check --root-user-action=ignore \
        /tmp/pip-dist/pip-*-py3-none-any.whl

# The digest is pinned so a Docker Hub rebuild cannot ship packages newer than
# DEBIAN_SNAPSHOT: apt then refuses to install tools such as apt-utils, whose
# versions must match the installed apt. Move the digest and the snapshot
# together, and only to an image no newer than the snapshot.
FROM debian:trixie-slim@sha256:a72b4433de1cf7d6bae0c4cee74d0547f58601a643b3375f070c51600d63b6b2 AS python-node-runtime
# Package fetches ride out transient snapshot.debian.org overloads (503
# TooManyRequests / 504 first byte timeout, seen failing the v1.60.0 release
# builds): per-file retries with a delay, plus an invocation-level loop in
# the RUN below. Pipeline-Depth=0 keeps apt's memory footprint low while
# BuildKit runs stages in parallel on memory-constrained runners.
ARG APT_OPTS="-o Acquire::Retries=5 -o Acquire::http::Timeout=120 -o Acquire::https::Timeout=120 -o Acquire::Retry-Delay=10 -o Acquire::Queue-Mode=access -o Acquire::Pipeline-Depth=0"
# 20261021 is the oldest snapshot whose ca-certificates (20250419+deb13u1,
# trixie-security) drops emSign ECC Root CA - G3; 20261019 still ships
# 20250419, which trusts the compromised root (GHSA-6q48-6c7w-9gw2).
# 20261105 skips the three-day window to pick up apt 3.0.4 (DSA-6607-1,
# CVE-2026-109518, root code execution through a download-verification
# bypass), first published in snapshot 20261104T120337Z. debian:trixie-slim
# already ships apt 3.0.4, so older snapshots fail to install apt-utils.
# zlib 1:1.3.dfsg+really1.3.1-1+deb13u1 (CVE-2026-76844, CVE-2026-85091)
# first appears in trixie-security snapshot 20261107T075304Z.
# 20261114 skips the three-day window to pick up linux-libc-dev 6.12.117-1
# (DSA-6628-1: CVE-2026-98466, CVE-2026-98715, CVE-2026-98853, CVE-2026-99109,
# CVE-2026-99281, CVE-2026-99288), first published in snapshot 20261113T212035Z.
# 20261123 picks up krb5 1.21.3-5+deb13u2 and linux-libc-dev 6.12.118-1, first
# published in trixie-security snapshots 20261122T195129Z and 20261122T200302Z.
# 20261124 picks up chromium 156.0.8078.108-1~deb13u1, first published in
# trixie-security snapshot 20261123T041347Z.
# Includes Chromium 156.0.8078.129, OpenSSL 3.5.10, and the trixie zstd update.
ARG DEBIAN_SNAPSHOT=20261207T000000Z

COPY --from=python-runtime /usr/local /usr/local
COPY --from=node-runtime /usr/local/bin/node /usr/local/bin/node
COPY --from=node-runtime /usr/local/lib/node_modules /usr/local/lib/node_modules

# apt fetches over HTTPS. debian:trixie-slim has no CA bundle until
# ca-certificates is installed below, so this step trusts the bundle from
# pip-revendored, whose ca-certificates (20250419+deb13u1) already drops the
# compromised emSign ECC Root CA - G3.
RUN --mount=type=bind,from=pip-revendored,source=/etc/ssl/certs/ca-certificates.crt,target=/tmp/bootstrap-ca.crt \
    set -eux; \
    ln -sfn ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm; \
    ln -sfn ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx; \
    ln -sfn ../lib/node_modules/corepack/dist/corepack.js /usr/local/bin/corepack; \
    printf '%s\n' \
        'Types: deb' \
        "URIs: https://snapshot.debian.org/archive/debian/${DEBIAN_SNAPSHOT}/" \
        'Suites: trixie' \
        'Components: main' \
        'Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg' \
        'Check-Valid-Until: no' \
        '' \
        'Types: deb' \
        "URIs: https://snapshot.debian.org/archive/debian-security/${DEBIAN_SNAPSHOT}/" \
        'Suites: trixie-security' \
        'Components: main' \
        'Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg' \
        'Check-Valid-Until: no' \
        > /etc/apt/sources.list.d/debian.sources; \
    printf '%s\n' \
        'Acquire::Retries "5";' \
        'Acquire::http::Timeout "120";' \
        'Acquire::https::Timeout "120";' \
        'Acquire::Retry-Delay "10";' \
        'Acquire::Queue-Mode "access";' \
        'Acquire::Pipeline-Depth "0";' \
        > /etc/apt/apt.conf.d/80-snapshot-resilience; \
    BOOTSTRAP_CA="-o Acquire::https::CaInfo=/tmp/bootstrap-ca.crt"; \
    for attempt in 1 2 3 4 5; do \
        if apt-get $BOOTSTRAP_CA ${APT_OPTS} update \
            && apt-get $BOOTSTRAP_CA upgrade -y \
            && apt-get $BOOTSTRAP_CA ${APT_OPTS} install -y --no-install-recommends \
                ca-certificates \
                libbz2-1.0 \
                libdb5.3t64 \
                libffi8 \
                libgcc-s1 \
                libgdbm6t64 \
                liblzma5 \
                libncursesw6 \
                libreadline8t64 \
                libsqlite3-0 \
                libssl3t64 \
                libstdc++6 \
                libtinfo6 \
                libuuid1 \
                libzstd1 \
                netbase \
                tzdata \
                zlib1g; then \
            break; \
        fi; \
        if [ "$attempt" = 5 ]; then \
            echo "apt failed after 5 attempts (snapshot.debian.org unreachable?)" >&2; \
            exit 1; \
        fi; \
        echo "apt attempt $attempt failed; retrying in 30s" >&2; \
        sleep 30; \
    done; \
    rm -rf /var/lib/apt/lists/*; \
    python3 --version; \
    node --version; \
    npm --version; \
    # npm writes a compile cache to /tmp even for --version.
    rm -rf /tmp/node-compile-cache

####################################################################################
# Builder (source mode)
# We copy source + build a venv here for local dev and debugging.
#
# SELF-CONTAINED /agent-server CONTRACT:
# uv installs python-build-standalone into /agent-server/uv-managed-python and
# creates .venv against it. Both live under /agent-server, so downstream
# consumers can COPY /agent-server onto any base image and the venv works.
#
# uv >= 0.11.5 pulls python-build-standalone >= 20260408, which ships
# libpython without PT_GNU_STACK PF_X (executable stack). Earlier releases
# had this flag set due to LLVM/BOLT bugs, causing glibc >= 2.41 and
# DinD/sysbox/seccomp to reject dlopen() with "cannot enable executable
# stack". No sanitizer or workaround is needed on fixed releases.
# See OpenHands/software-agent-sdk#2761.
####################################################################################
FROM python:3.13-bookworm AS builder
ARG USERNAME UID GID ENABLE_VERTEX
ENV UV_PROJECT_ENVIRONMENT=/agent-server/.venv
ENV UV_PYTHON_INSTALL_DIR=/agent-server/uv-managed-python

# uv 0.11.5+ embeds python-build-standalone 20260408 metadata, which is the
# first release with the PT_GNU_STACK fix. Pin to 0.13.7 (latest eligible at time of
# writing) rather than :latest so builds are reproducible.
COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /uvx /bin/

RUN groupadd -g ${GID} ${USERNAME} \
 && useradd -m -u ${UID} -g ${GID} -s /usr/sbin/nologin ${USERNAME} \
 && mkdir -p /agent-server/uv-managed-python \
 && chown -R ${USERNAME}:${USERNAME} /agent-server
USER ${USERNAME}
WORKDIR /agent-server
# Cache-friendly: lockfiles first
COPY --chown=${USERNAME}:${USERNAME} pyproject.toml uv.lock README.md LICENSE ./
COPY --chown=${USERNAME}:${USERNAME} openhands-sdk ./openhands-sdk
COPY --chown=${USERNAME}:${USERNAME} openhands-tools ./openhands-tools
COPY --chown=${USERNAME}:${USERNAME} openhands-workspace ./openhands-workspace
COPY --chown=${USERNAME}:${USERNAME} openhands-agent-server ./openhands-agent-server
RUN --mount=type=cache,target=/home/${USERNAME}/.cache,uid=${UID},gid=${GID} \
    EXTRA_FLAGS=""; \
    if [ "$ENABLE_VERTEX" = "1" ]; then EXTRA_FLAGS="--extra vertex"; fi; \
    uv python install 3.13 && \
    uv venv --python-preference only-managed --python 3.13 .venv && \
    uv sync --frozen --no-dev --no-editable --managed-python --extra boto3 $EXTRA_FLAGS && \
    readlink -f .venv/bin/python | grep -q '^/agent-server/uv-managed-python/'

####################################################################################
# Binary Builder (binary mode)
# We run pyinstaller here to produce openhands-agent-server
####################################################################################
FROM builder AS binary-builder
ARG USERNAME UID GID ENABLE_VERTEX

# Only the build group, not dev: PyInstaller bundles every installed package that
# something imports, even optionally, so dev-only packages (e.g. streamlit's
# pyarrow) would otherwise ship in the binary.
RUN --mount=type=cache,target=/home/${USERNAME}/.cache,uid=${UID},gid=${GID} \
    EXTRA_FLAGS=""; \
    if [ "$ENABLE_VERTEX" = "1" ]; then EXTRA_FLAGS="--extra vertex"; fi; \
    uv sync --frozen --no-dev --group build --no-editable --extra boto3 $EXTRA_FLAGS

# --no-sync: a plain `uv run` would sync the default (dev) group back in.
RUN --mount=type=cache,target=/home/${USERNAME}/.cache,uid=${UID},gid=${GID} \
    AGENT_SERVER_ONEDIR=1 uv run --no-sync pyinstaller openhands-agent-server/openhands/agent_server/agent-server.spec
# Fail fast if the expected binary is missing
RUN test -x /agent-server/dist/openhands-agent-server/openhands-agent-server

####################################################################################
# ACP providers (parent-independent)
#
# Built from a fixed base rather than ${BASE_IMAGE} so that COPY --from=acp-providers
# below produces the exact same compressed layer for every base-image-minimal build,
# regardless of which BASE_IMAGE it lands on. This is what lets the ~600MB provider
# payload be shared across per-instance evaluation image builds instead of being
# reinstalled (and re-uploaded) once per instance.
#
# Failures here are fatal: there is no per-BASE_IMAGE fallback for a broken build of
# the shared payload itself (see the compatibility probe in base-image-minimal for
# the per-target-image fallback).
#
# The Node pin below is a floor, not a preference: this stage installs every
# selected provider under one runtime, so it has to clear the highest
# `min_node_version` in ACP_INSTALL_CATALOG (asserted by
# tests/cross/test_agent_server_build_metadata.py).
####################################################################################
FROM python:3.13-bookworm AS acp-providers
ARG INSTALL_ACP_PROVIDERS
ARG NPM_VERSION
ARG APT_OPTS="-o Acquire::Retries=5 -o Acquire::http::Timeout=120 -o Acquire::https::Timeout=120 -o Acquire::Retry-Delay=10 -o Acquire::Queue-Mode=access -o Acquire::Pipeline-Depth=0"
# A fresh top-level path, not nested under a directory (e.g. /opt) that base
# images commonly already populate (SWE-bench images ship /opt/miniconda3):
# COPY --from=<stage> only produces a byte-identical layer across different
# BASE_IMAGE parents when the destination itself doesn't already exist in the
# parent, mirroring /agent-server's own top-level placement in the builder
# stage above.
ENV ACP_NODE_DIR=/acp-node
# The catalog module is dependency-free (stdlib only), so it can be COPYed
# into this bare `python` image and run as-is — no pip install, and no need
# to pull in the rest of the SDK source (which would break the zero-context
# fast path `build.py` uses for the `base-image-minimal` target). Adding an
# npm provider is a catalog edit only; this stage never needs to change.
COPY openhands-sdk/openhands/sdk/settings/acp_install_catalog.py /tmp/acp_install_catalog.py
RUN set -eux; \
    ACP_WRAPPER_DIR=/opt/acp-wrappers; \
    mkdir -p "$ACP_NODE_DIR" "$ACP_WRAPPER_DIR"; \
    PLAN=$(python3 /tmp/acp_install_catalog.py "$INSTALL_ACP_PROVIDERS") || exit 1; \
    eval "$PLAN"; \
    if [ -z "$PACKAGES" ]; then \
      echo "INSTALL_ACP_PROVIDERS is empty; no ACP providers will be installed"; \
      exit 0; \
    fi; \
    # python:3.13-bookworm ships apt 2.6.1, which is exposed to CVE-2026-109518
    # over HTTP; it ships a CA bundle, so fetch from deb.debian.org over HTTPS.
    sed -i 's#http://deb.debian.org/#https://deb.debian.org/#' \
        /etc/apt/sources.list.d/debian.sources; \
    for attempt in 1 2 3 4 5; do \
        apt-get ${APT_OPTS} update \
            && apt-get ${APT_OPTS} install -y --no-install-recommends \
                ca-certificates curl xz-utils \
            && break; \
        if [ "$attempt" = 5 ]; then echo "apt failed after 5 attempts" >&2; exit 1; fi; \
        echo "apt attempt $attempt failed; retrying in 30s" >&2; sleep 30; \
    done; \
    rm -rf /var/lib/apt/lists/*; \
    ARCH=$(uname -m); \
    case "$ARCH" in \
      x86_64|amd64) NARCH=x64; NODE_SHA256=4f2b175a6d53a5c617a80dba2676238a0688cef28c6da4eba35c7d844e66fcfb;; \
      aarch64|arm64) NARCH=arm64; NODE_SHA256=6e51a2ada00f0011cc266f65d98922b403d7ad88f809ca2aa615a5fe1ce6e86c;; \
      *) echo "Unsupported architecture for ACP providers: '$ARCH'" >&2; exit 1;; \
    esac; \
    NODE_TARBALL="/tmp/node-v24.22.3-linux-${NARCH}.tar.xz"; \
    curl -fsSL --retry 5 --retry-delay 2 --retry-connrefused --retry-all-errors \
        "https://nodejs.org/dist/v24.22.3/node-v24.22.3-linux-${NARCH}.tar.xz" -o "$NODE_TARBALL"; \
    echo "$NODE_SHA256  $NODE_TARBALL" | sha256sum -c -; \
    tar -xJ --strip-components=1 -C "$ACP_NODE_DIR" -f "$NODE_TARBALL"; \
    rm -f "$NODE_TARBALL"; \
    "$ACP_NODE_DIR/bin/node" --version; \
    PATH="$ACP_NODE_DIR/bin:$PATH" "$ACP_NODE_DIR/bin/npm" install --global "npm@${NPM_VERSION}"; \
    PATH="$ACP_NODE_DIR/bin:$PATH" "$ACP_NODE_DIR/bin/npm" install --global $PACKAGES; \
    for bin in $WRAPPER_BINS; do \
      # Fail the build rather than ship a wrapper that execs a missing target:
      # a wrong binary_name is otherwise invisible until someone launches the
      # provider, since the wrapper is only a shell script we chmod +x.
      [ -x "$ACP_NODE_DIR/bin/$bin" ] || { \
        echo "ACP wrapper target not installed: $ACP_NODE_DIR/bin/$bin" >&2; \
        echo "(check binary_name in acp_install_catalog.py against the package's npm bin)" >&2; \
        exit 1; \
      }; \
      printf '#!/bin/sh\nPATH="%s/bin:$PATH" exec "%s/bin/%s" "$@"\n' \
        "$ACP_NODE_DIR" "$ACP_NODE_DIR" "$bin" \
        > "$ACP_WRAPPER_DIR/$bin"; \
      chmod +x "$ACP_WRAPPER_DIR/$bin"; \
    done; \
    printf '%s\n' $WRAPPER_BINS > "$ACP_NODE_DIR/acp-wrappers.txt"

####################################################################################
# Base image (minimal)
# It includes only the packages required to run the agent server and its Bash
# and Git APIs. Development tools and optional capabilities live in base-image.
####################################################################################
FROM ${BASE_IMAGE} AS base-image-minimal
ARG USERNAME UID GID PORT ENABLE_VSCODE
ARG APT_OPTS="-o Acquire::Retries=5 -o Acquire::http::Timeout=120 -o Acquire::https::Timeout=120 -o Acquire::Retry-Delay=10 -o Acquire::Queue-Mode=access -o Acquire::Pipeline-Depth=0"
ENV OH_ENABLE_VSCODE=${ENABLE_VSCODE}

ARG OPENHANDS_BUILD_GIT_SHA=unknown
ARG OPENHANDS_BUILD_GIT_REF=unknown
ENV OPENHANDS_BUILD_GIT_SHA=${OPENHANDS_BUILD_GIT_SHA}
ENV OPENHANDS_BUILD_GIT_REF=${OPENHANDS_BUILD_GIT_REF}

# Install base packages and create user
RUN set -eux; \
    # Install base packages across the most common package managers, since
    # benchmark base images aren't always Debian-based. `tini` comes from the
    # distro on apt/apk; the rpm/zypper families have no tini in their base
    # repos, so those paths fall through to the static-binary install below.
    # Every path must end with a working `tini` on PATH, because the ENTRYPOINT
    # of this image invokes it unconditionally.
    if command -v apt-get >/dev/null 2>&1; then \
        for attempt in 1 2 3 4 5; do \
            apt-get ${APT_OPTS} update \
                && apt-get ${APT_OPTS} install -y --no-install-recommends \
                    bash ca-certificates git tini tmux \
                && break; \
            if [ "$attempt" = 5 ]; then echo "apt failed after 5 attempts" >&2; exit 1; fi; \
            echo "apt attempt $attempt failed; retrying in 30s" >&2; sleep 30; \
        done; \
        rm -rf /var/lib/apt/lists/*; \
    elif command -v apk >/dev/null 2>&1; then \
        apk add --no-cache bash ca-certificates git shadow tini tmux; \
    elif command -v microdnf >/dev/null 2>&1; then \
        microdnf install -y bash ca-certificates curl git shadow-utils tmux; \
        microdnf clean all; \
    elif command -v dnf >/dev/null 2>&1; then \
        dnf install -y bash ca-certificates curl git shadow-utils tmux; \
        dnf clean all; \
    elif command -v yum >/dev/null 2>&1; then \
        yum install -y bash ca-certificates curl git shadow-utils tmux; \
        yum clean all; \
    elif command -v zypper >/dev/null 2>&1; then \
        zypper --non-interactive install --no-recommends \
            bash ca-certificates curl git shadow tmux; \
        zypper clean --all; \
    else \
        echo "Unsupported base image: no known package manager found" >&2; \
        exit 1; \
    fi; \
    # Static tini fallback for the package managers that don't ship it. Pinned
    # to a release-published sha256 per arch, mirroring the Node payload above.
    if ! command -v tini >/dev/null 2>&1; then \
        ARCH=$(uname -m); \
        case "$ARCH" in \
          x86_64|amd64) TARCH=amd64; TINI_SHA256=c5b0666b4cb676901f90dfcb37106783c5fe2077b04590973b885950611b30ee;; \
          aarch64|arm64) TARCH=arm64; TINI_SHA256=eae1d3aa50c48fb23b8cbdf4e369d0910dfc538566bfd09df89a774aa84a48b9;; \
          *) echo "Unsupported architecture for tini: '$ARCH'" >&2; exit 1;; \
        esac; \
        curl -fsSL --retry 5 --retry-delay 2 --retry-connrefused --retry-all-errors \
            "https://github.com/krallin/tini/releases/download/v0.19.0/tini-static-${TARCH}" \
            -o /usr/local/bin/tini; \
        echo "$TINI_SHA256  /usr/local/bin/tini" | sha256sum -c -; \
        chmod 755 /usr/local/bin/tini; \
    fi; \
    # Fail the build rather than ship an image whose ENTRYPOINT cannot exec.
    tini --version; \
    grep -Eq "^[^:]*:[^:]*:${GID}:" /etc/group || groupadd -g "${GID}" "${USERNAME}"; \
    grep -Eq "^${USERNAME}:" /etc/passwd || \
        useradd -m -u "${UID}" -g "${GID}" -s /bin/bash "${USERNAME}"; \
    mkdir -p /workspace/project; \
    chown -R "${USERNAME}:${USERNAME}" /workspace

# Install the ACP servers selected by INSTALL_ACP_PROVIDERS (see the stage above).
# The payload itself (Node.js 24 + the ACP npm packages, under $ACP_NODE_DIR) is
# built once in the acp-providers stage above, independent of BASE_IMAGE, and
# copied in here so the layer is byte-identical across every base image it lands
# on. Only the compatibility probe below runs against the real BASE_IMAGE.
#
# Node.js 24 lives at a dedicated prefix so ACP packages get a modern runtime
# WITHOUT overwriting the repo-specific Node.js that test suites depend on.
# SWE-bench images ship NVM/apt-managed Node 8-14 which cannot run ACP packages.
ENV ACP_NODE_DIR=/acp-node
COPY --from=acp-providers /acp-node /acp-node
COPY --from=acp-providers /opt/acp-wrappers/. /usr/local/bin/

# This probe is best-effort: SWE-Bench Pro base images come from many distros
# and some have an old glibc (or use musl) that cannot run the upstream Node 24
# glibc build. The payload above was built and sha256-verified against a fixed,
# glibc-modern stage, so a failure here means "incompatible with this specific
# BASE_IMAGE", not "the ACP install failed". When that happens we remove the
# copied payload and wrappers so the rest of the build (and non-ACP agents)
# still work, rather than leaving binaries in place that cannot execute. The
# wrapper names come from the manifest the acp-providers stage wrote, so this
# tracks INSTALL_ACP_PROVIDERS instead of a list that goes stale per provider.
RUN if ! "$ACP_NODE_DIR/bin/node" --version >/dev/null 2>&1; then \
      echo "Warning: ACP Node 24 runtime is not compatible with this base image (likely older glibc or musl libc); ACP agents will not be available" >&2; \
      if [ -f "$ACP_NODE_DIR/acp-wrappers.txt" ]; then \
        while read -r bin; do rm -f "/usr/local/bin/$bin"; done \
          < "$ACP_NODE_DIR/acp-wrappers.txt"; \
      fi; \
      rm -rf "$ACP_NODE_DIR"/*; \
    fi

# Configure Claude Code managed settings for headless operation:
# Allow all tool permissions (no human in the loop to approve).
RUN mkdir -p /etc/claude-code && \
    echo '{"permissions":{"allow":["Edit","Read","Bash"]}}' > /etc/claude-code/managed-settings.json

USER ${USERNAME}
WORKDIR /
# Locale settings required for libtmux to work with PyInstaller builds
ENV LC_ALL=C.UTF-8
ENV LANG=C.UTF-8
ENV LOG_JSON=true
# The ACP CLIs run without the user's host home here, so OpenHands supplies the
# managed skill catalog they cannot read for themselves (#4019).
ENV OH_ACP_SKILL_SOURCING=openhands_managed
EXPOSE ${PORT}

####################################################################################
# Base image (full)
# It includes additional Docker, browser, and VSCode Web.
####################################################################################
FROM base-image-minimal AS base-image
ARG USERNAME
ARG INSTALL_CAPABILITIES
ARG APT_OPTS="-o Acquire::Retries=5 -o Acquire::http::Timeout=120 -o Acquire::https::Timeout=120 -o Acquire::Retry-Delay=10 -o Acquire::Queue-Mode=access -o Acquire::Pipeline-Depth=0"

USER root

# Full images are general-purpose development environments. Keep compilers,
# package/repository helpers, and command-line utilities out of binary-minimal.
RUN set -eux; \
    if command -v apt-get >/dev/null 2>&1; then \
        for attempt in 1 2 3 4 5; do \
            apt-get ${APT_OPTS} update \
                && apt-get ${APT_OPTS} install -y --no-install-recommends \
                    apt-transport-https apt-utils build-essential coreutils curl \
                    findutils gnupg grep jq lsb-release procps sed sudo tar util-linux \
                    wget xz-utils \
                && break; \
            if [ "$attempt" = 5 ]; then echo "apt failed after 5 attempts" >&2; exit 1; fi; \
            echo "apt attempt $attempt failed; retrying in 30s" >&2; sleep 30; \
        done; \
        rm -rf /var/lib/apt/lists/*; \
    elif command -v apk >/dev/null 2>&1; then \
        apk add --no-cache \
            build-base coreutils curl findutils gnupg grep jq procps sudo tar \
            util-linux wget xz; \
    elif command -v microdnf >/dev/null 2>&1; then \
        microdnf install -y \
            coreutils curl findutils gcc gcc-c++ gnupg2 grep jq make procps-ng \
            sed sudo tar util-linux wget xz; \
        microdnf clean all; \
    elif command -v dnf >/dev/null 2>&1; then \
        dnf install -y \
            coreutils curl findutils gcc gcc-c++ gnupg2 grep jq make procps-ng \
            sed sudo tar util-linux wget xz; \
        dnf clean all; \
    elif command -v yum >/dev/null 2>&1; then \
        yum install -y \
            coreutils curl findutils gcc gcc-c++ gnupg2 grep jq make procps-ng \
            sed sudo tar util-linux wget xz; \
        yum clean all; \
    elif command -v zypper >/dev/null 2>&1; then \
        zypper --non-interactive install --no-recommends \
            coreutils curl findutils gcc gcc-c++ gpg2 grep jq make procps sed \
            sudo tar util-linux wget xz; \
        zypper clean --all; \
    fi; \
    usermod -aG sudo "${USERNAME}" 2>/dev/null || true; \
    echo "${USERNAME} ALL=(ALL) NOPASSWD:ALL" >> /etc/sudoers

# Keep uv as part of the full development environment, but not binary-minimal.
COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /uvx /bin/

# Fail fast on a typo'd capability name before spending any time on the
# installs below (each block only checks for ITS OWN keyword's presence, so
# an unrecognized one would otherwise be silently ignored rather than erroring).
RUN set -eux; \
    for capability in $(echo "$INSTALL_CAPABILITIES" | tr ',' ' '); do \
      case "$capability" in \
        vscode|browser|docker) ;; \
        *) echo "Unknown capability '$capability' in INSTALL_CAPABILITIES" \
             "(expected one of: vscode, browser, docker)" >&2; exit 1;; \
      esac; \
    done

# --- VSCode Web ---
ENV EDITOR=code \
    VISUAL=code \
    GIT_EDITOR="code --wait" \
    CODE_SERVER_ROOT=/openhands/.code-server
# code-server release pins are normally refreshed by the scheduled
# update-version-pins workflow. Keep the two per-architecture digests
# together with the version, and keep this as the single pinned copy; a CI
# guard test fails if the version or either digest shape drifts.
ARG CODE_SERVER_VERSION="4.149.0"
ARG CODE_SERVER_AMD64_SHA256=2a6afc1696d11214b03ac6114e7a46e87d6454efb022f9d5bee4d1fd10e510c1
ARG CODE_SERVER_ARM64_SHA256=f9b22c68c3a6a4ecacd06ff6ad800f2913af33c6c87dfa5715f0b54fedbc7067
# code-server's bundled Node must stay at or above the version that fixed
# the Brotli decoder overflow (CVE-2026-111497) and the 19 CVEs in
# CERTFR-2026-AVI-1531. This is a floor, not an exact pin, so upstream patch
# bumps do not churn the image build.
ARG CODE_SERVER_NODE_MIN_VERSION=24.22.3
# Official Node builds used to replace the editor's bundled Node while the
# bundled copy is below the floor above. Raise the floor and its digests
# together, and keep it at or above the node-runtime stage pin (a guard
# test checks both). Digests are the linux 64-bit tarballs listed in
# nodejs.org/dist/v${CODE_SERVER_NODE_MIN_VERSION}/SHASUMS256.txt.
ARG CODE_SERVER_NODE_AMD64_SHA256=061ec3e3062115705b56b51fa9cc330ab50d34b6969387d4e4b1a50c6809acc2
ARG CODE_SERVER_NODE_ARM64_SHA256=261af2af250dfd7e9f25cf151d1b2713a0adf8f10a9ad116c4947f68627affe8
# Minimum undici the editor may ship with (7.29.1 in 4.145.0 is vulnerable
# to CVE-2026-109383, CVE-2026-109829, CVE-2026-109869, CVE-2026-87018).
# If the bundled copy is below this floor it is replaced with exactly this
# version from the npm registry; once code-server ships at or above it,
# the replacement is skipped and only the floor check remains.
ARG CODE_SERVER_UNDICI_MIN_VERSION=7.30.1
ARG CODE_SERVER_UNDICI_SHA256=c98bd3881137c11341e8be8d2ec509ebf973b6f8b36d0a4c6d2afcda15e0d712
RUN set -eux; \
    case ",$INSTALL_CAPABILITIES," in \
      *,vscode,*) ;; \
      *) echo "INSTALL_CAPABILITIES excludes vscode; skipping code-server"; exit 0;; \
    esac; \
    CODE_SERVER_NODE="${CODE_SERVER_ROOT}/lib/node"; \
    case "$(uname -m)" in \
      x86_64) arch=amd64; sha256="${CODE_SERVER_AMD64_SHA256}"; \
              node_arch=x64; node_sha256="${CODE_SERVER_NODE_AMD64_SHA256}";; \
      aarch64) arch=arm64; sha256="${CODE_SERVER_ARM64_SHA256}"; \
               node_arch=arm64; node_sha256="${CODE_SERVER_NODE_ARM64_SHA256}";; \
      *) echo "Unsupported code-server architecture" >&2; exit 1;; \
    esac; \
    curl -fsSL --retry 5 --retry-delay 2 --retry-connrefused --retry-all-errors \
        -o /tmp/code-server.tar.gz "https://github.com/coder/code-server/releases/download/v${CODE_SERVER_VERSION}/code-server-${CODE_SERVER_VERSION}-linux-${arch}.tar.gz"; \
    echo "${sha256}  /tmp/code-server.tar.gz" | sha256sum -c -; \
    mkdir -p "${CODE_SERVER_ROOT}"; \
    tar -xzf /tmp/code-server.tar.gz -C "${CODE_SERVER_ROOT}" --strip-components=1; \
    rm /tmp/code-server.tar.gz; \
    cp "${CODE_SERVER_ROOT}/lib/vscode/bin/remote-cli/code-server" "${CODE_SERVER_ROOT}/lib/vscode/bin/remote-cli/code"; \
    BUNDLED_NODE_VERSION=$("${CODE_SERVER_NODE}" --version | sed 's/^v//'); \
    # Self-retiring Node floor: replace the bundled binary only while it is
    # below CODE_SERVER_NODE_MIN_VERSION, the way the undici block below
    # replaces a vulnerable bundled copy. Once code-server ships at or above
    # the floor, the download is skipped and only the check remains.
    if [ "$(printf '%s\n%s\n' "${CODE_SERVER_NODE_MIN_VERSION}" "${BUNDLED_NODE_VERSION}" | sort -V | head -n1)" != "${CODE_SERVER_NODE_MIN_VERSION}" ]; then \
        NODE_TMP=$(mktemp -d); \
        curl -fsSL --retry 5 --retry-delay 2 --retry-connrefused --retry-all-errors \
            -o "${NODE_TMP}/node.tar.gz" "https://nodejs.org/dist/v${CODE_SERVER_NODE_MIN_VERSION}/node-v${CODE_SERVER_NODE_MIN_VERSION}-linux-${node_arch}.tar.gz"; \
        echo "${node_sha256}  ${NODE_TMP}/node.tar.gz" | sha256sum -c -; \
        tar -xzf "${NODE_TMP}/node.tar.gz" -C "${NODE_TMP}" --strip-components=2 \
            "node-v${CODE_SERVER_NODE_MIN_VERSION}-linux-${node_arch}/bin/node"; \
        # The editor's native add-ons (node-pty, @parcel/watcher, ...) load
        # only under the Node ABI they were compiled for. A replacement from
        # another major would pass the floor check and break VS Code
        # terminals at runtime, so refuse it here; move CODE_SERVER_VERSION
        # to a release built on that major instead.
        BUNDLED_NODE_ABI=$("${CODE_SERVER_NODE}" -p process.versions.modules); \
        REPLACEMENT_NODE_ABI=$("${NODE_TMP}/node" -p process.versions.modules); \
        if [ "${BUNDLED_NODE_ABI}" != "${REPLACEMENT_NODE_ABI}" ]; then \
            echo "Node ${CODE_SERVER_NODE_MIN_VERSION} (ABI ${REPLACEMENT_NODE_ABI}) cannot replace code-server's bundled Node ${BUNDLED_NODE_VERSION} (ABI ${BUNDLED_NODE_ABI})" >&2; \
            exit 1; \
        fi; \
        cp "${NODE_TMP}/node" "${CODE_SERVER_NODE}"; \
        rm -rf "${NODE_TMP}"; \
        BUNDLED_NODE_VERSION=$("${CODE_SERVER_NODE}" --version | sed 's/^v//'); \
    fi; \
    if [ "$(printf '%s\n%s\n' "${CODE_SERVER_NODE_MIN_VERSION}" "${BUNDLED_NODE_VERSION}" | sort -V | head -n1)" != "${CODE_SERVER_NODE_MIN_VERSION}" ]; then \
        echo "code-server bundled Node ${BUNDLED_NODE_VERSION} is below required floor ${CODE_SERVER_NODE_MIN_VERSION}" >&2; \
        exit 1; \
    fi; \
    # Self-retiring undici floor: replace the bundled copy only while it
    # is below CODE_SERVER_UNDICI_MIN_VERSION. The refresh workflow that
    # bumps CODE_SERVER_VERSION does not need to know this block exists.
    UNDICI_BUNDLED=$("${CODE_SERVER_NODE}" -p "try{require('${CODE_SERVER_ROOT}/lib/vscode/node_modules/undici/package.json').version}catch(e){''}"); \
    if [ "$(printf '%s\n%s\n' "${CODE_SERVER_UNDICI_MIN_VERSION}" "${UNDICI_BUNDLED}" | sort -V | head -n1)" != "${CODE_SERVER_UNDICI_MIN_VERSION}" ]; then \
        UNDICI_TMP=$(mktemp -d); \
        wget -qO "${UNDICI_TMP}/undici.tgz" "https://registry.npmjs.org/undici/-/undici-${CODE_SERVER_UNDICI_MIN_VERSION}.tgz"; \
        echo "${CODE_SERVER_UNDICI_SHA256}  ${UNDICI_TMP}/undici.tgz" | sha256sum -c -; \
        tar -xzf "${UNDICI_TMP}/undici.tgz" -C "${UNDICI_TMP}"; \
        test "$("${CODE_SERVER_NODE}" -p "require('${UNDICI_TMP}/package/package.json').version")" = "${CODE_SERVER_UNDICI_MIN_VERSION}"; \
        rm -rf "${CODE_SERVER_ROOT}/lib/vscode/node_modules/undici"; \
        mkdir -p "${CODE_SERVER_ROOT}/lib/vscode/node_modules/undici"; \
        tar -cf - -C "${UNDICI_TMP}/package" . | tar -xf - -C "${CODE_SERVER_ROOT}/lib/vscode/node_modules/undici"; \
        rm -rf "${UNDICI_TMP}"; \
    fi; \
    UNDICI_INSTALLED=$("${CODE_SERVER_NODE}" -p "require('${CODE_SERVER_ROOT}/lib/vscode/node_modules/undici/package.json').version"); \
    if [ "$(printf '%s\n%s\n' "${CODE_SERVER_UNDICI_MIN_VERSION}" "${UNDICI_INSTALLED}" | sort -V | head -n1)" != "${CODE_SERVER_UNDICI_MIN_VERSION}" ]; then \
        echo "code-server undici ${UNDICI_INSTALLED} is below required floor ${CODE_SERVER_UNDICI_MIN_VERSION}" >&2; \
        exit 1; \
    fi; \
    chown -R ${USERNAME}:${USERNAME} "${CODE_SERVER_ROOT}"

# This bind mount builds the builder stage even when vscode is excluded.
RUN --mount=type=bind,from=builder,source=/agent-server/openhands-agent-server/openhands/agent_server/vscode_extensions,target=/tmp/vscode_extensions \
    set -eux; \
    case ",$INSTALL_CAPABILITIES," in \
      *,vscode,*) ;; \
      *) exit 0;; \
    esac; \
    cp -r /tmp/vscode_extensions/. "${CODE_SERVER_ROOT}/lib/vscode/extensions/"; \
    chown -R ${USERNAME}:${USERNAME} "${CODE_SERVER_ROOT}/lib/vscode/extensions"

# --- Docker ---
# Pin the executable to include the x/net fix for CVE-2026-78669.
ARG BUILDX_VERSION=0.39.0
ARG BUILDX_AMD64_SHA256=5fb31a097304fbf6dd4038649a0decf32c2b9510e4047acd7d68b9d700c46194
ARG BUILDX_ARM64_SHA256=722cdcdfdd6f3fb943fa1ba75102d057feb18ba72aab93b1b0a8cf2b2b48a25f
RUN set -eux; \
    case ",$INSTALL_CAPABILITIES," in \
      *,docker,*) ;; \
      *) echo "INSTALL_CAPABILITIES excludes docker; skipping Docker Engine"; exit 0;; \
    esac; \
    \
    # Determine OS type and install Docker accordingly
    if grep -q "ubuntu" /etc/os-release; then \
        # Handle Ubuntu
        install -m 0755 -d /etc/apt/keyrings; \
        curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc; \
        chmod a+r /etc/apt/keyrings/docker.asc; \
        echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(lsb_release -cs) stable" | tee /etc/apt/sources.list.d/docker.list > /dev/null; \
    else \
        # Handle Debian
        install -m 0755 -d /etc/apt/keyrings; \
        curl -fsSL https://download.docker.com/linux/debian/gpg -o /etc/apt/keyrings/docker.asc; \
        chmod a+r /etc/apt/keyrings/docker.asc; \
        echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/debian bookworm stable" | tee /etc/apt/sources.list.d/docker.list > /dev/null; \
    fi; \
    # Install Docker Engine, containerd, and Docker Compose
    for attempt in 1 2 3 4 5; do \
        apt-get ${APT_OPTS} update \
            && apt-get ${APT_OPTS} install -y docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin \
            && break; \
        if [ "$attempt" = 5 ]; then echo "apt failed after 5 attempts" >&2; exit 1; fi; \
        echo "apt attempt $attempt failed; retrying in 30s" >&2; sleep 30; \
    done; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*; \
    \
    # Configure Docker daemon with MTU 1450 to prevent packet fragmentation issues
    mkdir -p /etc/docker; \
    echo '{"mtu": 1450}' > /etc/docker/daemon.json

# Replace the apt-provided plugin in place so no vulnerable duplicate remains.
RUN set -eux; \
    case ",$INSTALL_CAPABILITIES," in \
      *,docker,*) ;; \
      *) echo "INSTALL_CAPABILITIES excludes docker; skipping Buildx"; exit 0;; \
    esac; \
    case "$(dpkg --print-architecture)" in \
      amd64) buildx_arch=amd64; buildx_sha256="$BUILDX_AMD64_SHA256" ;; \
      arm64) buildx_arch=arm64; buildx_sha256="$BUILDX_ARM64_SHA256" ;; \
      *) echo "Unsupported Buildx architecture" >&2; exit 1 ;; \
    esac; \
    curl -fsSL --retry 5 --retry-delay 2 --retry-all-errors "https://github.com/docker/buildx/releases/download/v${BUILDX_VERSION}/buildx-v${BUILDX_VERSION}.linux-${buildx_arch}" -o /tmp/docker-buildx; \
    echo "$buildx_sha256  /tmp/docker-buildx" | sha256sum -c -; \
    install -m 0755 /tmp/docker-buildx /usr/libexec/docker/cli-plugins/docker-buildx; \
    rm /tmp/docker-buildx

# --- GitHub CLI ---
RUN set -eux; \
    mkdir -p -m 755 /etc/apt/keyrings; \
    wget -nv -O /etc/apt/keyrings/githubcli-archive-keyring.gpg \
        https://cli.github.com/packages/githubcli-archive-keyring.gpg; \
    chmod go+r /etc/apt/keyrings/githubcli-archive-keyring.gpg; \
    echo "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
        > /etc/apt/sources.list.d/github-cli.list; \
    for attempt in 1 2 3 4 5; do \
        apt-get ${APT_OPTS} update \
            && apt-get ${APT_OPTS} install -y gh \
            && break; \
        if [ "$attempt" = 5 ]; then echo "apt failed after 5 attempts" >&2; exit 1; fi; \
        echo "apt attempt $attempt failed; retrying in 30s" >&2; sleep 30; \
    done; \
    apt-get clean; \
    rm -rf /var/lib/apt/lists/*

# --- Browser ---
# Chromium for BrowserToolSet. Selected by the `browser` capability.
ENV CHROME_BIN=/usr/bin/chromium \
    PUPPETEER_EXECUTABLE_PATH=/usr/bin/chromium \
    CHROMIUM_FLAGS="--no-sandbox --disable-dev-shm-usage --disable-gpu"

# CHROME_BIN/PUPPETEER_EXECUTABLE_PATH above are declared unconditionally
# regardless of which capabilities are selected. Nothing in this repo trusts
# them as an availability signal — browser_use's chromium detection
# (openhands-tools/openhands/tools/browser_use/impl.py) does its own filesystem
# probe of standard install paths — so when `browser` is excluded these simply
# point at a path that doesn't exist, rather than causing a false "available"
# signal downstream.
RUN set -eux; \
    case ",$INSTALL_CAPABILITIES," in \
      *,browser,*) \
        for attempt in 1 2 3 4 5; do \
          apt-get ${APT_OPTS} update \
            && apt-get ${APT_OPTS} install -y --no-install-recommends \
              "$(if grep -q "ubuntu" /etc/os-release; then echo "chromium-browser"; else echo "chromium"; fi)" \
            && break; \
          if [ "$attempt" = 5 ]; then echo "apt failed after 5 attempts" >&2; exit 1; fi; \
          echo "apt attempt $attempt failed; retrying in 30s" >&2; sleep 30; \
        done; \
        apt-get clean; rm -rf /var/lib/apt/lists/*; \
        ;; \
    esac

USER ${USERNAME}
WORKDIR /
ENV LOG_JSON=true
# The ACP CLIs run without the user's host home here, so OpenHands supplies the
# managed skill catalog they cannot read for themselves (#4019).
ENV OH_ACP_SKILL_SOURCING=openhands_managed
EXPOSE ${PORT}


####################################################################################
####################################################################################
# Build Targets
####################################################################################
####################################################################################

############################
# Target A: source
# Local dev and debugging mode: copy source + venv from builder
############################
FROM base-image AS source
ARG USERNAME
COPY --chown=${USERNAME}:${USERNAME} --from=builder /agent-server /agent-server
ENTRYPOINT ["tini", "--", "/agent-server/.venv/bin/python", "-m", "openhands.agent_server"]

FROM base-image-minimal AS source-minimal
ARG USERNAME
COPY --chown=${USERNAME}:${USERNAME} --from=builder /agent-server /agent-server
ENTRYPOINT ["tini", "--", "/agent-server/.venv/bin/python", "-m", "openhands.agent_server"]

############################
# Target B: binary-runtime
# Production mode: build the binary inside Docker and copy it in.
# NOTE: no support for external artifact contexts anymore.
############################
FROM base-image AS binary
ARG USERNAME

COPY --chown=${USERNAME}:${USERNAME} --from=binary-builder /agent-server/dist/openhands-agent-server /opt/openhands-agent-server
USER root
RUN ln -s /opt/openhands-agent-server/openhands-agent-server /usr/local/bin/openhands-agent-server
USER ${USERNAME}
# Fix library path to use system GCC libraries instead of bundled ones
ENV LD_LIBRARY_PATH=/usr/lib/aarch64-linux-gnu:/usr/lib:/usr/lib/x86_64-linux-gnu:$LD_LIBRARY_PATH
ENTRYPOINT ["tini", "--", "/usr/local/bin/openhands-agent-server"]

FROM base-image-minimal AS binary-minimal
ARG USERNAME
COPY --chown=${USERNAME}:${USERNAME} --from=binary-builder /agent-server/dist/openhands-agent-server /opt/openhands-agent-server
USER root
RUN ln -s /opt/openhands-agent-server/openhands-agent-server /usr/local/bin/openhands-agent-server
USER ${USERNAME}
# Fix library path to use system GCC libraries instead of bundled ones
ENV LD_LIBRARY_PATH=/usr/lib/aarch64-linux-gnu:/usr/lib:/usr/lib/x86_64-linux-gnu:$LD_LIBRARY_PATH
ENTRYPOINT ["tini", "--", "/usr/local/bin/openhands-agent-server"]
