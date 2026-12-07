#!/usr/bin/env bats
# The host maintenance journal (dec-sec step 00): scripts/host_maintenance_journal.py. One open operation
# at a time; every phase change is sequenced and atomic; once the host may have changed the journal can
# never be discarded, only completed or kept for recovery. It carries no secrets.

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"

setup() {
    STATE="$(mktemp -d)/host-state"
}

teardown() {
    rm -rf "$(dirname "$STATE")"
}

journal() { run python3 -I "$REPO/scripts/host_maintenance_journal.py" "$1" "$STATE" "${@:2}"; }
field() { python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))[sys.argv[2]])' "$STATE/os-upgrade.json" "$1"; }

@test "begin opens a journal with the stages, first stage and requested phase, privately" {
    journal begin op-1 os_upgrade 26.04 24.04,26.04
    [ "$status" -eq 0 ]
    [ "$(field phase)" = requested ]
    [ "$(field stage)" = 24.04 ]
    [ "$(field target)" = 26.04 ]
    [ "$(stat -f %Lp "$STATE/os-upgrade.json" 2>/dev/null || stat -c %a "$STATE/os-upgrade.json")" = 600 ]
}

@test "a second operation cannot open while one is open; the same one may retry" {
    journal begin op-1 os_upgrade 26.04 26.04
    journal begin op-2 os_upgrade 26.04 26.04
    [ "$status" -eq 3 ]
    journal begin op-1 os_upgrade 26.04 26.04
    [ "$status" -eq 0 ]
    [ "$(field operation_id)" = op-1 ]
}

@test "a completed journal makes way for the next operation" {
    journal begin op-1 os_upgrade 26.04 26.04
    journal close op-1
    journal begin op-2 pending_maintenance 26.04 26.04
    [ "$status" -eq 0 ]
    [ "$(field operation_id)" = op-2 ]
}

@test "phases are a closed set, and each change advances the sequence" {
    journal begin op-1 os_upgrade 26.04 26.04
    journal set op-1 phase draining
    [ "$(field sequence)" = 1 ]
    journal set op-1 phase quiescing
    [ "$(field sequence)" = 2 ]
    journal set op-1 phase reboot-now
    [ "$status" -eq 3 ]
    [ "$(field phase)" = quiescing ]
}

@test "only the owning operation may change the journal" {
    journal begin op-1 os_upgrade 26.04 26.04
    journal set op-2 phase draining
    [ "$status" -eq 3 ]
    [ "$(field phase)" = requested ]
}

@test "a journal may be discarded before the host changed, never after" {
    journal begin op-1 os_upgrade 26.04 26.04
    journal set op-1 phase snapshotting
    journal discard op-1
    [ "$status" -eq 0 ]
    [ ! -e "$STATE/os-upgrade.json" ]
    journal begin op-2 os_upgrade 26.04 26.04
    journal set op-2 phase upgrading
    journal set op-2 phase validating
    journal discard op-2
    [ "$status" -eq 3 ]
    [ "$(field phase)" = validating ]
}

@test "only allowlisted fields and plain values are stored" {
    journal begin op-1 os_upgrade 26.04 26.04
    journal set op-1 password hunter2
    [ "$status" -eq 3 ]
    journal set op-1 reason $'line\nbreak'
    [ "$status" -eq 3 ]
    journal record op-1 disks '[{"device": "sda", "id": "disk-1"}]'
    [ "$status" -eq 0 ]
    journal record op-1 secrets '{"x": 1}'
    [ "$status" -eq 3 ]
    run grep -c hunter2 "$STATE/os-upgrade.json"
    [ "$output" = 0 ]
}

@test "bad operation IDs, kinds, targets and stages are refused" {
    journal begin 'op 1' os_upgrade 26.04 26.04
    [ "$status" -eq 3 ]
    journal begin op-1 shell 26.04 26.04
    [ "$status" -eq 3 ]
    journal begin op-1 os_upgrade latest 26.04
    [ "$status" -eq 3 ]
    journal begin op-1 os_upgrade 26.04 ""
    [ "$status" -eq 3 ]
    [ ! -e "$STATE/os-upgrade.json" ]
}

@test "the journal the interlocks read reports the open operation" {
    journal begin op-1 os_upgrade 26.04 26.04
    journal set op-1 phase draining
    mkdir -p "$(dirname "$STATE")/x"
    run python3 -I "$REPO/scripts/update_host_io.py" maintenance-state "$(dirname "$STATE")"
    [ "$output" = "active op-1 draining" ]
}
