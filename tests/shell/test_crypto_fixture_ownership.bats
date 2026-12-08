#!/usr/bin/env bats
# Deciding whether a test run's owner has ended (dec-sec step 01). Only a process that certainly does not exist
# on this host counts as ended; a process the caller may not signal (another user's, or a system process) is
# alive as far as cleanup is concerned, and anything uncertain keeps its resources. No Docker needed.

ended() { run bash -c 'source "$1"; crypto_owner_ended "$2" "$3"' _ "$BATS_TEST_DIRNAME/crypto_fixture.bash" "$1" "$2"; }
host() { bash -c 'source "$1"; _crypto_host' _ "$BATS_TEST_DIRNAME/crypto_fixture.bash"; }

@test "a process this user may not signal is not ended" {
    [ "$(id -u)" -ne 0 ] || skip "root may signal every process"
    # PID 1 always exists and belongs to root: kill -0 fails with permission denied.
    ended "$(host)" 1
    [ "$status" -ne 0 ]
}

@test "a process that does not exist on this host is ended" {
    local pid
    sleep 0 & pid=$!
    wait "$pid"
    ended "$(host)" "$pid"
    [ "$status" -eq 0 ]
}

@test "a live process of this user is not ended" {
    ended "$(host)" "$$"
    [ "$status" -ne 0 ]
}

@test "another host's run, or an unreadable owner, is never ended here" {
    ended other-host.example 999999
    [ "$status" -ne 0 ]
    ended "$(host)" ""
    [ "$status" -ne 0 ]
    ended "$(host)" "12x"
    [ "$status" -ne 0 ]
}
