#!/usr/bin/env bats
# Reading the key-share facts of one TLS handshake (dec-sec step 02): tests/shell/fixtures/crypto/tls_trace.py
# turns `openssl s_client -trace` output into what the client offered, the key share it sent first, whether the
# server asked for a different share (HelloRetryRequest), and what was finally negotiated. The ingress
# acceptance tests rely on it to prove that nginx prefers the hybrid group even when a client leads with a
# classical one. The samples are real, sanitized output of the pinned probe client against the pinned nginx.

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
SAMPLES="$REPO/tests/shell/fixtures/crypto/s_client_trace"

facts() { run python3 -I "$REPO/tests/shell/fixtures/crypto/tls_trace.py" < "$SAMPLES/$1.out"; }

field() { printf '%s' "$output" | python3 -c 'import json,sys; v=json.load(sys.stdin)[sys.argv[1]]; print(",".join(v) if isinstance(v,list) else v)' "$1"; }

@test "a classical-first offer the server retries yields the initial share, the retry group and the final group" {
    facts retried
    [ "$status" -eq 0 ]
    [ "$(field offered_groups)" = X25519,X25519MLKEM768 ]
    [ "$(field initial_key_shares)" = X25519 ]
    [ "$(field hello_retry)" = True ]
    [ "$(field retry_group)" = X25519MLKEM768 ]
    [ "$(field client_hellos)" = 2 ]
    [ "$(field protocol)" = TLSv1.3 ]
    [ "$(field final_group)" = X25519MLKEM768 ]
}

@test "a hybrid-first offer is answered directly, with no retry" {
    facts direct
    [ "$status" -eq 0 ]
    [ "$(field offered_groups)" = X25519MLKEM768,X25519 ]
    [ "$(field initial_key_shares)" = X25519MLKEM768 ]
    [ "$(field hello_retry)" = False ]
    [ "$(field retry_group)" = None ]
    [ "$(field client_hellos)" = 1 ]
    [ "$(field final_group)" = X25519MLKEM768 ]
}

@test "a TLS 1.2 handshake has no retry and reports its ECDHE group" {
    facts tls12
    [ "$status" -eq 0 ]
    [ "$(field hello_retry)" = False ]
    [ "$(field protocol)" = TLSv1.2 ]
    [ "$(field final_group)" = X25519 ]
    # Every offered group, including those the trace prints with an alias: "secp256r1 (P-256) (23)".
    [ "$(field offered_groups)" = X25519,secp256r1,X448,secp384r1,secp521r1 ]
    [ "$(field initial_key_shares)" = "" ]
}

@test "output with no handshake is refused rather than read as a direct answer" {
    run python3 -I "$REPO/tests/shell/fixtures/crypto/tls_trace.py" <<< "connect: Connection refused"
    [ "$status" -ne 0 ]
}
