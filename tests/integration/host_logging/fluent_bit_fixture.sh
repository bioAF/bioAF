#!/usr/bin/env bash
# The EC2 host collector against the synthetic corpus: the digest-pinned AWS for Fluent Bit image with the committed
# host configuration, fed by the real Docker daemon's fluentd logging driver over a Unix socket, with local capture
# and no cloud access (plan step 12, host fixture). Runs in a disposable privileged Docker-in-Docker container.
#
#   tests/integration/host_logging/fluent_bit_fixture.sh [EVIDENCE_DIR]
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO="$(cd "$HERE/../../.." && pwd)"
EVIDENCE="${1:-}"
# The collector image by digest, from its one definition (backend/app/log_collector.json).
FLUENT_BIT_IMAGE="$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["image"])' "$REPO/backend/app/log_collector.json")"
DIND_IMAGE="docker@sha256:2e5afaf0dca61bfd7da2939d4d446772b9fdcd2f9da0d18a4613d4a454dfb30c"  # docker:29-dind
BUSYBOX_IMAGE="busybox@sha256:5b0da975d434fb4475a57a353c505122dffbe8b066b7414a3a4391e20bc41028"  # busybox:1.37
INSTALLATION="aws-123456789012-us-west-1"

command -v docker >/dev/null || { echo "docker is required" >&2; exit 1; }
work="$(mktemp -d "${TMPDIR:-/tmp}/bioaf-fluent-bit-fixture.XXXXXX")"
name="bioaf-fluent-bit-fixture-$$"
cleanup() { docker rm -f "$name" >/dev/null 2>&1 || true; rm -rf "$work"; }
trap cleanup EXIT

mkdir -p "$work/images" "$work/work"
docker pull -q "$FLUENT_BIT_IMAGE" >/dev/null
docker pull -q "$BUSYBOX_IMAGE" >/dev/null
docker save -o "$work/images/fluent-bit.tar" "$FLUENT_BIT_IMAGE"
docker save -o "$work/images/busybox.tar" "$BUSYBOX_IMAGE"
python3 "$HERE/fluent_bit_check.py" prepare "$work/work" "$INSTALLATION"

docker run -d --privileged --name "$name" -v "$REPO":/repo:ro -v "$work/images":/images:ro -v "$work/work":/work \
    -v "$HERE":/fixture:ro "$DIND_IMAGE" >/dev/null
docker exec "$name" sh /fixture/fluent_bit_inside.sh "$FLUENT_BIT_IMAGE" "$BUSYBOX_IMAGE" "$INSTALLATION"
status=0
python3 "$HERE/fluent_bit_check.py" check "$work/work" "$INSTALLATION" > "$work/result.json" || status=$?
cat "$work/result.json"
if [ -n "$EVIDENCE" ]; then mkdir -p "$EVIDENCE"; cp "$work/result.json" "$EVIDENCE/fluent-bit.json"; fi
[ "$status" -eq 0 ] || { echo "Fluent Bit fixture failed" >&2; exit 1; }
echo "Fluent Bit fixture passed (aws-for-fluent-bit 3.6.0)"
