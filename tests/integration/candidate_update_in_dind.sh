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
# needs. The container is created and removed through the verified fixture lifecycle (tests/shell/crypto_fixture.bash):
# labeled with this run, stale leftovers of ended runs removed first, and everything labeled with the run removed and
# verified gone on every exit. The proof's evidence and install log (<evidence file>.install.log) are copied out
# whatever happened, then the evidence ends with one "cleanup:" line. A failed or unverified cleanup fails the run even
# when the proof passed.
set -euo pipefail

TAG="${1:?usage: candidate_update_in_dind.sh <source tag> <staged dir> <evidence file>}"
STAGED="$(cd "${2:?staged candidate directory required}" && pwd)"
EVIDENCE="${3:?evidence file required}"
# The evidence destination must be writable before anything is created: a failure to record must never be what keeps
# a privileged container from being removed.
if ! { [ -d "$(dirname "$EVIDENCE")" ] && [ -w "$(dirname "$EVIDENCE")" ] && : >> "$EVIDENCE"; } 2>/dev/null; then
    echo "The evidence file $EVIDENCE cannot be written; nothing was started." >&2
    exit 2
fi
REPO="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
DIND="$(tr -d '[:space:]' < "$REPO/tests/shell/fixtures/crypto/images/dind.ref")"

# shellcheck source-path=SCRIPTDIR source=../shell/crypto_fixture.bash
source "$REPO/tests/shell/crypto_fixture.bash"
CRYPTO_OWNER="dec-sec-05-s7" # read by crypto_fixture.bash
export CRYPTO_OWNER
crypto_fixture_begin
NAME="bioaf-s7-$CRYPTO_RUN_ID"
labels=()
while IFS= read -r line; do labels+=("$line"); done < <(crypto_labels)

copy_out() {
    local log
    { docker exec "$NAME" cat /home/op/evidence.txt > "$EVIDENCE"; } 2>/dev/null ||
        { echo "proof evidence: not produced" > "$EVIDENCE"; } 2>/dev/null || return 1
    log="$(docker exec "$NAME" find /home/op/work -maxdepth 2 -name install.log 2>/dev/null | head -1)" || log=""
    [ -z "$log" ] || { docker exec "$NAME" cat "$log" > "$EVIDENCE.install.log"; } 2>/dev/null || true
}

# Cleanup is unconditional: nothing before crypto_fixture_end can stop it, and a failure to record is reported, not
# allowed to skip removal.
finish() {
    local status=$? recorded=1 line
    trap - EXIT
    set +e
    copy_out || recorded=0
    if crypto_fixture_end; then
        line="cleanup: passed (run $CRYPTO_RUN_ID: container, networks and volumes removed and verified gone)"
    else
        line="cleanup: FAILED (run $CRYPTO_RUN_ID: see the error above; remove resources labeled bioaf.test.run=$CRYPTO_RUN_ID)"
        echo "S7 dind cleanup failed for run $CRYPTO_RUN_ID." >&2
        [ "$status" -ne 0 ] || status=3
    fi
    { echo "$line" >> "$EVIDENCE"; } 2>/dev/null || recorded=0
    if [ "$recorded" -eq 0 ]; then
        echo "The evidence file $EVIDENCE could not be written; $line" >&2
        [ "$status" -ne 0 ] || status=4
    fi
    exit "$status"
}
trap finish EXIT

docker run -d --privileged --name "$NAME" "${labels[@]}" \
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
