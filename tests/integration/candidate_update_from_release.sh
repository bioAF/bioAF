#!/usr/bin/env bash
# S7 local proof (dec-sec step 05): a published release's own API, update agent and ./bioaf update install a private
# candidate through the test-only artifact-source adapter, and bad artifacts change nothing.
#
#   tests/integration/candidate_update_from_release.sh <old tag> <staged candidate dir> [evidence file]
#
# 1. Installs <old tag> from its published images (unmodified), with data, an administrator and a setting.
# 2. Commits the adapter hook into that checkout (inject.sh) and records the diff checksum. origin is GitHub, so
#    without the verified bundle the candidate tag cannot be fetched.
# 3. Bad artifacts: a checksum mismatch and a missing archive, each requested through the release's real
#    POST /api/upgrades/execute (an administrator's token) and run by the release's own update agent
#    (scripts/update-agent.sh process_pending): the update must stop at the image check with nothing changed.
# 4. The verified candidate, requested and run the same way: the update completes; the running version, the database,
#    the data, the setting, the pre-update backup and the loaded images' layers are checked.
# Only discovery, image availability, image loading and the Git fetch source come from the adapter; every other step
# is the old release's own code. Needs Docker, host ports 80 and 443, and python3. Leaves nothing running.
set -euo pipefail

OLD_TAG="${1:?usage: candidate_update_from_release.sh <old tag> <staged dir> [evidence file]}"
STAGED="$(cd "${2:?staged candidate directory required}" && pwd)"
EVIDENCE="${3:-/dev/null}"
REPO="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
CD="$REPO/tests/integration/candidate_delivery"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/bioaf-s7.XXXXXX")"
VERSION="$(python3 -I "$STAGED/verify.py" --dir "$STAGED" version)"
ADMIN_EMAIL="s7-admin@example.invalid"
ADMIN_PASSWORD="s7-$(python3 -c 'import secrets; print(secrets.token_hex(12))')"

say() { printf '\n=== %s\n' "$*"; }
note() { printf '%s\n' "$*" | tee -a "$EVIDENCE"; }
fail() { note "FAIL: $*"; exit 1; }
dc() { docker compose -f "$A/docker/docker-compose.yml" --env-file "$A/docker/.env" "$@"; }
sql() { dc exec -T db psql -U bioaf -At -c "$1"; }
backend_py() { dc exec -T backend python -c "$1"; }

teardown() {
    [ -f "${A:-/nonexistent}/docker/.env" ] && dc down -v >/dev/null 2>&1 || true
    for image in bioaf-backend bioaf-backend-init bioaf-frontend; do
        docker image rm "ghcr.io/bioaf/$image:v$VERSION" >/dev/null 2>&1 || true
    done
    rm -rf "$WORK"
}
trap teardown EXIT

for repo in bioaf/bioaf-backend bioaf/bioaf-backend-init bioaf/bioaf-frontend bioaf/bioaf-cellxgene; do
    python3 -I "$STAGED/verify.py" --dir "$STAGED" image "$repo" "v$VERSION" || fail "staged $repo does not verify"
done
note "# S7 local proof $(date -u +%Y-%m-%dT%H:%M:%SZ): $OLD_TAG -> v$VERSION"
note "candidate manifest sha256 $(python3 -I -c 'import hashlib,sys; print(hashlib.sha256(open(sys.argv[1],"rb").read()).hexdigest())' "$STAGED/manifest.json")"

say "Install $OLD_TAG from its published images"
A="$WORK/install"
git clone -q "$REPO" "$A"
git -C "$A" checkout -q "$OLD_TAG"
git -C "$A" remote set-url origin https://github.com/bioAF/bioAF.git
git -C "$A" tag -d "v$VERSION" >/dev/null 2>&1 || true
cat > "$A/docker/.env" <<ENV
COMPOSE_PROJECT_NAME=bioafs7
POSTGRES_PASSWORD=s7pw
DATABASE_URL=postgresql+asyncpg://bioaf:s7pw@db:5432/bioaf
SECRET_KEY=$(python3 -c "import secrets; print(secrets.token_hex(32))")
BIOAF_ENCRYPTION_KEYS=$(python3 -c "import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())")
BIOAF_IMAGE_TAG=$OLD_TAG
ENV
for image in bioaf-backend bioaf-backend-init bioaf-frontend; do
    note "baseline image ghcr.io/bioaf/$image:$OLD_TAG $(docker buildx imagetools inspect "ghcr.io/bioaf/$image:$OLD_TAG" --format '{{json .Manifest.Digest}}' 2>/dev/null | tr -d '"')"
