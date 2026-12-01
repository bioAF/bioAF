#!/usr/bin/env bats
# ./bioaf recover-encryption-keys (nov_sec plan 08B.3): offline keyring recovery from a published Fernet key.
#
# Docker and the host keyring program are stand-ins that log each call, so these tests prove the order, the
# stops and that no server starts before strict admission succeeds. The real keyring steps, the recovery check
# and the rotation modes are covered in backend/tests/test_keyring_recovery.py and test_maintenance_recovery.py.

BIOAF_SCRIPT="$BATS_TEST_DIRNAME/../../bioaf"

setup() {
    tmp="$BATS_TEST_TMPDIR"
    mkdir -p "$tmp/backend/app/platform" "$tmp/backups" "$tmp/docker"
    : > "$tmp/docker/.env"
    cat > "$tmp/fake-dc" <<'STUB'
#!/usr/bin/env bash
args="$*"
log="$FAKE_LOG"
status_for() { local var="FAKE_${1}_STATUS"; exit "${!var:-0}"; }
case "$args" in
    *"config --services"*) printf 'db\nbackend-init\nbackend\nnotebook-gateway\nfrontend\nnginx\n'; exit 0 ;;
    *"app.cli.check_work_node_readiness"*) echo "readiness" >> "$log"; status_for READINESS ;;
    *" stop "*) echo "stop [$args]" >> "$log"; status_for STOP ;;
    *"backend-init recovery-prepare"*) echo "recovery-prepare" >> "$log"; status_for RECOVERY_PREPARE ;;
    *"backend-init prepare"*) echo "prepare" >> "$log"; status_for PREPARE ;;
    *"rotate_encryption_keys --recovery --dry-run"*) echo "rotate-dry-run" >> "$log"; status_for DRY_RUN ;;
    *"rotate_encryption_keys --recovery"*) echo "rotate" >> "$log"; status_for ROTATE ;;
    *"rotate_encryption_keys --verify-unpublished"*) echo "verify" >> "$log"; status_for VERIFY ;;
    *" up "*) echo "up [$args]" >> "$log"; status_for UP ;;
    *) echo "unexpected [$args]" >> "$log"; exit 99 ;;
esac
STUB
    cat > "$tmp/backend/app/platform/keyring_file.py" <<'STUB'
import os, sys
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(f"{sys.argv[1]} {' '.join(sys.argv[2:])}\n")
sys.exit(int(os.environ.get("FAKE_" + sys.argv[1].upper().replace("-", "_") + "_STATUS", "0")))
STUB
    chmod +x "$tmp/fake-dc"
}

recover() {
    run env FAKE_LOG="$tmp/log" "$@" bash -c "source '$BIOAF_SCRIPT' >/dev/null
        DC='$tmp/fake-dc --env-file $tmp/docker/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/docker/.env'
        host_python_require() { :; }; wait_for_db() { :; }; deploy_lock() { :; }; ensure_host_dirs() { :; }
        get_running_version() { echo 2.0.0; }
        backup_database() { echo \"backup \$1\" >> '$tmp/log'; return \${FAKE_BACKUP_STATUS:-0}; }
        wait_for_backend_ready() { echo ready >> '$tmp/log'; return \${FAKE_READY_STATUS:-0}; }
        cmd_recover_encryption_keys \${RECOVER_ARGS:-}"
}

steps() { cut -d' ' -f1 "$tmp/log" | tr '\n' ' '; }

@test "recovery runs offline in order and starts services only after strict admission" {
    recover
    [ "$status" -eq 0 ]
    [ "$(steps)" = "readiness stop backup recover-begin recovery-prepare rotate-dry-run rotate verify recover-retire prepare up ready " ]
    grep -q '^stop \[.*stop backend notebook-gateway\]' "$tmp/log"
    grep -q "^backup $tmp/backups/bioaf_.*_before_key_recovery.sql.gz" "$tmp/log"
    grep -q "^recover-begin --env-file $tmp/docker/.env --backup-dir $tmp/backups$" "$tmp/log"
    grep -q "^recover-retire --env-file $tmp/docker/.env$" "$tmp/log"
    grep -q '^up \[.*up -d --no-deps --force-recreate backend notebook-gateway\]' "$tmp/log"
}

@test "older work nodes that need the running backend stop recovery before anything changes" {
    recover FAKE_READINESS_STATUS=3
    [ "$status" -ne 0 ]
    [ "$(steps)" = "readiness " ]
}

@test "an unreadable readiness answer also stops recovery before anything changes" {
    recover FAKE_READINESS_STATUS=1
    [ "$status" -ne 0 ]
    [ "$(steps)" = "readiness " ]
}

@test "a failed backup stops recovery before the keyring changes, with services stopped" {
    recover FAKE_BACKUP_STATUS=1
    [ "$status" -ne 0 ]
    [ "$(steps)" = "readiness stop backup " ]
    [[ "$output" == *"stay stopped"* ]]
}

@test "each later failure leaves services stopped, keeps readers and never starts a server" {
    for failing in RECOVER_BEGIN RECOVERY_PREPARE DRY_RUN ROTATE VERIFY RECOVER_RETIRE PREPARE; do
        rm -f "$tmp/log"
        recover "FAKE_${failing}_STATUS=1"
        [ "$status" -ne 0 ]
        ! grep -qE '^(up|ready)' "$tmp/log"
        [[ "$output" == *"stay stopped"* ]]
    done
}

@test "a failed verification never retires a published reader" {
    recover FAKE_VERIFY_STATUS=2
    [ "$status" -ne 0 ]
    ! grep -q '^recover-retire' "$tmp/log"
    [[ "$output" == *"reader"* ]]
}

@test "a strict refusal after retirement names the signing key as a likely cause" {
    recover FAKE_PREPARE_STATUS=78
    [ "$status" -ne 0 ]
    [[ "$output" == *"SECRET_KEY"* && "$output" == *"activate-encryption-keys"* ]]
}

@test "recovery takes no arguments" {
    recover RECOVER_ARGS=--force
    [ "$status" -eq 64 ]
    [ ! -e "$tmp/log" ]
}

@test "help lists recover-encryption-keys" {
    run bash "$BIOAF_SCRIPT" help
    [[ "$output" == *"recover-encryption-keys"* ]]
}
