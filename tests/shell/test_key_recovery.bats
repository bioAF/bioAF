#!/usr/bin/env bats
# ./bioaf recover-encryption-keys (nov_sec plan 08B.3): offline keyring recovery from a published Fernet key.
#
# Docker and the host keyring program are stand-ins that log each call (with the image tag the call was scoped to),
# so these tests prove the order, the image each step runs in, the Work Node gate, the stops, the resumption, the
# deployment lock and that no server stays up after a failure. The real keyring steps, the recovery check and the
# rotation modes are covered in backend/tests/test_keyring_recovery.py and test_maintenance_recovery.py.

BIOAF_SCRIPT="$BATS_TEST_DIRNAME/../../bioaf"
DEPLOYMENTS="$BATS_TEST_DIRNAME/../../installer/deployments.sh"

setup() {
    # Owner-approved change (review round 1, finding 4): starting services resolves the host's log route; no test
    # reaches a real metadata service (this address refuses at once, so the host reads as local).
    export CLOUD_IDENTITY_METADATA=http://127.0.0.1:9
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
    *"app.cli.check_work_node_readiness"*)
        # The gate checks twice: before admission closes, and again once the old backend is frozen.
        count=$(( $(cat "$log.readiness" 2>/dev/null || echo 0) + 1 )); echo "$count" > "$log.readiness"
        echo "readiness $tag" >> "$log"
        if [ "$count" = 1 ]; then status_for READINESS; else status_for RECHECK; fi ;;
    *"app.cli.check_settings --signing-key"*) echo "signing-key $tag" >> "$log"; status_for SIGNING_KEY ;;
    *"up -d --no-deps nginx"*) echo "close-launches $tag" >> "$log"; status_for CLOSE ;;
    *" unpause backend"*) echo "unpause $tag" >> "$log"; exit 0 ;;
    *" pause backend"*) echo "pause $tag" >> "$log"; status_for PAUSE ;;
    *" kill backend"*) echo "kill $tag" >> "$log"; status_for KILL ;;
    *"ps -q backend"*) [ "${FAKE_BACKEND_DOWN:-0}" = 1 ] || echo cid-backend; exit 0 ;;
    *" stop "*) echo "stop $tag [$args]" >> "$log"; status_for STOP ;;
    *"backend-init recovery-prepare"*) echo "recovery-prepare $tag" >> "$log"; status_for RECOVERY_PREPARE ;;
    *"backend-init recovery-project"*) echo "recovery-project $tag" >> "$log"; status_for RECOVERY_PROJECT ;;
    *"backend-init prepare"*) echo "prepare $tag" >> "$log"; status_for PREPARE ;;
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
launch_marker() { echo "$tmp/update-gate/work-node-launch.closed"; }

