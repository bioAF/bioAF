#!/usr/bin/env bats
# Host maintenance interlocks (dec-sec step 00). While a maintenance operation's journal
# (host-state/os-upgrade.json) is open, nothing else may restart or change bioAF: start, restart, setup,
# update and build refuse; an update refuses as busy so the update agent keeps its request for later;
# the stale-update-gate cleanup and certificate renewal wait. Stop and status stay available (the
# emergency stop and read-only diagnosis). The maintenance operation itself starts services only with
# its own operation ID. The journal survives reboots, unlike the deployment lock.

BIOAF_SCRIPT="$BATS_TEST_DIRNAME/../../bioaf"

setup() {
    # Owner-approved change (review round 1, finding 4): starting a container resolves the host's log route, so no
    # test may reach a real metadata service; this address refuses at once and the host reads as local.
    export CLOUD_IDENTITY_METADATA=http://127.0.0.1:9
    TMP="$(mktemp -d)"
    mkdir -p "$TMP/host-state" "$TMP/update-gate" "$TMP/docker"
    chmod 700 "$TMP/host-state"
    : > "$TMP/docker/.env"
    printf '#!/bin/sh\nexit 1\n' > "$TMP/no-docker"
    chmod +x "$TMP/no-docker"
    export DEPLOY_DOCKER="$TMP/no-docker"
}

teardown() {
    rm -rf "$TMP"
}

open_journal() {
    printf '{"schema": 1, "operation_id": "op-1234", "kind": "os_upgrade", "phase": "%s", "target": "26.04"}\n' \
        "${1:-upgrading}" > "$TMP/host-state/os-upgrade.json"
}

# in_bioaf <shell>: source ./bioaf against the test checkout, with docker and service steps stubbed.
in_bioaf() {
    run bash -c "source '$BIOAF_SCRIPT' >/dev/null; SCRIPT_DIR='$TMP'; ENV_FILE='$TMP/docker/.env'
        DC='echo dc'; host_python_require() { :; }; ensure_pinned_image_tag() { :; }; ensure_backups_dir() { :; }
        wait_for_db() { :; }; cmd_status() { :; }; sleep() { :; }; ensure_cloud_logging() { :; }
        ensure_update_agent() { :; }; ensure_host_maintenance() { :; }; prepare_backend_init() { :; }
        $1"
}

@test "with no journal, start proceeds" {
    in_bioaf "cmd_start"
    [ "$status" -eq 0 ]
    [[ "$output" == *"All services started"* ]]
}

@test "an open journal makes start and restart refuse, starting nothing" {
    open_journal
    for cmd in cmd_start cmd_restart; do
        in_bioaf "$cmd"
        [ "$status" -ne 0 ]
        [[ "$output" == *"Host maintenance is in progress"* ]]
        [[ "$output" != *"dc up"* ]]
    done
}

@test "an open journal makes update refuse as busy, so the agent keeps the request" {
    open_journal
    in_bioaf "get_running_version() { echo 1.0.0; }; cmd_update 2.0.0 --yes"
    [ "$status" -eq 75 ]
    [[ "$output" == *"Host maintenance is in progress"* ]]
}

@test "an open journal makes setup and build refuse" {
    open_journal
    in_bioaf "cmd_setup"
    [ "$status" -ne 0 ]
    [[ "$output" == *"Host maintenance is in progress"* ]]
    in_bioaf "cmd_build"
    [ "$status" -ne 0 ]
    [[ "$output" == *"Host maintenance is in progress"* ]]
}

@test "stop and status still work during maintenance" {
    open_journal
    in_bioaf "stop_lock() { :; }; cmd_stop"
    [ "$status" -eq 0 ]
    [[ "$output" == *"dc stop nginx"* ]]
}

@test "the stale update gate is left alone during maintenance" {
    open_journal
    : > "$TMP/update-gate/work-node-launch.closed"
    in_bioaf "deploy_lock() { echo LOCKED; }; cmd_release_stale_update_gate"
    [ "$status" -eq 0 ]
    [[ "$output" != *LOCKED* ]]
    [ -e "$TMP/update-gate/work-node-launch.closed" ]
}

@test "the maintenance operation starts services only with its own operation ID" {
    open_journal validating
    in_bioaf "BIOAF_MAINTENANCE_OPERATION=op-1234 cmd_start"
    [ "$status" -eq 0 ]
    [[ "$output" == *"All services started"* ]]
    in_bioaf "BIOAF_MAINTENANCE_OPERATION=op-9999 cmd_start"
    [ "$status" -ne 0 ]
}

@test "a completed journal does not block anything" {
    open_journal completed
    in_bioaf "cmd_start"
    [ "$status" -eq 0 ]
}

@test "a damaged or unreadable journal blocks, because maintenance may be under way" {
    printf 'not json' > "$TMP/host-state/os-upgrade.json"
    in_bioaf "cmd_start"
    [ "$status" -ne 0 ]
    [[ "$output" == *"Host maintenance"* ]]
}

@test "the update agent skips certificate renewal during maintenance" {
    open_journal
    mkdir -p "$TMP/host-state/tls" "$TMP/scripts" "$TMP/update-requests" "$TMP/installer"
    echo digest > "$TMP/host-state/tls/acme-installed"
    cp "$BATS_TEST_DIRNAME/../../scripts/update-agent.sh" "$BATS_TEST_DIRNAME/../../scripts/update_host_io.py" "$TMP/scripts/"
    printf '#!/usr/bin/env bash\necho "$*" >> "%s/calls"\n' "$TMP" > "$TMP/bioaf"
    chmod +x "$TMP/bioaf"
    run bash -c "source '$TMP/scripts/update-agent.sh'; maybe_renew_certificate"
    [ "$status" -eq 0 ]
    [ ! -e "$TMP/calls" ]
}
