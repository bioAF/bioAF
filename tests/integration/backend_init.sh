#!/usr/bin/env bash
# backend-init and the non-root backend in real containers on Linux (plan 05C).
#
# Proves, with the kernel and the real acl tools rather than fakes:
#   - a fresh install's bootstrap generates one key, appends it to .env, projects it root:65532 0440 in 0750,
#     sets named access and default ACLs on the shared handoff directories, prepares the advisory volume and
#     upgrades the schema; the serving backend (65532) then reads the keyring and reports ready;
#   - 65532 can create entries in update-requests/, update-status/ and tls-upload/, the host operator can read a
#     0660 file 65532 staged there, and 65532 can read neither the recovery backups nor tls.key;
#   - a changed keyring in .env replaces the projection on the next prepare; a removed one fails 78 and keeps it;
#   - a recorded schema failure exits 0 from bootstrap (the backend then serves maintenance) and 1 from an explicit
#     schema-upgrade; an unknown operation exits 64.
#
# The "host" directories live in a Docker named volume (ext4 in the Docker VM) owned by a synthetic operator UID,
# mounted with volume subpaths exactly where docker-compose.yml bind-mounts the real ones.
#
#   docker build -f docker/Dockerfile.backend --target maintenance -t bioaf-backend-init:test backend
#   docker build -f docker/Dockerfile.backend -t bioaf-backend:test backend
#   tests/integration/backend_init.sh bioaf-backend-init:test bioaf-backend:test
set -euo pipefail

INIT_IMAGE="${1:?usage: backend_init.sh <init-image> <backend-image>}"
BACKEND_IMAGE="${2:?usage: backend_init.sh <init-image> <backend-image>}"
REPO="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
POSTGRES="$(python3 -c "import json,sys; print(next(e['reference'] for e in json.load(open(sys.argv[1]))['images'] if e['name']=='postgres-16-alpine'))" "$REPO/docker/image-inputs.json")"
RUN="bioaf-init-$$"
OPERATOR=1234
failed=0

say() { printf '\n=== %s\n' "$*"; }
ok() { printf 'ok   %s\n' "$*"; }
bad() { printf 'FAIL %s\n' "$*"; failed=1; }
check() { local label=$1; shift; if "$@"; then ok "$label"; else bad "$label"; fi; }

cleanup() {
  docker rm -f "$RUN-db" "$RUN-api" >/dev/null 2>&1 || true
  docker network rm "$RUN" >/dev/null 2>&1 || true
  docker volume rm "$RUN-host" "$RUN-keys" "$RUN-adv" "$RUN-pg" >/dev/null 2>&1 || true
}
trap cleanup EXIT

as_root() { docker run --rm -v "$RUN-host:/h" -v "$RUN-keys:/k" -v "$RUN-adv:/a" --user 0:0 --entrypoint sh "$INIT_IMAGE" -c "$1"; }
as_uid() { local uid=$1; shift; docker run --rm -v "$RUN-host:/h" --user "$uid:$uid" --entrypoint sh "$BACKEND_IMAGE" -c "$1"; }

DB_URL="postgresql+asyncpg://bioaf:initpw@$RUN-db:5432/bioaf"
# Generated per run: credential admission refuses any signing key published in the repository.
JWT_SECRET=$(python3 -c "import secrets; print(secrets.token_hex(32))")
COMMON=(--network "$RUN" -e "BIOAF_DATABASE_URL=$DB_URL" -e BIOAF_COMPUTE_MODE=local
  -e "BIOAF_JWT_SECRET_KEY=$JWT_SECRET"
  -e BIOAF_INSTALL_METRICS_DISABLED=1 -e BIOAF_ENCRYPTION_KEYS_FILE=/run/bioaf/keys/encryption-keys)
SHARED_MOUNTS=(
  --mount "type=volume,src=$RUN-host,dst=/app/update-requests,volume-subpath=update-requests"
  --mount "type=volume,src=$RUN-host,dst=/app/update-status,volume-subpath=update-status"
  --mount "type=volume,src=$RUN-host,dst=/app/tls-upload,volume-subpath=tls-upload"
  --mount "type=volume,src=$RUN-host,dst=/app/tls-report,volume-subpath=tls-report,readonly"
  --mount "type=volume,src=$RUN-host,dst=/etc/nginx/certs,volume-subpath=certs,readonly"
  -v "$RUN-adv:/var/lib/bioaf/advisories")

