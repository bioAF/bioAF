#!/usr/bin/env bats
# ./bioaf recover-encryption-keys (nov_sec plan 08B.3): offline keyring recovery from a published Fernet key.
#
# Docker and the host keyring program are stand-ins that log each call (with the image tag the call was scoped to),
# so these tests prove the order, the image each step runs in, the stops, the resumption and that no server stays
# up after a failure. The real keyring steps, the recovery check and the rotation modes are covered in
# backend/tests/test_keyring_recovery.py and test_maintenance_recovery.py.

BIOAF_SCRIPT="$BATS_TEST_DIRNAME/../../bioaf"

setup() {
    tmp="$BATS_TEST_TMPDIR"
    mkdir -p "$tmp/backend/app/platform" "$tmp/backups" "$tmp/docker"
    printf 'BIOAF_IMAGE_TAG=v2.0.0\n' > "$tmp/docker/.env"
    cat > "$tmp/fake-dc" <<'STUB'
#!/usr/bin/env bash
args="$*"
log="$FAKE_LOG"
tag="@${BIOAF_IMAGE_TAG:-pinned}"
status_for() { local var="FAKE_${1}_STATUS"; exit "${!var:-0}"; }
case "$args" in
    *"config --services"*) printf 'db\nbackend-init\nbackend\nnotebook-gateway\nfrontend\nnginx\n'; exit 0 ;;
    *"--entrypoint python backend-init -c"*) echo "probe-init $tag" >> "$log"; status_for PROBE_INIT ;;
    *"backend python -c"*) echo "probe-backend $tag" >> "$log"; status_for PROBE_BACKEND ;;
    *"app.cli.check_work_node_readiness"*) echo "readiness $tag" >> "$log"; status_for READINESS ;;
    *" stop "*) echo "stop $tag [$args]" >> "$log"; status_for STOP ;;
    *"backend-init recovery-prepare"*) echo "recovery-prepare $tag" >> "$log"; status_for RECOVERY_PREPARE ;;
    *"backend-init prepare"*)
        if [ "$tag" = "@pinned" ]; then echo "prepare-pinned $tag" >> "$log"; status_for PINNED_PREPARE; fi
        echo "prepare $tag" >> "$log"; status_for PREPARE ;;
    *"rotate_encryption_keys --recovery --dry-run"*) echo "rotate-dry-run $tag" >> "$log"; status_for DRY_RUN ;;
    *"rotate_encryption_keys --recovery"*) echo "rotate $tag" >> "$log"; status_for ROTATE ;;
    *"rotate_encryption_keys --verify-unpublished"*) echo "verify $tag" >> "$log"; status_for VERIFY ;;
    *" up "*) echo "up $tag [$args]" >> "$log"; status_for UP ;;
    *) echo "unexpected $tag [$args]" >> "$log"; exit 99 ;;
esac
STUB
    cat > "$tmp/backend/app/platform/keyring_file.py" <<'STUB'
import os, sys
with open(os.environ["FAKE_LOG"], "a") as log:
    log.write(f"{sys.argv[1]} {' '.join(sys.argv[2:])}\n")
if sys.argv[1] == "recover-status":
    print(os.environ.get("FAKE_PHASE", "published"))
sys.exit(int(os.environ.get("FAKE_" + sys.argv[1].upper().replace("-", "_") + "_STATUS", "0")))
STUB
    chmod +x "$tmp/fake-dc"
}

marker() { echo "$tmp/host-state/key-recovery-in-progress"; }

