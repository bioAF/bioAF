#!/usr/bin/env bats
# The S7 dind wrapper (tests/integration/candidate_update_in_dind.sh; dec-sec step 05) with a fake docker.
#
# The wrapper creates its privileged container through the verified fixture lifecycle (tests/shell/crypto_fixture.bash):
# labeled with its run, stale leftovers of ended runs removed first, and everything labeled with the run removed and
# verified gone at the end. A removal that fails, or a query that cannot answer, fails the wrapper even when the proof
# passed, and the evidence file says so. The proof's evidence and install log are copied out whatever happened.

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
WRAPPER="$REPO/tests/integration/candidate_update_in_dind.sh"

setup() {
    mkdir -p "$BATS_TEST_TMPDIR/bin" "$BATS_TEST_TMPDIR/staged"
    export FAKE_LOG="$BATS_TEST_TMPDIR/docker.log" FAKE_STATE="$BATS_TEST_TMPDIR/containers"
    : > "$FAKE_LOG"
    : > "$FAKE_STATE"
    cat > "$BATS_TEST_TMPDIR/bin/docker" <<'SH'
#!/usr/bin/env bash
echo "$*" >> "$FAKE_LOG"
case "$1" in
    info) exit 0 ;;
    run)
        # FAKE_LOCK: the evidence directory and its files stop being writable once the container exists.
        [ -z "${FAKE_LOCK:-}" ] || chmod a-w "$FAKE_LOCK" "$FAKE_LOCK"/*
        echo "fake-container" >> "$FAKE_STATE"; echo "fake-container"; exit 0 ;;
    ps)
        # FAKE_QUERY_FAILS_LATE: Docker stops answering once the container exists (the start's query still answers).
        [ -n "${FAKE_QUERY_FAILS_LATE:-}" ] && grep -q "^run " "$FAKE_LOG" && exit 1
        cat "$FAKE_STATE"; exit 0 ;;
    network | volume) [ "$2" = ls ] && exit 0; exit 0 ;;
    image) exit 0 ;;
    rm) [ -n "${FAKE_RM_FAILS:-}" ] && exit 1; : > "$FAKE_STATE"; exit 0 ;;
    exec)
        shift 2
        case "$1" in
            su) exit "${FAKE_PROOF_RC:-0}" ;;
            cat) [ -n "${FAKE_NO_EVIDENCE:-}" ] && exit 1; echo "PASS: S7 local proof"; exit 0 ;;
            find) echo "/home/op/work/bioaf-s7.x/install.log"; exit 0 ;;
            *) exit 0 ;;
        esac ;;
esac
exit 0
SH
    chmod +x "$BATS_TEST_TMPDIR/bin/docker"
    export PATH="$BATS_TEST_TMPDIR/bin:$PATH"
    EVIDENCE="$BATS_TEST_TMPDIR/evidence.txt"
}

teardown() {
    chmod -R u+w "$BATS_TEST_TMPDIR" 2>/dev/null || true
}

@test "an evidence destination that cannot be written is refused before any container exists" {
    run "$WRAPPER" v2026.12.26 "$BATS_TEST_TMPDIR/staged" "$BATS_TEST_TMPDIR/missing/evidence.txt"
    [ "$status" -ne 0 ]
    [[ "$output" == *"evidence"* ]]
    [ "$(grep -c "^run " "$FAKE_LOG")" -eq 0 ]
    mkdir "$BATS_TEST_TMPDIR/locked" && chmod a-w "$BATS_TEST_TMPDIR/locked"
    run "$WRAPPER" v2026.12.26 "$BATS_TEST_TMPDIR/staged" "$BATS_TEST_TMPDIR/locked/evidence.txt"
    [ "$status" -ne 0 ]
    [ "$(grep -c "^run " "$FAKE_LOG")" -eq 0 ]
}

@test "evidence that cannot be written at the end still leaves the container removed, and fails" {
    mkdir "$BATS_TEST_TMPDIR/out"
    FAKE_LOCK="$BATS_TEST_TMPDIR/out" run "$WRAPPER" v2026.12.26 "$BATS_TEST_TMPDIR/staged" "$BATS_TEST_TMPDIR/out/evidence.txt"
    [ "$status" -ne 0 ]
    grep -q "^rm -f -v" "$FAKE_LOG"
    [ ! -s "$FAKE_STATE" ]
    [[ "$output" == *"evidence"* ]]
}

@test "a clean run passes, labels its container with the run and records a verified cleanup" {
    run "$WRAPPER" v2026.12.26 "$BATS_TEST_TMPDIR/staged" "$EVIDENCE"
    [ "$status" -eq 0 ]
    grep -q "PASS: S7 local proof" "$EVIDENCE"
    grep -q "^cleanup: passed" "$EVIDENCE"
    grep -q -- "--label bioaf.test.run=" "$FAKE_LOG"
    grep -q -- "--label bioaf.test.owner=dec-sec-05-s7" "$FAKE_LOG"
    [ ! -s "$FAKE_STATE" ]
}

@test "a container that cannot be removed fails the run and the evidence says so, even after a passing proof" {
    FAKE_RM_FAILS=1 run "$WRAPPER" v2026.12.26 "$BATS_TEST_TMPDIR/staged" "$EVIDENCE"
    [ "$status" -ne 0 ]
    [[ "$output" == *"not removed"* ]]
    grep -q "PASS: S7 local proof" "$EVIDENCE"
    grep -q "^cleanup: FAILED" "$EVIDENCE"
}

@test "an unanswered cleanup query is not a clean cleanup" {
    FAKE_QUERY_FAILS_LATE=1 run "$WRAPPER" v2026.12.26 "$BATS_TEST_TMPDIR/staged" "$EVIDENCE"
    [ "$status" -ne 0 ]
    [[ "$output" == *"unverified"* ]]
    grep -q "^cleanup: FAILED" "$EVIDENCE"
}

@test "a failed proof keeps its evidence and install log, still cleans up and fails" {
    FAKE_PROOF_RC=1 run "$WRAPPER" v2026.12.26 "$BATS_TEST_TMPDIR/staged" "$EVIDENCE"
    [ "$status" -ne 0 ]
    grep -q "PASS: S7 local proof" "$EVIDENCE"
    grep -q "^cleanup: passed" "$EVIDENCE"
    [ -f "$EVIDENCE.install.log" ]
    grep -q "^rm -f -v" "$FAKE_LOG"
}