EXTRA=()
init() {
  docker run --rm --user 0:0 "${COMMON[@]}" ${EXTRA[@]+"${EXTRA[@]}"} "${SHARED_MOUNTS[@]}" \
    --mount "type=volume,src=$RUN-host,dst=/host/.env,volume-subpath=docker/.env" \
    --mount "type=volume,src=$RUN-host,dst=/host/keyring-state,volume-subpath=docker/.bioaf-keyring" \
    --mount "type=volume,src=$RUN-host,dst=/app/backups,volume-subpath=backups" \
    -v "$RUN-keys:/run/bioaf/keys" "$INIT_IMAGE" "$@"
}

say "a fresh host: operator $OPERATOR owns the checkout's directories; docker/.env has no keyring"
docker network create "$RUN" >/dev/null
docker volume create "$RUN-host" >/dev/null
as_root "mkdir -p /h/docker/.bioaf-keyring /h/update-requests /h/update-status /h/tls-upload /h/tls-report /h/backups /h/certs &&
  printf 'POSTGRES_USER=bioaf\nPOSTGRES_PASSWORD=initpw\n' > /h/docker/.env &&
  echo crt > /h/certs/tls.crt && echo key > /h/certs/tls.key && chmod 0644 /h/certs/tls.crt && chmod 0600 /h/certs/tls.key &&
  echo '{}' > /h/tls-report/report.json && chmod 0644 /h/tls-report/report.json &&
  chown -R $OPERATOR:$OPERATOR /h && chmod 0700 /h/tls-upload /h/backups && chmod 0755 /h/update-status /h/tls-report &&
  setfacl -m u:4322:rwx,d:u:4322:rwx /h/tls-upload"
# Review round 1 (P1): an ACL entry an operator or earlier tool left for an unrelated UID (4322) must not survive
# preparation, or the widened mask would let it read a staged private key.
docker run -d --name "$RUN-db" --network "$RUN" -v "$RUN-pg:/var/lib/postgresql/data" \
  -e POSTGRES_USER=bioaf -e POSTGRES_PASSWORD=initpw -e POSTGRES_DB=bioaf "$POSTGRES" >/dev/null
for _ in $(seq 1 60); do docker exec "$RUN-db" pg_isready -U bioaf -d bioaf >/dev/null 2>&1 && break; sleep 1; done

say "an unknown operation is refused before anything is prepared"
rc=0; init shell >/dev/null 2>&1 || rc=$?
check "unknown operation exits 64 (got $rc)" [ "$rc" = 64 ]
rc=0; as_root "test ! -e /k/encryption-keys" || rc=$?
check "nothing was projected" [ "$rc" = 0 ]

say "bootstrap on a fresh install"
rc=0; init bootstrap || rc=$?
check "bootstrap exits 0 (got $rc)" [ "$rc" = 0 ]
key_lines=$(as_root "grep -c '^BIOAF_ENCRYPTION_KEYS=' /h/docker/.env" || true)
check "exactly one key appended to .env" [ "$key_lines" = 1 ]
check "docker/.env is the operator's, 0600" as_root "[ \"\$(stat -c %u:%a /h/docker/.env)\" = $OPERATOR:600 ]"
check "projection is root:65532 0440 in a root:65532 0750 directory" \
  as_root '[ "$(stat -c %u:%g:%a /k/encryption-keys)" = 0:65532:440 ] && [ "$(stat -c %u:%g:%a /k)" = 0:65532:750 ]'
check "projection equals the persisted keyring" \
  as_root '[ "$(cat /k/encryption-keys)" = "$(sed -n "s/^BIOAF_ENCRYPTION_KEYS=//p" /h/docker/.env | tail -1)" ]'
