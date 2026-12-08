#!/usr/bin/env bash
# The cryptography diagnostics reach an existing Installation through the previous release's own updater
# (dec-sec step 01). A fresh OLD_TAG install with data is updated to this checkout's commit by OLD_TAG's
# ./bioaf cmd_update (only its network lookups stubbed, as in first_update_from_release.sh). Then:
#   - the fixed file set (scripts/security/crypto_diagnostics.py, scripts/docker_runtime.py) is in the checkout
#     and runs with the host's python3, without setup, a database or secrets;
#   - its report names the updated checkout and the generation the update recorded, and inspects the running
#     services;
#   - data, the database head and readiness are unchanged, and two more runs change no deployment state;
#   - no image was pulled for the diagnostics (the probe image is never acquired by an update);
#   - removing the collector leaves bioAF serving.
# This branch changes no service image input, so the candidate's service images are OLD_TAG's published images
# under the candidate tag; the script refuses to run if backend/, frontend/, their Dockerfiles or the Compose
# file differ from OLD_TAG. Needs Docker, git, python3 3.10+, host ports 80 and 443. Leaves nothing running.
#
#   tests/integration/crypto_diagnostics_delivery.sh v2026.12.15
set -euo pipefail

OLD_TAG="${1:-v2026.12.15}"
CANDIDATE_VERSION="9999.0.1"
REPO="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
CANDIDATE_COMMIT="$(git -C "$REPO" rev-parse HEAD)"
WORK="$(mktemp -d)"
EVENTS="$WORK/image-events.log"
EVENTS_PID=""

say() { printf '\n=== %s\n' "$*"; }
fail() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

git -C "$REPO" diff --quiet "$OLD_TAG" "$CANDIDATE_COMMIT" -- backend frontend docker/Dockerfile.backend \
    docker/Dockerfile.frontend docker/docker-compose.yml \
    || fail "service image inputs changed since $OLD_TAG: build candidate images (first_update_from_release.sh)"

dc() { local dir="$1"; shift; docker compose -f "$dir/docker/docker-compose.yml" --env-file "$dir/docker/.env" "$@"; }
sql() { dc "$1" exec -T db psql -U bioaf -At -c "$2"; }
ready() {
    dc "$1" exec -T backend python -c "
import urllib.request, urllib.error
try:
    print(urllib.request.urlopen('http://127.0.0.1:8000/api/health/ready', timeout=5).status)
except urllib.error.HTTPError as e:
    print(e.code)" 2>/dev/null || echo down
}
wait_ready() {
    local got=""
    for _ in $(seq 1 60); do got="$(ready "$1")"; [ "$got" = 200 ] && return 0; sleep 3; done
    fail "readiness was $got"
}

teardown() {
    [ -z "$EVENTS_PID" ] || kill "$EVENTS_PID" 2>/dev/null || true
    [ -f "$WORK/a/docker/.env" ] && dc "$WORK/a" down -v >/dev/null 2>&1 || true
    git -C "$REPO" tag -d "v$CANDIDATE_VERSION" >/dev/null 2>&1 || true
    local repo
    for repo in bioaf-backend bioaf-backend-init bioaf-frontend; do
        docker image rm "ghcr.io/bioaf/$repo:v$CANDIDATE_VERSION" >/dev/null 2>&1 || true
    done
    rm -rf "$WORK"
}
trap teardown EXIT

say "The $OLD_TAG images, also tagged as the candidate v$CANDIDATE_VERSION"
for repo in bioaf-backend bioaf-backend-init bioaf-frontend; do
    docker image inspect "ghcr.io/bioaf/$repo:$OLD_TAG" >/dev/null 2>&1 \
        || docker pull -q --platform linux/amd64 "ghcr.io/bioaf/$repo:$OLD_TAG" >/dev/null
    docker tag "ghcr.io/bioaf/$repo:$OLD_TAG" "ghcr.io/bioaf/$repo:v$CANDIDATE_VERSION"
done

say "A fresh $OLD_TAG install with data"
A="$WORK/a"
git clone -q "$REPO" "$A"
git -C "$A" checkout -q "$OLD_TAG"
git -C "$A" tag -f "v$CANDIDATE_VERSION" "$CANDIDATE_COMMIT" >/dev/null
git -C "$REPO" tag -f "v$CANDIDATE_VERSION" "$CANDIDATE_COMMIT" >/dev/null
[ ! -e "$A/scripts/security/crypto_diagnostics.py" ] || fail "$OLD_TAG already carries the collector"
cat > "$A/docker/.env" <<ENV
COMPOSE_PROJECT_NAME=decsec01delivery
POSTGRES_PASSWORD=decsec01pw
DATABASE_URL=postgresql+asyncpg://bioaf:decsec01pw@db:5432/bioaf
SECRET_KEY=$(python3 -c "import secrets; print(secrets.token_hex(32))")
BIOAF_ENCRYPTION_KEYS=$(python3 -c "import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())")
BIOAF_IMAGE_TAG=$OLD_TAG
ENV
(cd "$A" && ./bioaf start >/dev/null 2>&1 || true)
for attempt in 1 2 3 4 5 6; do
    (cd "$A" && ./bioaf migrate >/dev/null 2>&1) && break
    [ "$attempt" = 6 ] && fail "could not install $OLD_TAG"
    sleep 5