# The recovery command with Docker, the database and the backup as stand-ins. The deployment lock is the real one.
# The upgrade handoff is a stand-in unless REAL_UPDATE=1; EXTRA runs last, to replace one more function.
recover() {
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" BIOAF_LAUNCH_DRAIN_SECONDS=0 "$@" bash -c "source '$BIOAF_SCRIPT' >/dev/null
        DC='$tmp/fake-dc --env-file $tmp/docker/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/docker/.env'
        host_python_require() { :; }; wait_for_db() { :; }
        ensure_host_dirs() { echo host-dirs >> '$tmp/log'; return \${FAKE_HOST_DIRS_STATUS:-0}; }
        get_running_version() { echo 1.0.0; }; get_current_version() { echo \${FAKE_CHECKOUT:-2.0.0}; }
        verify_release_images() { echo \"published \$1\" >> '$tmp/log'; return \${FAKE_PUBLISHED_STATUS:-0}; }
        backup_database() { echo \"backup \$1\" >> '$tmp/log'; return \${FAKE_BACKUP_STATUS:-0}; }
        wait_for_backend_ready() { echo ready >> '$tmp/log'; return \${FAKE_READY_STATUS:-0}; }
        if [ \"\${REAL_UPDATE:-0}\" != 1 ]; then
            cmd_update() { echo \"handoff update \$*\" >> '$tmp/log'; [ \"\${FAKE_HANDOFF_STATUS:-0}\" = 0 ] || exit 1; }
        fi
        eval \"\${EXTRA:-:}\"
        cmd_recover_encryption_keys \${RECOVER_ARGS:-}"
}

steps() { cut -d' ' -f1 "$tmp/log" | tr '\n' ' '; }
tag_of() { grep "^$1 " "$tmp/log" | cut -d' ' -f2 | sort -u | tr '\n' ' '; }

CHECKS="recover-status probe-backend probe-init signing-key"
PROJECT="host-dirs recovery-project"
GATE="readiness close-launches pause readiness"
OFFLINE="kill stop backup recover-begin recovery-prepare rotate-dry-run rotate verify recover-retire prepare"

@test "recovery gates Work Nodes, runs offline in order and starts services only after strict admission" {
    recover
    [ "$status" -eq 0 ]
    [ "$(steps)" = "$CHECKS $PROJECT $GATE $OFFLINE up ready " ]
    grep -q '^stop .*stop backend notebook-gateway\]' "$tmp/log"
    grep -q "^backup $tmp/backups/bioaf_.*_before_key_recovery.sql.gz" "$tmp/log"
    grep -q "^recover-begin --env-file $tmp/docker/.env --backup-dir $tmp/backups$" "$tmp/log"
    grep -q "^recover-retire --env-file $tmp/docker/.env$" "$tmp/log"
    grep -q '^up .*up -d --no-deps --force-recreate backend notebook-gateway\]' "$tmp/log"
    [ ! -e "$(marker)" ]
    [ ! -e "$(launch_marker)" ]
    [ ! -e "$tmp/update-status/current.json" ]
}

@test "after an upgrade refused for a published key, recovery runs in the checked-out release and completes the upgrade" {
    # The update checked out v2.0.0 and pulled its images, then its strict preflight refused the keyring, so
    # docker/.env still pins the installed v1.0.0. That release may predate backend-init and keyring projection, so
    # nothing of it runs again: every step, including the Work Node checks, uses v2.0.0, and the activation is the
    # update to v2.0.0 in this same process.
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/docker/.env"
    recover
    [ "$status" -eq 0 ]
    for step in probe-backend probe-init signing-key readiness recovery-prepare rotate-dry-run rotate verify prepare; do
        [ "$(tag_of "$step")" = "@v2.0.0 " ]
    done
    [ "$(steps)" = "$CHECKS published $PROJECT $GATE $OFFLINE handoff " ]
    grep -q '^published 2.0.0$' "$tmp/log"
    grep -q '^handoff update 2.0.0 --yes$' "$tmp/log"
    ! grep -qE '^(up|ready)' "$tmp/log"
    [ ! -e "$(marker)" ]
}

@test "the upgrade handoff keeps the deployment lock: nothing else can take it while the update runs" {
    # The real update (its retry path: the backend is stopped and the checkout is the target), with a contender
    # trying the real lock from another process at its first step. Its failure keeps recovery's protection.
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/docker/.env"
    recover REAL_UPDATE=1 EXTRA="
        # As on a host: with the backend stopped, the running version falls back to the checkout's.
        get_running_version() { echo 2.0.0; }
        # Every (re)opening of the lock file is logged: reopening fd 9 would release the held lock for a moment.
        eval \"real_\$(declare -f deploy_lock)\"
        deploy_lock() { echo lock >> '$tmp/log'; real_deploy_lock; }
        update_settings_preflight() {
            rc=0; SCRIPT_DIR='$tmp' bash -c \"source '$DEPLOYMENTS'; deploy_lock\" || rc=\$?
            echo \"contender \$rc\" >> '$tmp/log'
            update_failed settings_preflight 'stand-in preflight failure'
        }"
    [ "$status" -ne 0 ]
    grep -q '^contender 75$' "$tmp/log"
    [ "$(grep -c '^lock$' "$tmp/log")" = 1 ]
    [[ "$output" == *"stand-in preflight failure"* ]]
    [[ "$output" != *"Another bioAF update, build or setup is running"* ]]
    [ -e "$(marker)" ]
    [ "$(tail -n 1 "$tmp/log" | cut -d' ' -f1)" = stop ]
}

@test "a failed upgrade handoff keeps the recovery unfinished and the services stopped" {
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/docker/.env"
    recover FAKE_HANDOFF_STATUS=1
    [ "$status" -ne 0 ]
    [ -e "$(marker)" ]
    [ "$(tail -n 1 "$tmp/log" | cut -d' ' -f1)" = stop ]
    [ ! -e "$(launch_marker)" ]
}

@test "a staged upgrade whose release images are not published stops before anything changes" {
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/docker/.env"
    recover FAKE_PUBLISHED_STATUS=1
    [ "$status" -ne 0 ]
    ! grep -qE '^(readiness|pause|stop|backup|recover-begin|handoff)' "$tmp/log"
    [ ! -e "$(marker)" ]
}

@test "a published signing key stops recovery before anything changes" {
    for code in 78 1; do
        rm -f "$tmp/log"
        recover "FAKE_SIGNING_KEY_STATUS=$code"
        [ "$status" -ne 0 ]
        ! grep -qE '^(readiness|pause|stop|backup|recover-begin)' "$tmp/log"
        [ ! -e "$(marker)" ]
        [[ "$output" == *"nothing was changed"* ]]
    done
    recover FAKE_SIGNING_KEY_STATUS=78
    [[ "$output" == *"SECRET_KEY"* ]]
}

@test "the key projection the readiness checker needs is prepared first, in the recovery release" {
    # An older installation can have valid keys in docker/.env and no projection; the checker loads settings from it.
    recover
    [ "$status" -eq 0 ]
    [ "$(tag_of recovery-project)" = "@v2.0.0 " ]
    [ "$(grep -c '^recovery-project' "$tmp/log")" = 1 ]
}

@test "a keyring that cannot be projected, or host directories that cannot be made, stop recovery unchanged" {
    for failing in RECOVERY_PROJECT HOST_DIRS; do
        rm -f "$tmp/log"
        recover "FAKE_${failing}_STATUS=1"
        [ "$status" -ne 0 ]
        ! grep -qE '^(readiness|pause|kill|stop|backup|recover-begin)' "$tmp/log"
        [ ! -e "$(marker)" ]
        [[ "$output" == *"nothing was changed"* ]]
    done
}

@test "a Work Node launched after the first check stops recovery with the old backend resumed" {
    # The recheck runs with launches closed and the old backend frozen, so a node launched just before is seen.
    recover FAKE_RECHECK_STATUS=3
    [ "$status" -ne 0 ]
    [ "$(steps)" = "$CHECKS $PROJECT $GATE unpause " ]
    [ ! -e "$(marker)" ]
    [ ! -e "$(launch_marker)" ]
    [ ! -e "$tmp/update-status/current.json" ]
    [[ "$output" == *"older work nodes"* ]]
}

@test "older work nodes at the first check stop recovery before launches close" {
    for code in 3 1; do
        rm -f "$tmp/log" "$tmp/log.readiness"
        recover "FAKE_READINESS_STATUS=$code"
        [ "$status" -ne 0 ]
        [ "$(steps)" = "$CHECKS $PROJECT readiness " ]
        [ ! -e "$(marker)" ]
        [ ! -e "$(launch_marker)" ]
    done
}

@test "launches that cannot be closed, or a backend that cannot be frozen, stop recovery unchanged" {
    for failing in CLOSE PAUSE; do
        rm -f "$tmp/log" "$tmp/log.readiness"
        recover "FAKE_${failing}_STATUS=1"
        [ "$status" -ne 0 ]
        ! grep -qE '^(kill|stop|backup|recover-begin)' "$tmp/log"
        [ ! -e "$(marker)" ]
        [ ! -e "$(launch_marker)" ]
    done
}

@test "a rerun after retirement on an older installed release resumes with the upgrade" {
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/docker/.env"
    mkdir -p "$tmp/host-state"; echo v2.0.0 > "$(marker)"
    recover FAKE_PHASE=unpublished FAKE_BACKEND_DOWN=1
    [ "$status" -eq 0 ]
    # The earlier run stopped the backend, so there is nothing to gate: no freeze of a stopped backend.
    [ "$(steps)" = "$CHECKS published $PROJECT stop prepare handoff " ]
    [ ! -e "$(marker)" ]
}

@test "images that cannot run recovery stop it before anything changes" {
    for probe in PROBE_BACKEND PROBE_INIT; do
        rm -f "$tmp/log"
        recover "FAKE_${probe}_STATUS=3"
        [ "$status" -ne 0 ]
        ! grep -qE '^(readiness|stop|backup|recover-begin|up)' "$tmp/log"
        [ ! -e "$(marker)" ]
        [[ "$output" == *"v2.0.0"* && "$output" == *"nothing was changed"* ]]
    done
}

@test "an unreadable checkout version stops recovery before anything changes" {
    recover FAKE_CHECKOUT=unknown
    [ "$status" -ne 0 ]
    ! grep -qE '^(probe|stop|backup|recover-begin)' "$tmp/log"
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
    [ "$(steps)" = "$CHECKS $PROJECT $GATE kill stop backup stop " ]
    [[ "$output" == *"stay stopped"* ]]
    [ -e "$(marker)" ]
    # The backend is down, so launches reopen at the proxy (nothing can accept them) and the stale-gate agent has
    # no pause to undo.
    [ ! -e "$(launch_marker)" ]
}

@test "each later failure leaves services stopped, keeps readers and the marker, and never leaves a server up" {
    for failing in KILL RECOVER_BEGIN RECOVERY_PREPARE DRY_RUN ROTATE VERIFY RECOVER_RETIRE PREPARE UP READY; do
        rm -f "$tmp/log" "$tmp/log.readiness" "$(marker)"
        recover "FAKE_${failing}_STATUS=1"
        [ "$status" -ne 0 ]
        # Whatever ran last, the services were stopped again after it.
        [ "$(tail -n 1 "$tmp/log" | cut -d' ' -f1)" = stop ]
        [[ "$output" == *"stay stopped"* && "$output" == *"resumes"* ]]
        [ -e "$(marker)" ]
        [ ! -e "$(launch_marker)" ]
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
    recover FAKE_PHASE=unpublished FAKE_BACKEND_DOWN=1
    [ "$status" -eq 0 ]
    [ "$(steps)" = "$CHECKS $PROJECT stop prepare up ready " ]
    [[ "$output" == *"Resuming"* ]]
    [ ! -e "$(marker)" ]
}

@test "a rerun before retirement repeats the safe steps from the start" {
    mkdir -p "$tmp/host-state"; echo v2.0.0 > "$(marker)"
    recover FAKE_BACKEND_DOWN=1
    [ "$status" -eq 0 ]
    [ "$(steps)" = "$CHECKS $PROJECT ${OFFLINE#kill } up ready " ]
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

@test "an interruption after the services started stops them again and keeps the recovery unfinished" {
    recover EXTRA="wait_for_backend_ready() { echo ready >> '$tmp/log'; kill -TERM \$\$; command sleep 1; return 0; }"
    [ "$status" -ne 0 ]
    [ "$(tail -n 2 "$tmp/log" | cut -d' ' -f1 | tr '\n' ' ')" = "ready stop " ]
    [ -e "$(marker)" ]
    [[ "$output" == *"interrupted"* && "$output" == *"resumes"* ]]
}

@test "an interruption before the services start leaves them stopped too" {
    recover EXTRA="backup_database() { echo backup >> '$tmp/log'; kill -INT \$\$; command sleep 1; return 0; }"
    [ "$status" -ne 0 ]
    ! grep -qE '^(recover-begin|up|ready)' "$tmp/log"
    [ "$(tail -n 1 "$tmp/log" | cut -d' ' -f1)" = stop ]
    [ -e "$(marker)" ]
}

@test "an interruption during the Work Node gate resumes the old backend and changes nothing" {
    recover EXTRA="sleep() { kill -TERM \$\$; command sleep 0.2; }"
    [ "$status" -ne 0 ]
    grep -q '^unpause' "$tmp/log"
    ! grep -qE '^(kill|stop|backup)' "$tmp/log"
    [ ! -e "$(marker)" ]
    [ ! -e "$(launch_marker)" ]
}

@test "the stale-gate agent never restarts a backend that an unfinished recovery stopped" {
    mkdir -p "$tmp/host-state" "$tmp/update-gate"; echo v2.0.0 > "$(marker)"; echo recovery > "$(launch_marker)"
    run env FAKE_LOG="$tmp/log" bash -c "source '$BIOAF_SCRIPT' >/dev/null
        DC='$tmp/fake-dc --env-file $tmp/docker/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/docker/.env'
        cmd_release_stale_update_gate"
    [ "$status" -eq 0 ]
    ! grep -qE '^(up|unpause)' "$tmp/log" 2>/dev/null
}

# --- lifecycle commands and recovery --------------------------------------------------------------------------------

lifecycle() {
    run env FAKE_LOG="$tmp/log" bash -c "source '$BIOAF_SCRIPT' >/dev/null
        DC='$tmp/fake-dc --env-file $tmp/docker/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/docker/.env'
        host_python_require() { :; }; $1"
}

hold_lock() {
    SCRIPT_DIR="$tmp" bash -c "source '$DEPLOYMENTS'; deploy_lock && sleep 30" &
    holder=$!
    for _ in $(seq 1 50); do [ -e "$tmp/host-state/deployment.lock" ] && break; sleep 0.1; done
    sleep 0.5
}

release_lock() { pkill -P "$holder" 2>/dev/null || true; kill "$holder" 2>/dev/null || true; }

@test "recovery refuses while another operation holds the deployment lock" {
    hold_lock
    recover
    release_lock
    [ "$status" -ne 0 ]
    ! grep -qE '^(readiness|stop|backup)' "$tmp/log" 2>/dev/null
}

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

@test "recovery resolves the host's log route before it stops anything, and refuses when it cannot" {
    # Review round 1, finding 4: same-version recovery recreated the backend and gateway without the logging override.
    recover EXTRA="ensure_cloud_logging() { echo route >> '$tmp/log'; return 1; }"
    [ "$status" -ne 0 ]
    grep -q '^route' "$tmp/log"
    ! grep -qE '^(stop|backup|recover-begin|up)' "$tmp/log"
    [ ! -e "$(marker)" ]
}

@test "recovery starts the services through the resolved route, with its logging override" {
    recover EXTRA="ensure_cloud_logging() { DC=\"\$DC -f $tmp/docker/docker-compose.logging-ec2.yml\"; HOST_LOG_COLLECTION=none; }"
    [ "$status" -eq 0 ]
    grep -q '^up .*-f .*docker-compose.logging-ec2.yml.*up -d --no-deps --force-recreate backend notebook-gateway\]' "$tmp/log"
}