for d in update-requests update-status tls-upload; do
  check "$d has named access and default ACLs for $OPERATOR and 65532" as_root \
    "getfacl -n /h/$d 2>/dev/null | grep -qx 'user:$OPERATOR:rwx' && getfacl -n /h/$d 2>/dev/null | grep -qx 'user:65532:rwx' &&
     getfacl -n /h/$d 2>/dev/null | grep -qx 'default:user:65532:rwx' && getfacl -n /h/$d 2>/dev/null | grep -qx 'group::---' &&
     [ \"\$(stat -c %u /h/$d)\" = $OPERATOR ]"
done
check "the advisory volume is 65532's, 0700" as_root '[ "$(stat -c %u:%g:%a /a)" = 65532:65532:700 ]'
check "backups stay the operator's, 0700, with no ACL for 65532" as_root \
  "[ \"\$(stat -c %u:%a /h/backups)\" = $OPERATOR:700 ] && ! getfacl -n /h/backups 2>/dev/null | grep -q 65532"
check "the schema record says completed at head" as_root \
  "python -c \"import json;r=json.load(open('/h/update-status/schema-upgrade.json'));assert r['status']=='completed'\""

say "the serving identity uses exactly what it was given"
check "65532 creates entries in each shared handoff" as_uid 65532 \
  'for d in update-requests update-status tls-upload; do touch /h/$d/.probe && rm /h/$d/.probe || exit 1; done'
as_uid 65532 'umask 077; python -c "import os;fd=os.open(\"/h/tls-upload/tls.key\",os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600);os.fchmod(fd,0o660);os.write(fd,b\"k\");os.close(fd)"'
check "the operator reads a 0660 key 65532 staged" as_uid $OPERATOR 'cat /h/tls-upload/tls.key >/dev/null'
check "another user in 65532's group cannot" bash -c "! docker run --rm -v $RUN-host:/h --user 4321:65532 --entrypoint cat $BACKEND_IMAGE /h/tls-upload/tls.key >/dev/null 2>&1"
check "a UID with a pre-existing ACL entry cannot read it after preparation" bash -c "! docker run --rm -v $RUN-host:/h --user 4322:4322 --entrypoint cat $BACKEND_IMAGE /h/tls-upload/tls.key >/dev/null 2>&1"
check "the planted entry is gone from the access and default ACLs" as_root "! getfacl -n /h/tls-upload 2>/dev/null | grep -q 4322"
check "65532 cannot read the recovery backups" bash -c "! docker run --rm -v $RUN-host:/h --user 65532:65532 --entrypoint ls $BACKEND_IMAGE /h/backups >/dev/null 2>&1"
check "65532 cannot read tls.key, can read tls.crt" as_uid 65532 '! cat /h/certs/tls.key 2>/dev/null && cat /h/certs/tls.crt >/dev/null'

say "the API as 65532 reads the projected keyring and reports ready"
docker run -d --name "$RUN-api" "${COMMON[@]}" "${SHARED_MOUNTS[@]}" -v "$RUN-keys:/run/bioaf/keys:ro" \
  -e BIOAF_ENCRYPTION_KEYS=stale-inherited-value -e BIOAF_GEO_ASSOCIATION_ADVISORY_DELAY_SECONDS=1 "$BACKEND_IMAGE" >/dev/null
ready=000
for _ in $(seq 1 90); do
  ready=$(docker exec "$RUN-api" python -c "import urllib.request as u
try: print(u.urlopen('http://127.0.0.1:8000/api/health/ready', timeout=3).status)
except Exception as e: print(getattr(e, 'code', '000'))" 2>/dev/null || echo 000)
  [ "$ready" = 200 ] && break; sleep 2
done
check "ready is 200 (got $ready)" [ "$ready" = 200 ]
check "the server process runs as 65532:65532" bash -c \
  "[ \"\$(docker top $RUN-api -o pid,uid,gid | awk 'NR==2 {print \$2\":\"\$3}')\" = 65532:65532 ]"
check "the file won over the inherited raw keyring, with a diagnostic and no key" bash -c \
  "docker logs $RUN-api 2>&1 | grep -q 'BIOAF_ENCRYPTION_KEYS_FILE' && ! docker logs $RUN-api 2>&1 | grep -q stale-inherited-value"
advisory=""
for _ in $(seq 1 30); do
  advisory=$(as_root "python -c \"import json;print(json.load(open('/h/update-status/schema-upgrade.json')).get('geo_association_advisory',{}).get('status',''))\"" 2>/dev/null || true)
  [ "$advisory" = completed ] && break; sleep 2
done
check "the GEO advisory completed as 65532 without a backups mount (got '$advisory')" [ "$advisory" = completed ]
check "its report is in the advisory volume, 65532's, 0600" as_root \
  "f=\$(ls /a/bioaf_geo_association_advisory_*.jsonl | head -1); [ -n \"\$f\" ] && [ \"\$(stat -c %u:%a \"\$f\")\" = 65532:600 ]"
check "the record replaced by 65532 is still readable by the host operator" as_uid $OPERATOR 'cat /h/update-status/schema-upgrade.json >/dev/null'
docker rm -f "$RUN-api" >/dev/null

say "rotation: a prepended key in .env replaces the projection on the next prepare"
new_key=$(python3 -c "import base64,os;print(base64.urlsafe_b64encode(os.urandom(32)).decode())")
as_root "old=\$(sed -n 's/^BIOAF_ENCRYPTION_KEYS=//p' /h/docker/.env | tail -1); printf 'BIOAF_ENCRYPTION_KEYS=%s,%s\n' '$new_key' \"\$old\" >> /h/docker/.env"
rc=0; init prepare >/dev/null || rc=$?
check "prepare exits 0 (got $rc)" [ "$rc" = 0 ]
check "the projection now starts with the new primary" as_root "cut -d, -f1 /k/encryption-keys | grep -qxF -- '$new_key'"

say "a keyed install whose entry went missing fails and keeps its projection"
before=$(as_root 'sha256sum /k/encryption-keys')
as_root "printf 'BIOAF_ENCRYPTION_KEYS=\n' >> /h/docker/.env"
rc=0; init prepare >/dev/null 2>&1 || rc=$?
check "prepare exits 78 (got $rc)" [ "$rc" = 78 ]
check "the projection is unchanged" [ "$(as_root 'sha256sum /k/encryption-keys')" = "$before" ]
check "no key was generated" [ "$(as_root "grep -c '^BIOAF_ENCRYPTION_KEYS=' /h/docker/.env")" = 3 ]
as_root "sed -i '\$d' /h/docker/.env"

say "a recorded schema failure: bootstrap 0 (maintenance), explicit schema-upgrade 1"
prev=$(docker run --rm "${COMMON[@]}" -v "$RUN-keys:/run/bioaf/keys:ro" --entrypoint python "$BACKEND_IMAGE" -c \
  "from alembic.script import ScriptDirectory;s=ScriptDirectory('/app/alembic');print(s.get_revision(s.get_current_head()).down_revision)")
rc=0; init schema-downgrade "$prev" >/dev/null 2>&1 || rc=$?
check "schema-downgrade $prev exits 0 (got $rc)" [ "$rc" = 0 ]
# No room for the verified recovery backup: the lifecycle stops before changing anything and records why.
NO_ROOM=(-e BIOAF_UPGRADE_BACKUP_RESERVE_BYTES=999999999999999999)
EXTRA=("${NO_ROOM[@]}")
rc=0; init schema-upgrade >/dev/null 2>&1 || rc=$?
check "explicit schema-upgrade exits 1 (got $rc)" [ "$rc" = 1 ]
check "the failure is recorded for the target revision" as_root \
  "python -c \"import json;r=json.load(open('/h/update-status/schema-upgrade.json'));assert r['status']=='failed' and r['step']=='backup'\""
rc=0; init bootstrap >/dev/null 2>&1 || rc=$?
check "bootstrap with the same recorded failure exits 0 (got $rc)" [ "$rc" = 0 ]
docker run -d --name "$RUN-api" "${COMMON[@]}" "${SHARED_MOUNTS[@]}" -v "$RUN-keys:/run/bioaf/keys:ro" \
  "$BACKEND_IMAGE" >/dev/null
ready=000
for _ in $(seq 1 90); do
  ready=$(docker exec "$RUN-api" python -c "import urllib.request as u
try: print(u.urlopen('http://127.0.0.1:8000/api/health/ready', timeout=3).status)
except Exception as e: print(getattr(e, 'code', '000'))" 2>/dev/null || echo 000)
  [ "$ready" = 503 ] && break; sleep 2
done
check "the backend serves maintenance (ready 503, got $ready)" [ "$ready" = 503 ]
docker rm -f "$RUN-api" >/dev/null
EXTRA=()
rc=0; init bootstrap >/dev/null 2>&1 || rc=$?
check "a retry with room completes (got $rc)" [ "$rc" = 0 ]
check "a verified recovery dump is in backups/, the operator's, 0600" as_root \
  "f=\$(ls /h/backups/bioaf_* | grep -v manifest | head -1); [ -n \"\$f\" ] && [ \"\$(stat -c %u:%a \"\$f\")\" = $OPERATOR:600 ]"
exit $failed