done
(cd "$A" && ./bioaf start >> "$WORK/install.log" 2>&1 || true)
for attempt in 1 2 3 4 5 6; do
    (cd "$A" && ./bioaf migrate >> "$WORK/install.log" 2>&1) && break
    [ "$attempt" = 6 ] && { tail -40 "$WORK/install.log"; fail "could not install $OLD_TAG"; }
    sleep 5
done
dc restart backend >/dev/null 2>&1
for _ in $(seq 1 60); do
    [ "$(backend_py 'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8000/api/health/ready", timeout=5).status)' 2>/dev/null)" = 200 ] && break
    sleep 3
done
sql "INSERT INTO organizations (name) VALUES ('Lab');
     INSERT INTO projects (organization_id, name, status) VALUES (1, 'P', 'active');
     INSERT INTO experiments (organization_id, project_id, name, status) VALUES (1, 1, 'E', 'registered');
     INSERT INTO samples (experiment_id, external_id, status) SELECT 1, 'S-' || g, 'registered' FROM generate_series(1, 25) g;
     UPDATE platform_config SET value = 'lab-project' WHERE key = 'gcp_project_id';" >/dev/null
dc exec -T -e S7_EMAIL="$ADMIN_EMAIL" -e S7_PASSWORD="$ADMIN_PASSWORD" backend python -c '
import asyncio, os
from app.database import async_session_factory
from app.models.user import User
from app.services.auth_service import AuthService
from app.services.bootstrap_roles import seed_builtin_roles
async def main():
    async with async_session_factory() as session:
        roles = await seed_builtin_roles(session, 1)
        session.add(User(organization_id=1, email=os.environ["S7_EMAIL"], name="S7 Admin",
                         password_hash=AuthService.hash_password(os.environ["S7_PASSWORD"]), role_id=roles["admin"],
                         status="active"))
        await session.commit()
asyncio.run(main())' || fail "could not create the administrator"

state() {
    printf 'version=%s head=%s alembic=%s samples=%s setting=%s\n' \
        "$(cd "$A" && bash -c 'source ./bioaf >/dev/null 2>&1; get_running_version')" \
        "$(git -C "$A" rev-parse HEAD)" "$(sql 'SELECT version_num FROM alembic_version')" \
        "$(sql 'SELECT count(*) FROM samples')" "$(sql "SELECT value FROM platform_config WHERE key = 'gcp_project_id'")"
}

