#!/usr/bin/env bats
# Reading one SSH connection (dec-sec step 01): scripts/security/crypto_diagnostics.py turns `ssh -v` output into
# one observation. OpenSSH negotiates the key exchange before it verifies the host key or authenticates, so the
# algorithm is printed even for a connection that was then refused: it counts only for a connection whose host
# key verified and whose user authenticated. Samples are real Debian OpenSSH 10.0p1 output.

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
SAMPLES="$REPO/tests/shell/fixtures/crypto/ssh"

observe() {
    run python3 -I -c '
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("cd", sys.argv[1]); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
print(json.dumps(m.observe_ssh(open(sys.argv[2]).read(), int(sys.argv[3])), sort_keys=True))' \
        "$REPO/scripts/security/crypto_diagnostics.py" "$SAMPLES/$1.err" "$(cat "$SAMPLES/$1.rc")"
}

field() { printf '%s' "$output" | python3 -c 'import json,sys; v=json.load(sys.stdin).get(sys.argv[1]); print(json.dumps(v) if isinstance(v,(dict,list)) else v)' "$1"; }

@test "an authenticated connection on mlkem768x25519-sha256 is a hybrid observation" {
    observe hybrid
    [ "$status" -eq 0 ]
    [ "$(field status)" = hybrid_observed ]
    [ "$(field kex)" = mlkem768x25519-sha256 ]
    [ "$(field host_key_algorithm)" = ssh-ed25519 ]
    [ "$(field host_key_sha256)" = SHA256:ZLZjuaHO/MCtgLppfolSo+l5lhPgmgNusLAWS4dgAcs ]
    [ "$(field trust)" = verified ]
    [ "$(field authenticated)" = True ]
    [ "$(field error)" = None ]
}

@test "an authenticated connection on curve25519-sha256 is classical" {
    observe classical
    [ "$(field status)" = classical_observed ]
    [ "$(field kex)" = curve25519-sha256 ]
}

@test "a changed host key is a trust failure; the key exchange it saw is not an observation" {
    observe wronghost
    [ "$(field status)" = inspection_error ]
    [ "$(field trust)" = failed ]
    [ "$(field error)" = host_key_changed ]
    [ "$(field kex)" = None ]
    [ "$(field unverified_kex)" = mlkem768x25519-sha256 ]
}

@test "an unknown host key is a trust failure" {
    observe unknownhost
    [ "$(field trust)" = failed ]
    [ "$(field error)" = host_key_unknown ]
    [ "$(field kex)" = None ]
}

@test "a verified host that refuses the user key is an authentication failure, not an observation" {
    observe unauth
    [ "$(field status)" = inspection_error ]
    [ "$(field trust)" = verified ]
    [ "$(field authenticated)" = False ]
    [ "$(field error)" = authentication_failed ]
    [ "$(field kex)" = None ]
}

@test "a successful exit without an authentication line is not trusted" {
    grep -v 'Authenticated to' "$SAMPLES/hybrid.err" > "$BATS_TEST_TMPDIR/noauth.err"
    run python3 -I -c '
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("cd", sys.argv[1]); m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
print(json.dumps(m.observe_ssh(open(sys.argv[2]).read(), 0)))' "$REPO/scripts/security/crypto_diagnostics.py" "$BATS_TEST_TMPDIR/noauth.err"
    [ "$(field status)" = inspection_error ]
    [ "$(field error)" = authentication_unobservable ]
    [ "$(field kex)" = None ]
}
