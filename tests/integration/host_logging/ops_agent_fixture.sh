#!/usr/bin/env bash
# The GCE host collector against the synthetic corpus: the pinned Google Cloud Ops Agent package's own config engine
# and log pipeline, in disposable containers, with local capture and no cloud access (plan step 12, host fixture).
#
# Production package selection is unchanged (./bioaf installs the agent from Google's repository); this pins one
# package for the proof: version, Ubuntu release, architecture and checksum below. The package is extracted
# without starting any vendor service. Needs Docker (amd64 containers; emulated on other hosts).
#
#   tests/integration/host_logging/ops_agent_fixture.sh [EVIDENCE_DIR]
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../.." && pwd)"
CACHE="${BIOAF_FIXTURE_CACHE:-${XDG_CACHE_HOME:-$HOME/.cache}/bioaf-fixtures}"
EVIDENCE="${1:-}"

OPS_AGENT_VERSION="2.76.0~ubuntu26.04"
OPS_AGENT_ARCH="amd64"
OPS_AGENT_URL="https://packages.cloud.google.com/apt/pool/google-cloud-ops-agent-resolute-all/google-cloud-ops-agent_2.76.0~ubuntu26.04_amd64_2b7e440796b38e503ab4a680e6d7582d.deb"
OPS_AGENT_SHA256="daaf7e8130414045acc69459c6dc67c1847aaecf7283368ab5cbc2fdec16bc7e"
# Extraction uses the previous LTS: Ubuntu 26.04's tar needs a syscall amd64 emulation lacks. The agent runs on 26.04.
EXTRACT_IMAGE="ubuntu@sha256:541f4bc68ba6724c7bbf055e3f8e9fd1be134f690a5521a22e7904249ed82f09"  # ubuntu:24.04
RUN_IMAGE="ubuntu@sha256:a8417def3fc37c2d8cf513fe69ef871d415a45a27847779fae461c5047710edd"      # ubuntu:26.04

command -v docker >/dev/null || { echo "docker is required" >&2; exit 1; }
mkdir -p "$CACHE"
deb="$CACHE/google-cloud-ops-agent_${OPS_AGENT_VERSION}_${OPS_AGENT_ARCH}.deb"
if [ ! -f "$deb" ] || [ "$(shasum -a 256 "$deb" | cut -d' ' -f1)" != "$OPS_AGENT_SHA256" ]; then
    curl -fsS --max-time 600 -o "$deb.part" "$OPS_AGENT_URL"
    mv "$deb.part" "$deb"
fi
actual="$(shasum -a 256 "$deb" | cut -d' ' -f1)"
[ "$actual" = "$OPS_AGENT_SHA256" ] || { echo "checksum mismatch for the Ops Agent package ($actual)" >&2; exit 1; }

work="$(mktemp -d "${TMPDIR:-/tmp}/bioaf-ops-agent-fixture.XXXXXX")"
name="bioaf-ops-agent-fixture-$$"
cleanup() {
    docker rm -f "$name" >/dev/null 2>&1 || true
    docker run --rm --platform linux/amd64 -v "$work":/w "$EXTRACT_IMAGE" rm -rf /w/agent >/dev/null 2>&1 || true
    rm -rf "$work"
}
trap cleanup EXIT

cp "$deb" "$work/agent.deb"
docker run --rm --platform linux/amd64 -v "$work":/w "$EXTRACT_IMAGE" dpkg-deb -x /w/agent.deb /w/agent

# The agent's processes reach only loopback (the metadata stand-in); the image's own tools come from its archive.
status=0
docker run --rm --name "$name" --platform linux/amd64 \
    -e BIOAF_FIXTURE_DEBUG="${BIOAF_FIXTURE_DEBUG:-}" -v "$work/agent":/agent:ro -v "$REPO":/repo:ro -v "$HERE":/fixture:ro \
    "$RUN_IMAGE" bash -c '
        set -e
        apt-get -qq update >/dev/null && DEBIAN_FRONTEND=noninteractive apt-get -qq install -y --no-install-recommends python3 python3-yaml >/dev/null 2>&1
        mkdir -p /work && BIOAF_REPO=/repo python3 /fixture/ops_agent_inside.py
    ' > "$work/result.json" || status=$?
cat "$work/result.json"
if [ -n "$EVIDENCE" ]; then
    mkdir -p "$EVIDENCE"
    cp "$work/result.json" "$EVIDENCE/ops-agent.json"
fi
if [ "$status" -ne 0 ] || ! grep -q '"result": "pass"' "$work/result.json"; then
    echo "Ops Agent fixture failed" >&2
    exit 1
fi
echo "Ops Agent fixture passed (package ${OPS_AGENT_VERSION} ${OPS_AGENT_ARCH})"
