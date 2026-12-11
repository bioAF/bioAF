#!/usr/bin/env bash
# Run the S7 local proof (candidate_update_from_release.sh) inside the pinned docker:dind image as a non-root operator
# (dec-sec step 05). Use it on macOS, where Docker Desktop presents bind mounts as owned by UID 0 and the released
# backend-init refuses that, or anywhere the host should stay untouched.
#
#   tests/integration/candidate_update_in_dind.sh <source tag> <staged candidate dir> <evidence file>
#
# Starts a privileged, labeled dind container (tests/shell/fixtures/crypto/images/dind.ref), adds bash, git and python3,
# creates the operator `op` (UID 1000, docker group), clones this repository's committed HEAD inside the container (a
# clone, not a bind mount, so files have real owners) and copies the staged candidate in. The work directory is on the
# container's overlay filesystem because its /tmp is a tmpfs without ACL support, which the released backend-init
# needs. Writes the proof's evidence to <evidence file> and removes the container on every exit.
set -euo pipefail

TAG="${1:?usage: candidate_update_in_dind.sh <source tag> <staged dir> <evidence file>}"
STAGED="$(cd "${2:?staged candidate directory required}" && pwd)"
EVIDENCE="${3:?evidence file required}"
REPO="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
DIND="$(tr -d '[:space:]' < "$REPO/tests/shell/fixtures/crypto/images/dind.ref")"
NAME="bioaf-s7-$$"

cleanup() { docker rm -f -v "$NAME" >/dev/null 2>&1 || true; }
trap cleanup EXIT

docker run -d --privileged --name "$NAME" --label bioaf.test.owner=dec-sec-05 \
    -v "$REPO:/src:ro" -v "$STAGED:/candidate:ro" "$DIND" >/dev/null
for _ in $(seq 1 30); do
    docker exec "$NAME" docker info >/dev/null 2>&1 && break
    sleep 2
done
docker exec "$NAME" sh -ec '
    apk add -q bash git python3 curl openssl coreutils findutils grep sed util-linux >/dev/null
    addgroup -S docker 2>/dev/null || true
    adduser -D -u 1000 op && addgroup op docker
    chgrp docker /var/run/docker.sock'
docker exec "$NAME" su op -c '
    set -e
    git config --global --add safe.directory "*"
    git config --global user.name "S7 proof" && git config --global user.email "s7-proof@example.com"
    mkdir -p ~/work && git clone -q /src ~/repo && cp -r /candidate ~/candidate
    cd ~/repo && TMPDIR=~/work tests/integration/candidate_update_from_release.sh "'"$TAG"'" ~/candidate ~/evidence.txt'
docker exec "$NAME" cat /home/op/evidence.txt > "$EVIDENCE"
