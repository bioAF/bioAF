#!/usr/bin/env bats
# shellcheck disable=SC2016  # stub bodies are single-quoted on purpose: they expand when the stub runs
# Host maintenance steps (dec-sec step 00): `./bioaf host-os step <name> <operation> ...`, the fixed
# operations the host maintenance agent runs for one browser-started maintenance operation. Every step
# is idempotent for its operation, refuses another operation's journal, and never touches the OS before
# a verified recovery point. Commands are stubs that log; nothing here changes the machine.

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"

setup() {
    # Owner-approved change (review round 1, finding 4): starting a container resolves the host's log route, so no
    # test may reach a real metadata service; this address refuses at once and the host reads as local.
    export CLOUD_IDENTITY_METADATA=http://127.0.0.1:9
    TEST_DIR="$(mktemp -d)"
    ROOT="$TEST_DIR/root"
    STUBS="$TEST_DIR/bin"
    export CALL_LOG="$TEST_DIR/calls.log"
    mkdir -p "$ROOT/etc" "$ROOT/run" "$STUBS"
    : > "$CALL_LOG"
    printf 'ID=ubuntu\nVERSION_ID="22.04"\nVERSION_CODENAME=jammy\n' > "$ROOT/etc/os-release"
    ln -s "$(command -v python3)" "$STUBS/python3"
    stub sudo 'if [ "$1" = -n ]; then shift; fi; "$@"'
    stub dpkg 'case "$1" in --print-architecture) echo "${FAKE_ARCH:-amd64}" ;; --audit) [ -z "${FAKE_DPKG_AUDIT:-}" ] || echo "$FAKE_DPKG_AUDIT" ;; esac'
    stub df 'case "$*" in *-i*) printf "Filesystem Inodes IUsed IFree IUse%% Mounted\n/dev/root 1000 %s %s x /\n" "${FAKE_IUSED:-100}" "$((1000 - ${FAKE_IUSED:-100}))" ;; *) printf "Filesystem 1-blocks Used Available Capacity Mounted\n/dev/root %s %s %s x /\n" 32000000000 "$((32000000000 - ${FAKE_FREE:-20000000000}))" "${FAKE_FREE:-20000000000}" ;; esac'
    stub docker 'case "$*" in
        *"exec -T backend python -m app.cli.host_maintenance"*) args="$*"; echo "cli ${args##*host_maintenance }" >> "$CALL_LOG.cli"; exit "${FAKE_CLI_STATUS:-0}" ;;
        "info --format {{.DockerRootDir}}") echo /var/lib/docker ;;
    esac'
    stub uname 'echo 6.8.0-1015-gcp'

    CHECKOUT="$TEST_DIR/checkout"
    mkdir -p "$CHECKOUT/scripts" "$CHECKOUT/docker" "$CHECKOUT/update-status" "$CHECKOUT/update-gate"
    cp "$REPO/bioaf" "$CHECKOUT/"
    cp -R "$REPO/installer" "$CHECKOUT/"
    cp "$REPO/scripts/"*.py "$CHECKOUT/scripts/"
    : > "$CHECKOUT/docker/.env"
}

teardown() {
    rm -rf "$TEST_DIR"
}

stub() {
    printf '#!/usr/bin/env bash\necho "%s $*" >> "$CALL_LOG"\n%s\n' "$1" "$2" > "$STUBS/$1"
    chmod +x "$STUBS/$1"
}

step() {
    run env PATH="$STUBS:/usr/bin:/bin" BIOAF_HOST_ROOT="$ROOT" bash "$CHECKOUT/bioaf" host-os step "$@"
}

journal_field() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2]))' "$CHECKOUT/host-state/os-upgrade.json" "$1"; }

readiness_snapshot() {
    # readiness_snapshot <operation> <ready> [age-seconds]
    python3 - "$CHECKOUT/update-status/host-maintenance-readiness.json" "$1" "$2" "${3:-0}" <<'PY'
import datetime, json, sys
path, op, ready, age = sys.argv[1], sys.argv[2], sys.argv[3] == "true", int(sys.argv[4])
at = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(seconds=age)
cats = [{"name": "work_nodes", "state": "clear" if ready else "blocking", "count": 0 if ready else 1, "items": [] if ready else ["Work Node session 4 (running)"], "reason": None}]
json.dump({"schema": 1, "operation_id": op, "computed_at": at.isoformat(), "ready": ready, "categories": cats}, open(path, "w"))
PY
}