done
dc "$A" restart backend >/dev/null 2>&1
dc "$A" exec -T db psql -U bioaf -q -c "
    INSERT INTO organizations (name) VALUES ('Lab');
    INSERT INTO projects (organization_id, name, status) VALUES (1, 'P', 'active');
    INSERT INTO experiments (organization_id, project_id, name, status) VALUES (1, 1, 'E', 'registered');
    INSERT INTO samples (experiment_id, external_id, status) SELECT 1, 'S-' || g, 'registered' FROM generate_series(1, 25) g;"
wait_ready "$A"
samples="$(sql "$A" "SELECT count(*) FROM samples")"
head_before="$(sql "$A" "SELECT version_num FROM alembic_version")"

say "$OLD_TAG's own updater moves it to the candidate (image pulls are recorded from here on)"
docker events --filter type=image --filter event=pull --format '{{.Actor.ID}}' > "$EVENTS" &
EVENTS_PID=$!
(cd "$A" && BIOAF_AUTO_CONFIRM=1 BIOAF_SKIP_RESTART_WARN=1 bash -c '
    source ./bioaf >/dev/null
    verify_release_images() { return 0; }
    ensure_cloud_logging() { :; }
    DC_PULL=true
    cmd_update '"$CANDIDATE_VERSION"' --yes') || fail "the release's update exited nonzero"
[ "$(git -C "$A" rev-parse HEAD)" = "$CANDIDATE_COMMIT" ] || fail "the checkout is not the candidate"
wait_ready "$A"

say "The collector arrived with the update and runs as delivered"
for f in scripts/security/crypto_diagnostics.py scripts/docker_runtime.py; do
    cmp -s "$A/$f" "$REPO/$f" || fail "$f was not delivered as reviewed"
done
python3 "$A/scripts/security/crypto_diagnostics.py" --checkout "$A" --output "$WORK/report.json" \
    || [ $? -eq 1 ] || fail "the delivered collector could not produce a report"
python3 - "$WORK/report.json" "$CANDIDATE_VERSION" "$CANDIDATE_COMMIT" <<'PY' || fail "the report does not describe the updated Installation"
import json, sys
report, version, commit = json.load(open(sys.argv[1])), sys.argv[2], sys.argv[3]
install = report["installation"]
assert install["checkout_revision"] == commit, install
assert install["checkout_tag"] == f"v{version}", install
assert install["deployment"] and install["deployment"]["tag"] == f"v{version}", install
assert install["update_pending"] is False, install
services = {row["service"]: row for row in report["serving_containers"] if row["compose_project"] == "decsec01delivery"}
assert services["nginx"]["tls_library"].startswith("OpenSSL 3.5"), services.get("nginx")
assert services["backend"]["tls_library"].startswith("OpenSSL 3.5"), services.get("backend")
assert services["db"]["source"] == "not_applicable", services.get("db")
assert report["observations"] == [], report["observations"]
PY

say "Repeated runs change no deployment state; data and readiness are intact"
state() { (cd "$A" && shasum -a 256 host-state/deployments.json docker/.env; dc "$A" ps -q | sort | xargs docker inspect --format '{{.Image}} {{.State.StartedAt}}'); }
before="$(state)"
python3 "$A/scripts/security/crypto_diagnostics.py" --checkout "$A" >/dev/null || true
python3 "$A/scripts/security/crypto_diagnostics.py" --checkout "$A" >/dev/null || true
[ "$(state)" = "$before" ] || fail "running the collector changed deployment state"
[ "$(sql "$A" "SELECT count(*) FROM samples")" = "$samples" ] || fail "samples changed"
[ -n "$(sql "$A" "SELECT version_num FROM alembic_version")" ] || fail "no database head"
echo "database head: $head_before -> $(sql "$A" "SELECT version_num FROM alembic_version")"

say "No image was pulled for the diagnostics"
kill "$EVENTS_PID" 2>/dev/null || true
EVENTS_PID=""
if grep -q . "$EVENTS"; then
    cat "$EVENTS"
    fail "images were pulled during the update or the diagnostics"
fi

say "Removing the collector leaves bioAF serving"
rm -f "$A/scripts/security/crypto_diagnostics.py"
dc "$A" restart backend >/dev/null 2>&1
wait_ready "$A"
[ "$(sql "$A" "SELECT count(*) FROM samples")" = "$samples" ] || fail "samples changed after removing the collector"

echo "PASS: $OLD_TAG's updater delivered the collector to v$CANDIDATE_VERSION ($CANDIDATE_COMMIT); $samples samples kept, no pulls"