recover() {
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" "$@" bash -c "source '$BIOAF_SCRIPT' >/dev/null
        DC='$tmp/fake-dc --env-file $tmp/docker/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/docker/.env'
        host_python_require() { :; }; wait_for_db() { :; }; deploy_lock() { mkdir -p '$tmp/host-state'; }
        ensure_host_dirs() { :; }
        get_running_version() { echo 2.0.0; }; get_current_version() { echo \${FAKE_CHECKOUT:-2.0.0}; }
        backup_database() { echo \"backup \$1\" >> '$tmp/log'; return \${FAKE_BACKUP_STATUS:-0}; }
        wait_for_backend_ready() { echo ready >> '$tmp/log'; return \${FAKE_READY_STATUS:-0}; }
        cmd_recover_encryption_keys \${RECOVER_ARGS:-}"
}

steps() { cut -d' ' -f1 "$tmp/log" | tr '\n' ' '; }
tag_of() { grep "^$1 " "$tmp/log" | cut -d' ' -f2 | sort -u | tr '\n' ' '; }

@test "recovery runs offline in order and starts services only after strict admission" {
    recover
    [ "$status" -eq 0 ]
    [ "$(steps)" = "recover-status probe-backend probe-init readiness stop backup recover-begin recovery-prepare rotate-dry-run rotate verify recover-retire prepare up ready " ]
    grep -q '^stop .*stop backend notebook-gateway\]' "$tmp/log"
    grep -q "^backup $tmp/backups/bioaf_.*_before_key_recovery.sql.gz" "$tmp/log"
    grep -q "^recover-begin --env-file $tmp/docker/.env --backup-dir $tmp/backups$" "$tmp/log"
    grep -q "^recover-retire --env-file $tmp/docker/.env$" "$tmp/log"
    grep -q '^up .*up -d --no-deps --force-recreate backend notebook-gateway\]' "$tmp/log"
    [ ! -e "$(marker)" ]
}

@test "after an upgrade refused for a published key, recovery runs in the checked-out release and restarts the installed one" {
    # The update checked out v2.0.0 and pulled its images, then its strict preflight refused the keyring, so
    # docker/.env still pins the installed v1.0.0, whose images have no recovery support.
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/docker/.env"
    recover
    [ "$status" -eq 0 ]
    for step in probe-backend probe-init recovery-prepare rotate-dry-run rotate verify prepare; do
        [ "$(tag_of "$step")" = "@v2.0.0 " ]
    done
    # The installed release projects the recovered ring in its own form and is what starts again.
    [ "$(tag_of prepare-pinned)" = "@pinned " ]
    [ "$(tag_of up)" = "@pinned " ]
    [ "$(steps)" = "recover-status probe-backend probe-init readiness stop backup recover-begin recovery-prepare rotate-dry-run rotate verify recover-retire prepare prepare-pinned up ready " ]
    [[ "$output" == *"./bioaf update 2.0.0"* ]]
}

@test "images that cannot run recovery stop it before anything changes" {
    for probe in PROBE_BACKEND PROBE_INIT; do
        rm -f "$tmp/log"
        recover "FAKE_${probe}_STATUS=3"
        [ "$status" -ne 0 ]
        ! grep -qE '^(stop|backup|recover-begin|up)' "$tmp/log"
        [ ! -e "$(marker)" ]
        [[ "$output" == *"v2.0.0"* && "$output" == *"nothing was changed"* ]]
    done
}

@test "an unreadable checkout version stops recovery before anything changes" {
    recover FAKE_CHECKOUT=unknown
    [ "$status" -ne 0 ]
    ! grep -qE '^(probe|stop|backup|recover-begin)' "$tmp/log"
}

@test "older work nodes that need the running backend stop recovery before anything changes" {
    recover FAKE_READINESS_STATUS=3
    [ "$status" -ne 0 ]
    [ "$(steps)" = "recover-status probe-backend probe-init readiness " ]
    [ ! -e "$(marker)" ]
}

@test "an unreadable readiness answer also stops recovery before anything changes" {
    recover FAKE_READINESS_STATUS=1
    [ "$status" -ne 0 ]
    [ "$(steps)" = "recover-status probe-backend probe-init readiness " ]
}

@test "an unreadable keyring stops recovery before anything changes" {
    recover FAKE_RECOVER_STATUS_STATUS=78
    [ "$status" -ne 0 ]
    [ "$(steps)" = "recover-status " ]
}

@test "a keyring with no published key and no unfinished recovery has nothing to recover" {
    recover FAKE_PHASE=unpublished
    [ "$status" -eq 0 ]
    [ "$(steps)" = "recover-status " ]
    [[ "$output" == *"nothing to recover"* ]]
}

@test "a failed backup stops recovery before the keyring changes, with services stopped" {
    recover FAKE_BACKUP_STATUS=1
    [ "$status" -ne 0 ]
    [ "$(steps)" = "recover-status probe-backend probe-init readiness stop backup stop " ]
    [[ "$output" == *"stay stopped"* ]]
    [ -e "$(marker)" ]
}

@test "each later failure leaves services stopped, keeps readers and the marker, and never leaves a server up" {
    for failing in RECOVER_BEGIN RECOVERY_PREPARE DRY_RUN ROTATE VERIFY RECOVER_RETIRE PREPARE UP READY; do
        rm -f "$tmp/log" "$(marker)"
        recover "FAKE_${failing}_STATUS=1"
        [ "$status" -ne 0 ]
        # Whatever ran last, the services were stopped again after it.
        [ "$(tail -n 1 "$tmp/log" | cut -d' ' -f1)" = stop ]
        [[ "$output" == *"stay stopped"* && "$output" == *"resumes"* ]]
        [ -e "$(marker)" ]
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
    [[ "$output" == *"SECRET_KEY"* && "$output" == *"recover-encryption-keys"* ]]
}

@test "a rerun after the readers were retired resumes at activation instead of refusing" {
    mkdir -p "$tmp/host-state"; echo v2.0.0 > "$(marker)"
    recover FAKE_PHASE=unpublished
    [ "$status" -eq 0 ]
    [ "$(steps)" = "recover-status probe-backend probe-init readiness stop prepare up ready " ]
    [[ "$output" == *"Resuming"* ]]
    [ ! -e "$(marker)" ]
}

@test "a rerun before retirement repeats the safe steps from the start" {
    mkdir -p "$tmp/host-state"; echo v2.0.0 > "$(marker)"
    recover
    [ "$status" -eq 0 ]
    [ "$(steps)" = "recover-status probe-backend probe-init readiness stop backup recover-begin recovery-prepare rotate-dry-run rotate verify recover-retire prepare up ready " ]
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

# --- lifecycle commands and recovery --------------------------------------------------------------------------------

lifecycle() {
    run env FAKE_LOG="$tmp/log" bash -c "source '$BIOAF_SCRIPT' >/dev/null
        DC='$tmp/fake-dc --env-file $tmp/docker/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/docker/.env'
        host_python_require() { :; }; $1"
}

hold_lock() {
    SCRIPT_DIR="$tmp" bash -c "source '$BATS_TEST_DIRNAME/../../installer/deployments.sh'; deploy_lock && sleep 30" &
    holder=$!
    for _ in $(seq 1 50); do [ -e "$tmp/host-state/deployment.lock" ] && break; sleep 0.1; done
    sleep 0.5
}

release_lock() { pkill -P "$holder" 2>/dev/null || true; kill "$holder" 2>/dev/null || true; }

@test "start, stop and restart refuse while a deployment or key operation holds the lock" {
    hold_lock
    for command in cmd_start cmd_stop cmd_restart; do
        rm -f "$tmp/log"
        lifecycle "$command"
        [ "$status" -ne 0 ]
        [[ "$output" == *"Another bioAF update, build, setup or key recovery is running"* ]]
        [ ! -e "$tmp/log" ]
    done
    release_lock
}

@test "start refuses while a key recovery is unfinished, and says how to finish it" {
    mkdir -p "$tmp/host-state"; echo v2.0.0 > "$(marker)"
    lifecycle cmd_start
    [ "$status" -ne 0 ]
    [[ "$output" == *"./bioaf recover-encryption-keys"* ]]
    [ ! -e "$tmp/log" ]
    lifecycle cmd_restart
    [ "$status" -ne 0 ]
    [ ! -e "$tmp/log" ]
}

@test "an upgrade refused by strict settings points to keyring recovery as well as configuration" {
    run bash -c "source '$BIOAF_SCRIPT' >/dev/null
        write_update_status() { :; }; check_backend_settings() { return 78; }
        update_failed() { echo \"\$2\"; exit 1; }
        update_settings_preflight 2.0.0"
    [ "$status" -ne 0 ]
    [[ "$output" == *"./bioaf recover-encryption-keys"* && "$output" == *"./bioaf update 2.0.0"* ]]
}

@test "stop honors the lock even when this shell's python3 is unusable" {
    hold_lock
    rm -f "$tmp/log"
    lifecycle "host_python_check() { return 1; }; cmd_stop"
    release_lock
    [ "$status" -ne 0 ]
    [[ "$output" == *"Another bioAF update, build, setup or key recovery is running"* ]]
    [ ! -e "$tmp/log" ]
}

@test "stop without a usable python3 still stops the services when nothing holds the lock" {
    lifecycle "host_python_check() { return 1; }; cmd_stop"
    [ "$status" -eq 0 ]
    grep -q '^stop ' "$tmp/log"
}

@test "an interruption after the services started stops them again and keeps the recovery unfinished" {
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" bash -c "source '$BIOAF_SCRIPT' >/dev/null
        DC='$tmp/fake-dc --env-file $tmp/docker/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/docker/.env'
        host_python_require() { :; }; wait_for_db() { :; }; deploy_lock() { mkdir -p '$tmp/host-state'; }
        ensure_host_dirs() { :; }; get_running_version() { echo 2.0.0; }; get_current_version() { echo 2.0.0; }
        backup_database() { echo backup >> '$tmp/log'; }
        wait_for_backend_ready() { echo ready >> '$tmp/log'; kill -TERM \$\$; sleep 1; return 0; }
        cmd_recover_encryption_keys"
    [ "$status" -ne 0 ]
    [ "$(tail -n 2 "$tmp/log" | cut -d' ' -f1 | tr '\n' ' ')" = "ready stop " ]
    [ -e "$(marker)" ]
    [[ "$output" == *"interrupted"* && "$output" == *"resumes"* ]]
}

@test "an interruption before the services start leaves them stopped too" {
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" bash -c "source '$BIOAF_SCRIPT' >/dev/null
        DC='$tmp/fake-dc --env-file $tmp/docker/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/docker/.env'
        host_python_require() { :; }; wait_for_db() { :; }; deploy_lock() { mkdir -p '$tmp/host-state'; }
        ensure_host_dirs() { :; }; get_running_version() { echo 2.0.0; }; get_current_version() { echo 2.0.0; }
        backup_database() { echo backup >> '$tmp/log'; kill -INT \$\$; sleep 1; return 0; }
        wait_for_backend_ready() { echo ready >> '$tmp/log'; }
        cmd_recover_encryption_keys"
    [ "$status" -ne 0 ]
    ! grep -qE '^(recover-begin|up|ready)' "$tmp/log"
    [ "$(tail -n 1 "$tmp/log" | cut -d' ' -f1)" = stop ]
    [ -e "$(marker)" ]
}
