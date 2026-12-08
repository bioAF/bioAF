#!/usr/bin/env bash
# Runs tests/integration/crypto_diagnostics_delivery.sh on a real Linux Docker host from any machine with Docker
# (dec-sec step 01). A release install needs a Linux daemon whose bind mounts keep their owner, which Docker
# Desktop does not provide. This starts a fresh, labeled Docker-in-Docker container (empty data root), installs
# the shell tools the release and the harness use, clones this checkout at HEAD into an unprivileged operator
# account there, and runs the harness as that account against the inner daemon. Ports 80/443 and every volume
# stay inside the container; the fixture lifecycle removes it, its volumes and network, and verifies that.
#
#   tests/integration/crypto_diagnostics_delivery_linux.sh v2026.12.15
set -euo pipefail

OLD_TAG="${1:-v2026.12.15}"
REPO="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
COMMIT="$(git -C "$REPO" rev-parse HEAD)"
BATS_TEST_DIRNAME="$REPO/tests/shell"
# shellcheck source-path=SCRIPTDIR source=../shell/crypto_fixture.bash
source "$REPO/tests/shell/crypto_fixture.bash"

crypto_fixture_begin
crypto_require_images dind
trap 'crypto_fixture_end || { echo "FAIL: the Linux host container was not fully removed" >&2; exit 1; }' EXIT

net="$(crypto_network delivery)"
crypto_dind linux containerd connected "$net" -v "$REPO:/src:ro"
host="linux-$CRYPTO_RUN_ID"

echo "=== Preparing the Linux host (Alpine dind, Docker $(docker exec "$host" docker version --format '{{.Server.Version}}'))"
docker exec "$host" sh -ec '
    apk add --no-cache -q bash git python3 perl-utils curl openssl coreutils findutils grep sed procps util-linux shadow >/dev/null
    adduser -D -s /bin/bash operator
    docker compose version >/dev/null'

echo "=== Running the delivery harness as an unprivileged operator at $COMMIT"
docker exec -u operator -e DOCKER_HOST=tcp://127.0.0.1:2375 -e HOME=/home/operator -e TMPDIR=/home/operator/tmp "$host" bash -ec '
    mkdir -p "$TMPDIR"  # under home, like a real install: the release sets POSIX ACLs on its shared directories
    git config --global --add safe.directory /src
    git config --global advice.detachedHead false
    git clone -q /src "$HOME/bioAF"
    cd "$HOME/bioAF"
    git checkout -q "$1"
    tests/integration/crypto_diagnostics_delivery.sh "$2"' _ "$COMMIT" "$OLD_TAG"