# request_update <staged dir>: an administrator asks the release's API for the candidate; the release's own agent
# then processes the trigger with the adapter's staged directory in its environment (as a systemd drop-in gives it).
request_update() {
    local source="$1" token
    token="$(dc exec -T -e S7_EMAIL="$ADMIN_EMAIL" -e S7_PASSWORD="$ADMIN_PASSWORD" backend python -c '
import json, os, urllib.request
body = json.dumps({"email": os.environ["S7_EMAIL"], "password": os.environ["S7_PASSWORD"]}).encode()
req = urllib.request.Request("http://127.0.0.1:8000/api/auth/login", body, {"Content-Type": "application/json"})
print(json.load(urllib.request.urlopen(req, timeout=10))["access_token"])')" || fail "administrator login failed"
    dc exec -T -e S7_TOKEN="$token" -e S7_VERSION="$VERSION" backend python -c '
import json, os, urllib.request
req = urllib.request.Request("http://127.0.0.1:8000/api/upgrades/execute",
    json.dumps({"target_version": os.environ["S7_VERSION"]}).encode(),
    {"Content-Type": "application/json", "Authorization": "Bearer " + os.environ["S7_TOKEN"]})
print(json.load(urllib.request.urlopen(req, timeout=10)))' || fail "the release API refused the update request"
    ls "$A"/update-requests/update_*.json >/dev/null 2>&1 || fail "the API wrote no trigger"
    (cd "$A" && BIOAF_TEST_ARTIFACT_SOURCE="$source" BIOAF_SKIP_RESTART_WARN=1 bash -c '
        source scripts/update-agent.sh
        process_pending') >> "$WORK/agent.out" 2>&1 || true
}

say "Inject the adapter hook"
"$CD/inject.sh" "$A" | tee -a "$EVIDENCE"
before="$(state)"
note "baseline $before"

# Bad artifact directories share the good archives (symlinks); only the manifest or one archive differs.
bad_dir() {
    local dir="$WORK/$1" name
    mkdir -p "$dir/images"
    cp "$STAGED/adapter.bash" "$STAGED/verify.py" "$STAGED/manifest.json" "$dir/"
    ln -s "$STAGED/source.bundle" "$dir/source.bundle"
    for name in bioaf-backend bioaf-backend-init bioaf-frontend bioaf-cellxgene; do
        ln -s "$STAGED/images/$name.tar" "$dir/images/$name.tar"
    done
    echo "$dir"
}

say "Bad artifacts: checksum mismatch"
corrupt="$(bad_dir corrupt)"
python3 -I -c 'import json,sys; p=sys.argv[1]+"/manifest.json"; m=json.load(open(p)); m["images"]["bioaf/bioaf-backend"]["sha256"]="0"*64; json.dump(m,open(p,"w"))' "$corrupt"
request_update "$corrupt"
[ "$(state)" = "$before" ] || fail "a corrupt candidate changed the install: $(state)"
grep -q '"step": "verify_images"' "$A/update-status/current.json" || fail "the failure was not recorded at verify_images"
grep -q '"status": "failed"' "$A/update-status/current.json" || fail "the corrupt candidate was not reported failed"
note "corrupt candidate: refused at verify_images, nothing changed ($(state))"

say "Bad artifacts: missing archive"
missing="$(bad_dir missing)"
rm "$missing/images/bioaf-frontend.tar"
request_update "$missing"
[ "$(state)" = "$before" ] || fail "a candidate with a missing archive changed the install: $(state)"
grep -q '"step": "verify_images"' "$A/update-status/current.json" || fail "the missing archive was not refused at verify_images"
note "missing archive: refused at verify_images, nothing changed"

say "The verified candidate"
request_update "$STAGED"
after="$(state)"
note "after $after"
grep -q '"status": "completed"' "$A/update-status/current.json" || { tail -40 "$WORK/agent.out"; fail "the update did not complete"; }
[[ "$after" == "version=$VERSION "* ]] || fail "not running the candidate: $after"
[ "$(git -C "$A" rev-parse HEAD)" = "$(python3 -I -c 'import json,sys; print(json.load(open(sys.argv[1]))["packaging_commit"])' "$STAGED/manifest.json")" ] \
    || fail "the checkout is not at the candidate's packaging commit"
[ "$(sql 'SELECT count(*) FROM samples')" = 25 ] || fail "samples changed"
[ "$(sql "SELECT value FROM platform_config WHERE key = 'gcp_project_id'")" = lab-project ] || fail "setting lost"
dc exec -T backend python -m app.schema_upgrade status | grep -q '"settled": true' || fail "schema upgrade not settled"
ls "$A"/backups/bioaf_pre_update_*_to_"$VERSION"_*.sql.gz >/dev/null 2>&1 || fail "no pre-update backup"
for repo in bioaf-backend bioaf-frontend; do
    id="$(dc ps -q "${repo#bioaf-}")"
    docker image inspect "$(docker inspect -f '{{.Image}}' "$id")" | python3 -I "$STAGED/verify.py" --dir "$STAGED" loaded "bioaf/$repo" \
        || fail "the running $repo is not the staged candidate image"
done
[ "$(backend_py 'import urllib.request; print(urllib.request.urlopen("http://127.0.0.1:8000/api/health/ready", timeout=5).status)')" = 200 ] \
    || fail "the candidate is not ready"
note "verified candidate: completed through the release's API and agent; running v$VERSION, data and setting kept, backup present, running images match the staged layers"
note "PASS"
