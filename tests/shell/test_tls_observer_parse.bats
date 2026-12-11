#!/usr/bin/env bats
# Reading what a passive capture saw (dec-sec step 04c): scripts/security/tls_observer.py turns tshark field output
# for one capture into one fact set per TCP connection: who the server was, whether it asked for a different key
# share (HelloRetryRequest), the key-establishment group of the final ServerHello, and whether the client went on
# (encrypted records) or refused (an alert). The samples are real output from a capture in a client container's
# network namespace (see fixtures/crypto/tls_observer/README.md).

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
SAMPLES="$REPO/tests/shell/fixtures/crypto/tls_observer"

# connections <sample> [peer_port]: the parsed connections as JSON.
connections() {
    run python3 -I -c '
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("obs", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
lines = open(sys.argv[2], encoding="utf-8", errors="replace").read().splitlines()
port = int(sys.argv[3]) if len(sys.argv) > 3 else None
print(json.dumps(mod.parse_fields(lines, peer_port=port), sort_keys=True))' \
        "$REPO/scripts/security/tls_observer.py" "$SAMPLES/$1.tsv" "${@:2}"
}

# conn <index> <field>
conn() { printf '%s' "$output" | python3 -c 'import json,sys; v=json.load(sys.stdin)[int(sys.argv[1])].get(sys.argv[2]); print(json.dumps(v) if isinstance(v,(dict,list)) else v)' "$1" "$2"; }
count() { printf '%s' "$output" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))'; }

@test "a completed connection to a hybrid-preferring server is hybrid, with the client's offer kept apart" {
    connections three_connections 8443
    [ "$status" -eq 0 ]
    [ "$(count)" = 3 ]
    [ "$(conn 0 status)" = hybrid_observed ]
    [ "$(conn 0 group)" = X25519MLKEM768 ]
    [ "$(conn 0 group_id)" = 4588 ]
    [ "$(conn 0 protocol)" = TLSv1.3 ]
    [ "$(conn 0 hello_retry)" = False ]
    [ "$(conn 0 client_offered_key_shares)" = '["X25519MLKEM768", "X25519"]' ]
    [ "$(conn 0 client_outcome)" = continued ]
    [ "$(conn 0 server)" = 172.18.0.2:8443 ]
}

@test "a HelloRetryRequest is recorded and the final ServerHello decides the group" {
    connections three_connections 8443
    [ "$(conn 1 hello_retry)" = True ]
    [ "$(conn 1 retry_group)" = secp256r1 ]
    [ "$(conn 1 group)" = secp256r1 ]
    [ "$(conn 1 status)" = classical_observed ]
    [ "$(conn 1 client_outcome)" = continued ]
}

@test "a client that refuses the certificate is reported as refused, never as a protected connection" {
    connections three_connections 8443
    [ "$(conn 2 group)" = X25519MLKEM768 ]
    [ "$(conn 2 client_outcome)" = refused ]
    [ "$(conn 2 status)" = not_established ]
}

@test "connections are ordered by when they started and do not depend on row order" {
    connections interleaved 8443
    [ "$(count)" = 2 ]
    [ "$(conn 0 status)" = hybrid_observed ]
    [ "$(conn 1 hello_retry)" = True ]
    [ "$(conn 1 status)" = classical_observed ]
}

@test "a connection whose final ServerHello was not captured is unknown" {
    connections no_server_hello 8443
    [ "$(count)" = 1 ]
    [ "$(conn 0 status)" = unknown ]
    [ "$(conn 0 error)" = server_hello_not_seen ]
    [ "$(conn 0 group)" = None ]
}

@test "TLS 1.2 is unknown here: its group is not in the ServerHello" {
    connections tls12 8443
    [ "$(conn 0 status)" = unknown ]
    [ "$(conn 0 protocol)" = TLSv1.2 ]
    [ "$(conn 0 error)" = not_tls13 ]
}

@test "a pre-standard Kyber draft group is named but never counted as hybrid ML-KEM" {
    connections prestandard 8443
    [ "$(conn 0 group)" = X25519Kyber768Draft00 ]
    [ "$(conn 0 status)" = unknown ]
    [ "$(conn 0 error)" = pre_standard_group ]
    connections prestandard
    [ "$(conn 0 group_id)" = 25497 ]
}

@test "rows that are not tshark field output are dropped, not guessed" {
    connections garbage
    [ "$status" -eq 0 ]
    [ "$(count)" = 0 ]
}

@test "only connections to the designated server port are reported" {
    connections three_connections 443
    [ "$(count)" = 0 ]
}

# many <hybrid copies> <python expression for extra rows>: parse_connections over stream 0 of three_connections
# (hybrid) repeated as separate connections, then stream 1 (classical) last; prints "count incomplete statuses".
many() {
    run python3 -I -c '
import importlib.util, sys
spec = importlib.util.spec_from_file_location("obs", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
rows = [l.split("\t") for l in open(sys.argv[2], encoding="utf-8").read().splitlines()]
def copy(stream, new, offset):
    out = []
    for r in rows:
        if r[1] == stream:
            r = list(r); r[1] = str(new); r[0] = "%.9f" % (float(r[0]) + offset); out.append("\t".join(r))
    return out
lines = []
n = int(sys.argv[3])
for i in range(n):
    lines += copy("0", i, i)
lines += copy("1", n, n + 10)
conns, incomplete = mod.parse_connections(lines, peer_port=8443)
print(len(conns), incomplete, ",".join(sorted({c["status"] for c in conns})))' \
        "$REPO/scripts/security/tls_observer.py" "$SAMPLES/three_connections.tsv" "$1"
}

@test "connections past the limit make the observation incomplete, never silently dropped" {
    many 256
    [ "$status" -eq 0 ]
    [ "$output" = "256 connection_limit hybrid_observed" ]
}

@test "connections within the limit are all kept and complete" {
    many 255
    [ "$output" = "256 None classical_observed,hybrid_observed" ]
}

@test "rows past the row limit make the observation incomplete" {
    run python3 -I -c '
import importlib.util, sys
spec = importlib.util.spec_from_file_location("obs", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
mod.MAX_ROWS = 3
lines = open(sys.argv[2], encoding="utf-8").read().splitlines()
print(mod.parse_connections(lines, peer_port=8443)[1])' \
        "$REPO/scripts/security/tls_observer.py" "$SAMPLES/three_connections.tsv"
    [ "$output" = row_limit ]
}
