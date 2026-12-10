#!/usr/bin/env bats
# Reading what Chrome reported for direct storage requests (dec-sec step 04b): scripts/security/browser_tls_observer.py
# keeps, for each request to a designated storage host, only the method, request type, status, HTTP protocol,
# connection id and the TLS facts Chrome attached to that response (protocol, key-exchange group, cipher). Paths,
# signed query strings, headers and certificate details never leave it. The samples are real Chrome 158 events
# (fixtures/crypto/cdp/README.md).

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
SAMPLES="$REPO/tests/shell/fixtures/crypto/cdp"

# requests <sample> <host...>: the summarized requests as JSON.
requests() {
    run python3 -I -c '
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("obs", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
events = json.load(open(sys.argv[2], encoding="utf-8"))
print(json.dumps(mod.summarize(events, sys.argv[3:]), sort_keys=True))' \
        "$REPO/scripts/security/browser_tls_observer.py" "$SAMPLES/$1.json" "${@:2}"
}

req() { printf '%s' "$output" | python3 -c 'import json,sys; v=json.load(sys.stdin)[int(sys.argv[1])].get(sys.argv[2]); print(json.dumps(v) if isinstance(v,(dict,list)) else v)' "$1" "$2"; }
count() { printf '%s' "$output" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))'; }
column() { printf '%s' "$output" | python3 -c 'import json,sys; print(" ".join(str(r.get(sys.argv[1])) for r in json.load(sys.stdin)))' "$1"; }

@test "each request to a designated host keeps its own TLS facts, hybrid where Chrome negotiated ML-KEM" {
    requests trusted localhost:18443
    [ "$status" -eq 0 ]
    [ "$(count)" = 3 ]
    [ "$(column type)" = "Preflight Fetch Fetch" ]
    [ "$(column method)" = "OPTIONS PUT GET" ]
    [ "$(column key_exchange_group)" = "X25519MLKEM768 X25519MLKEM768 X25519MLKEM768" ]
    [ "$(column status)" = "hybrid_observed hybrid_observed hybrid_observed" ]
    [ "$(req 1 tls_protocol)" = "TLS 1.3" ]
    [ "$(req 1 http_status)" = 200 ]
    [ "$(req 1 http_protocol)" = http/1.1 ]
    [ "$(req 1 host)" = localhost:18443 ]
}

@test "requests on one reused connection share its connection id" {
    requests trusted localhost:18443
    [ "$(req 0 connection_id)" = "$(req 2 connection_id)" ]
}

@test "Chrome's P-256 is classical" {
    requests trusted localhost:18444
    [ "$(column key_exchange_group)" = "P-256 P-256 P-256" ]
    [ "$(column status)" = "classical_observed classical_observed classical_observed" ]
}

@test "only designated hosts are reported; several hosts can be designated" {
    requests trusted localhost:18445
    [ "$(count)" = 0 ]
    requests trusted localhost:18443 localhost:18444
    [ "$(count)" = 6 ]
}

@test "a refused certificate is reported with Chrome's error, never as a negotiated group" {
    requests untrusted localhost:18443
    [ "$(count)" -ge 1 ]
    [ "$(req 0 error)" = net::ERR_CERT_AUTHORITY_INVALID ]
    [ "$(req 0 status)" = not_established ]
    [ "$(req 0 key_exchange_group)" = None ]
}

@test "no path, signed query, header or certificate detail is kept" {
    requests trusted localhost:18443 localhost:18444
    [[ "$output" != *SECRETSIG* ]]
    [[ "$output" != *bucket* ]]
    [[ "$output" != *Mozilla* ]]
    [[ "$output" != *"bioAF test CA"* ]]
    [[ "$output" != *subjectName* ]]
}

@test "a host pattern with a leading wildcard matches subdomains only" {
    run python3 -I -c '
import importlib.util, sys
spec = importlib.util.spec_from_file_location("obs", sys.argv[1]); mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
m = mod.host_matcher(["*.s3.amazonaws.com", "storage.googleapis.com"])
print(m("bkt.s3.amazonaws.com:443"), m("s3.amazonaws.com:443"), m("evil-s3.amazonaws.com.example:443"), m("storage.googleapis.com:443"), m("xstorage.googleapis.com:443"))' \
        "$REPO/scripts/security/browser_tls_observer.py"
    [ "$output" = "True False False True False" ]
}
