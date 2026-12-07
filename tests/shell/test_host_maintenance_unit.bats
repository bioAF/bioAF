#!/usr/bin/env bats
# shellcheck disable=SC2016  # stub bodies are single-quoted on purpose: they expand when the stub runs
# The host maintenance agent's systemd unit (dec-sec step 00): rendered for this checkout and account,
# reconciled like the update agent's unit (an operator's own unit is never replaced), validated before
# activation, and independent of Docker. The fixed operations the backend may request publish the agent's
# public key and complete enrollment from bioAF's offer.

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"

setup() {
    TEST_DIR="$(mktemp -d)"
    BIN="$TEST_DIR/bin"
    export FAKE_LOG="$TEST_DIR/log"
    mkdir -p "$BIN" "$TEST_DIR/etc" "$TEST_DIR/repo"
    : > "$FAKE_LOG"
    cp -R "$REPO/installer" "$REPO/docker" "$REPO/scripts" "$TEST_DIR/repo/"
    cp "$REPO/bioaf" "$TEST_DIR/repo/"
    printf '#!/bin/sh\n[ "$1" = -n ] && shift\n"$@"\n' > "$BIN/sudo"
    printf '#!/usr/bin/env bash\necho "systemctl $*" >> "$FAKE_LOG"\ncase "$1" in is-active) exit "${FAKE_ACTIVE:-0}" ;; esac\nexit 0\n' > "$BIN/systemctl"
    printf '#!/usr/bin/env bash\necho "systemd-analyze $* first=$(head -1 "$2")" >> "$FAKE_LOG"\nexit "${FAKE_VERIFY_STATUS:-0}"\n' > "$BIN/systemd-analyze"
    chmod +x "$BIN"/*
}

teardown() {
    rm -rf "$TEST_DIR"
}

reconcile() {
    run bash -c "source '$TEST_DIR/repo/bioaf' >/dev/null; export PATH='$BIN':\"\$PATH\"
        SCRIPT_DIR='$TEST_DIR/repo'; HOST_MAINTENANCE_UNIT='$TEST_DIR/etc/bioaf-host-maintenance.service'
        host_maintenance_agent_reconcile"
}

@test "the unit is rendered for this checkout and account, validated, enabled and started" {
    reconcile
    [ "$status" -eq 0 ]
    local unit="$TEST_DIR/etc/bioaf-host-maintenance.service"
    grep -q "ExecStart=/usr/bin/env python3 -I $TEST_DIR/repo/scripts/host_maintenance_agent.py run $TEST_DIR/repo" "$unit"
    grep -q "User=$(whoami)" "$unit"
    grep -q '^# bioaf-managed: host-maintenance-unit/v1' "$unit"
    grep -q 'systemd-analyze verify' "$FAKE_LOG"
    grep -q 'systemctl enable bioaf-host-maintenance' "$FAKE_LOG"
    grep -q 'systemctl restart bioaf-host-maintenance' "$FAKE_LOG"
}

@test "the unit does not depend on Docker" {
    run grep -E '^(Requires|After|BindsTo)=.*docker' "$REPO/docker/bioaf-host-maintenance.service"
    [ "$status" -ne 0 ]
}

@test "an unchanged unit is left alone and the agent is not restarted" {
    reconcile
    : > "$FAKE_LOG"
    reconcile
    [ "$status" -eq 0 ]
    run grep -q 'systemctl restart' "$FAKE_LOG"
    [ "$status" -ne 0 ]
}

@test "an operator's own unit is never replaced" {
    printf '[Unit]\nDescription=mine\n' > "$TEST_DIR/etc/bioaf-host-maintenance.service"
    reconcile
    [ "$status" -ne 0 ]
    grep -q 'Description=mine' "$TEST_DIR/etc/bioaf-host-maintenance.service"
}

@test "a unit systemd rejects is not installed" {
    FAKE_VERIFY_STATUS=1 reconcile
    [ "$status" -ne 0 ]
    [ ! -e "$TEST_DIR/etc/bioaf-host-maintenance.service" ]
}

@test "the backend may request the agent key and enrollment only as fixed operations" {
    run python3 -I "$REPO/scripts/update_host_io.py" read-trigger "$TEST_DIR/repo" x.json
    for op in host-maintenance-keygen host-maintenance-enroll; do
        mkdir -p "$TEST_DIR/repo/update-requests"
        printf '{"operation": "%s"}' "$op" > "$TEST_DIR/repo/update-requests/op.json"
        run python3 -I "$REPO/scripts/update_host_io.py" read-trigger "$TEST_DIR/repo" op.json
        [[ "$output" == "op	$op	-" ]]
    done
    printf '{"operation": "host-maintenance-enroll", "portal_url": "https://evil"}' > "$TEST_DIR/repo/update-requests/op.json"
    run python3 -I "$REPO/scripts/update_host_io.py" read-trigger "$TEST_DIR/repo" op.json
    [[ "$output" == rejected* ]]
}