# -- preflight ------------------------------------------------------------------------------------

@test "preflight on a healthy 22.04 host passes and names both stages to 26.04" {
    step preflight op-1 26.04
    [ "$status" -eq 0 ]
    [[ "$output" == *'"ok": true'* ]]
    [[ "$output" == *'"stages": ["24.04", "26.04"]'* ]]
}

@test "preflight refuses targets that are not this host's next LTS path, and other architectures" {
    step preflight op-1 28.04
    [ "$status" -eq 3 ]
    [[ "$output" == *unsupported_target* ]]
    FAKE_ARCH=arm64 step preflight op-1 26.04
    [ "$status" -eq 3 ]
    [[ "$output" == *unsupported_architecture* ]]
}

@test "preflight refuses a release upgrade when Docker comes from a source bioAF does not manage" {
    mkdir -p "$ROOT/etc/apt/sources.list.d"
    printf 'deb [signed-by=/etc/apt/keyrings/corp.gpg] https://mirror.corp.example/docker jammy stable\n' \
        > "$ROOT/etc/apt/sources.list.d/docker.list"
    step preflight op-1 26.04
    [ "$status" -eq 3 ]
    [[ "$output" == *'docker_source_custom'* ]]
    grep -q 'mirror.corp.example' "$ROOT/etc/apt/sources.list.d/docker.list"
    printf 'deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu jammy stable\n' \
        > "$ROOT/etc/apt/sources.list.d/docker.list"
    step preflight op-1 26.04
    [ "$status" -eq 0 ]
}

@test "preflight on a host already at the target has nothing to do" {
    printf 'ID=ubuntu\nVERSION_ID="26.04"\nVERSION_CODENAME=resolute\n' > "$ROOT/etc/os-release"
    step preflight op-1 26.04
    [ "$status" -eq 3 ]
    [[ "$output" == *already_current* ]]
}

@test "preflight refuses broken packages, low disk space and low inodes" {
    FAKE_DPKG_AUDIT="The following packages are only half configured" step preflight op-1 26.04
    [ "$status" -eq 3 ]
    [[ "$output" == *packages_unhealthy* ]]
    FAKE_FREE=1000000000 step preflight op-1 26.04
    [[ "$output" == *disk_space_low* ]]
    FAKE_IUSED=950 step preflight op-1 26.04
    [[ "$output" == *inodes_low* ]]
}

@test "preflight refuses while an update, key recovery or another maintenance is unfinished" {
    mkdir -p "$CHECKOUT/host-state"
    : > "$CHECKOUT/host-state/key-recovery-in-progress"
    step preflight op-1 26.04
    [[ "$output" == *key_recovery_unfinished* ]]
    rm "$CHECKOUT/host-state/key-recovery-in-progress"
    : > "$CHECKOUT/update-gate/release-unknown"
    step preflight op-1 26.04
    [[ "$output" == *release_unknown* ]]
    rm "$CHECKOUT/update-gate/release-unknown"
    python3 -I "$CHECKOUT/scripts/host_maintenance_journal.py" begin "$CHECKOUT/host-state" op-0 os_upgrade 26.04 26.04
    step preflight op-1 26.04
    [[ "$output" == *maintenance_open* ]]
}

@test "preflight changes nothing" {
    step preflight op-1 26.04
    [ ! -e "$CHECKOUT/host-state/os-upgrade.json" ]
    run grep -E '^(apt-get|apt-mark|do-release-upgrade|systemctl) ' "$CALL_LOG"
    [ "$status" -ne 0 ]
}

# -- begin, admission, readiness, refuse -----------------------------------------------------------

@test "begin opens the journal for the computed stages" {
    step begin op-1 os_upgrade 26.04
    [ "$status" -eq 0 ]
    [ "$(journal_field stage)" = 24.04 ]
    [ "$(journal_field phase)" = preflight ]
}

@test "close-admission closes the backend's admission, not the update's launch gate, and records draining" {
    # Found live: the update's gate answers Work Node launches with "bioAF is updating" during maintenance.
    step begin op-1 os_upgrade 26.04
    step close-admission op-1
    [ "$status" -eq 0 ]
    grep -qx 'cli admission-close op-1' "$CALL_LOG.cli"
    [ ! -e "$CHECKOUT/update-gate/work-node-launch.closed" ]
    [ "$(journal_field phase)" = draining ]
}

