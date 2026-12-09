#!/usr/bin/env bats
# Reading one TLS handshake (dec-sec step 01): scripts/security/crypto_diagnostics.py turns the output of
# `openssl s_client` (no -brief) into one observation. The samples are real output of the pinned probe client
# (OpenSSL 3.5.9) against the pinned nginx, sanitized. A negotiation is reported only from a completed,
# verified handshake: OpenSSL prints a negotiated group even when certificate verification failed, and that
# must never become a protected or classical result.

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
SAMPLES="$REPO/tests/shell/fixtures/crypto/s_client"

# observe <sample>: the observation JSON for that sample's stdout and exit status.
observe() {
    run python3 -I -c '
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("cd", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
text = open(sys.argv[2], encoding="utf-8").read()
print(json.dumps(mod.observe_tls(text, int(sys.argv[3])), sort_keys=True))' \
        "$REPO/scripts/security/crypto_diagnostics.py" "$1" "$2"
}

sample() { observe "$SAMPLES/$1.out" "$(cat "$SAMPLES/$1.rc")"; }

field() { printf '%s' "$output" | python3 -c 'import json,sys; v=json.load(sys.stdin).get(sys.argv[1]); print(json.dumps(v) if isinstance(v,(dict,list)) else v)' "$1"; }

@test "a verified TLS 1.3 handshake on X25519MLKEM768 is a hybrid observation" {
    sample hybrid
    [ "$status" -eq 0 ]
    [ "$(field status)" = hybrid_observed ]
    [ "$(field negotiated_group)" = X25519MLKEM768 ]
    [ "$(field protocol)" = TLSv1.3 ]
    [ "$(field cipher)" = TLS_AES_256_GCM_SHA384 ]
    [ "$(field peer_signature_type)" = ecdsa_secp256r1_sha256 ]
    [ "$(field trust)" = verified ]
    [ "$(field error)" = None ]
}

@test "a verified handshake on X25519 is classical, read from the Peer Temp Key line" {
    # OpenSSL 3.5 prints no "Negotiated TLS1.3 group" line for a classical group.
    sample classical
    [ "$(field status)" = classical_observed ]
    [ "$(field negotiated_group)" = X25519 ]
    [ "$(field trust)" = verified ]
}

@test "a verified TLS 1.2 ECDHE handshake is classical, with its verify result read from the session block" {
    # TLS 1.2 output has no top-level "Verify return code" line: OpenSSL prints it only inside SSL-Session.
    sample classical_tls12
    [ "$status" -eq 0 ]
    [ "$(field status)" = classical_observed ]
    [ "$(field protocol)" = TLSv1.2 ]
    [ "$(field negotiated_group)" = X25519 ]
    [ "$(field cipher)" = ECDHE-ECDSA-AES256-GCM-SHA384 ]
    [ "$(field trust)" = verified ]
}

@test "the leaf certificate's DER SHA-256 and UTC expiry come from the same handshake" {
    # Values printed by `openssl x509 -fingerprint -sha256 -enddate` for the fixture leaf.
    sample hybrid
    [ "$(field peer_leaf_sha256)" = dc6148e8db0eb9cecbb953c8683970e1a3ebf603bccf85b75eb089434327ffc2 ]
    [ "$(field peer_leaf_not_after)" = 2026-12-09T04:15:45Z ]
}

@test "a hostname mismatch is a trust failure even though a hybrid group was negotiated" {
    sample wrongname
    [ "$(field status)" = inspection_error ]
    [ "$(field trust)" = failed ]
    [ "$(field error)" = trust_failed ]
    [ "$(field trust_error)" = "hostname mismatch" ]
    [ "$(field negotiated_group)" = None ]
    [ "$(field unverified_group)" = X25519MLKEM768 ]
    [ "$(field peer_leaf_sha256)" = None ]
}

@test "an untrusted issuer is a trust failure" {
    sample untrusted
    [ "$(field status)" = inspection_error ]
    [ "$(field trust)" = failed ]
    [ "$(field trust_error)" = "unable to get local issuer certificate" ]
    [ "$(field negotiated_group)" = None ]
}

@test "a failed handshake is an inspection error with no negotiation and no certificate" {
    sample handshake_failure
    [ "$(field status)" = inspection_error ]
    [ "$(field error)" = handshake_failed ]
    [ "$(field negotiated_group)" = None ]
    [ "$(field unverified_group)" = None ]
    [ "$(field peer_leaf_sha256)" = None ]
}

@test "a verified handshake whose group cannot be read is unknown, not classical" {
    grep -vE 'Negotiated TLS1.3 group|Peer Temp Key' "$SAMPLES/hybrid.out" > "$BATS_TEST_TMPDIR/nogroup.out"
    observe "$BATS_TEST_TMPDIR/nogroup.out" 0
    [ "$(field status)" = unknown ]
    [ "$(field error)" = negotiation_unobservable ]
    [ "$(field trust)" = verified ]
}

@test "exit status zero without a verification line is not trusted" {
    grep -vE '^Verification|^Verified peername|Verify return code' "$SAMPLES/hybrid.out" > "$BATS_TEST_TMPDIR/noverify.out"
    observe "$BATS_TEST_TMPDIR/noverify.out" 0
    [ "$(field trust)" = unknown ]
    [ "$(field status)" = inspection_error ]
    [ "$(field error)" = trust_unobservable ]
}

@test "a group the classifier does not know is unknown rather than guessed" {
    sed 's/Negotiated TLS1.3 group: X25519MLKEM768/Negotiated TLS1.3 group: MLKEM768/' "$SAMPLES/hybrid.out" > "$BATS_TEST_TMPDIR/pure.out"
    observe "$BATS_TEST_TMPDIR/pure.out" 0
    [ "$(field status)" = unknown ]
    [ "$(field error)" = unclassified_group ]
    [ "$(field negotiated_group)" = MLKEM768 ]
}

@test "the other standardized hybrid groups are hybrid" {
    local g
    for g in SecP256r1MLKEM768 SecP384r1MLKEM1024; do
        sed "s/Negotiated TLS1.3 group: X25519MLKEM768/Negotiated TLS1.3 group: $g/" "$SAMPLES/hybrid.out" > "$BATS_TEST_TMPDIR/g.out"
        observe "$BATS_TEST_TMPDIR/g.out" 0
        [ "$(field status)" = hybrid_observed ] || { echo "$g"; return 1; }
    done
}

@test "session secrets and unexpected text never appear in the observation" {
    sed -e 's/Resumption PSK: REDACTED/Resumption PSK: SENTINELPSK0123456789/' \
        -e 's/Session-ID: REDACTED/Session-ID: SENTINELSESSIONID/' \
        -e 's/^subject=CN=probe.test/subject=CN=probe.test SENTINELSUBJECT/' "$SAMPLES/hybrid.out" > "$BATS_TEST_TMPDIR/secret.out"
    observe "$BATS_TEST_TMPDIR/secret.out" 0
    [ "$(field status)" = hybrid_observed ]
    [[ "$output" != *SENTINEL* ]]
}

@test "a malformed leaf certificate keeps the negotiation and records the certificate as unreadable" {
    awk '/BEGIN CERTIFICATE/{print; print "AAAA"; skip=1; next} /END CERTIFICATE/{skip=0} !skip' "$SAMPLES/hybrid.out" > "$BATS_TEST_TMPDIR/badcert.out"
    observe "$BATS_TEST_TMPDIR/badcert.out" 0
    [ "$(field status)" = hybrid_observed ]
    [ "$(field peer_leaf_sha256)" = None ]
    [ "$(field peer_leaf_not_after)" = None ]
    [ "$(field certificate_error)" = leaf_unreadable ]
}