@test "close-admission held by another operation fails without changing the journal" {
    step begin op-1 os_upgrade 26.04
    FAKE_CLI_STATUS=3 step close-admission op-1
    [ "$status" -ne 0 ]
    [ "$(journal_field phase)" = preflight ]
}

@test "readiness is ready only from a fresh snapshot of this operation" {
    step begin op-1 os_upgrade 26.04
    readiness_snapshot op-1 true
    step readiness op-1
    [ "$status" -eq 0 ]
    readiness_snapshot op-1 false
    step readiness op-1
    [ "$status" -eq 3 ]
    [[ "$output" == *"Work Node session 4"* ]]
    readiness_snapshot op-1 true 120
    step readiness op-1
    [ "$status" -eq 4 ]
    readiness_snapshot op-2 true
    step readiness op-1
    [ "$status" -eq 4 ]
    rm "$CHECKOUT/update-status/host-maintenance-readiness.json"
    step readiness op-1
    [ "$status" -eq 4 ]
}

@test "refuse before any change reopens admission and discards the journal" {
    step begin op-1 os_upgrade 26.04
    step close-admission op-1
    step refuse op-1 drain_timeout
    [ "$status" -eq 0 ]
    grep -qx 'cli admission-reopen op-1' "$CALL_LOG.cli"
    [ ! -e "$CHECKOUT/update-gate/work-node-launch.closed" ]
    [ ! -e "$CHECKOUT/host-state/os-upgrade.json" ]
}

@test "steps for another operation are refused" {
    step begin op-1 os_upgrade 26.04
    step close-admission op-2
    [ "$status" -ne 0 ]
    step refuse op-2 x
    [ "$status" -ne 0 ]
    [ -e "$CHECKOUT/host-state/os-upgrade.json" ]
}

@test "an unknown step is refused" {
    step reboot-now op-1
    [ "$status" -eq 2 ]
}

# -- The deployment lock ------------------------------------------------------------------------------------

hold_deploy_lock() {
    mkdir -p "$CHECKOUT/host-state"
    python3 -c '
import fcntl, sys, time
f = open(sys.argv[1], "a"); fcntl.flock(f, fcntl.LOCK_EX); open(sys.argv[2], "w").close(); time.sleep(60)
' "$CHECKOUT/host-state/deployment.lock" "$TEST_DIR/locked" &
    LOCK_PID=$!
    for _ in $(seq 50); do [ -e "$TEST_DIR/locked" ] && break; sleep 0.1; done
}

@test "maintenance does not begin while a deployment holds the lock, and preflight says why" {
    hold_deploy_lock
    step preflight op-1 26.04
    [ "$status" -eq 3 ]
    [[ "$output" == *'deployment_in_progress'* ]]
    step begin op-1 os_upgrade 26.04
    [ "$status" -eq 3 ]
    [ ! -e "$CHECKOUT/host-state/os-upgrade.json" ]
    kill "$LOCK_PID"; wait "$LOCK_PID" 2>/dev/null || true
    step begin op-1 os_upgrade 26.04
    [ "$status" -eq 0 ]
}

@test "a deployment that takes the lock after maintenance began refuses as busy" {
    step begin op-1 os_upgrade 26.04
    [ "$status" -eq 0 ]
    run env PATH="$STUBS:/usr/bin:/bin" BIOAF_HOST_ROOT="$ROOT" bash -c "source '$CHECKOUT/bioaf' >/dev/null; deploy_begin update v2026.12.20"
    [ "$status" -eq 75 ]
    [[ "$output" == *"maintenance"* ]]
}

@test "preflight treats a deb822 Docker source as the organization's" {
    mkdir -p "$ROOT/etc/apt/sources.list.d"
    printf 'Types: deb\nURIs: https://download.docker.com/linux/ubuntu\nSuites: jammy\nComponents: stable\n' \
        > "$ROOT/etc/apt/sources.list.d/docker.sources"
    step preflight op-1 26.04
    [ "$status" -eq 3 ]
    [[ "$output" == *'docker_source_custom'* ]]
}
