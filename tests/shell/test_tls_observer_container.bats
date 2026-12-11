#!/usr/bin/env bats
# Passive observation of a running container's own TLS connections (dec-sec step 04c), end to end with Docker:
# scripts/security/crypto_diagnostics.py --observe-container builds the observer from the verified probe base,
# captures in the target's network namespace with only NET_RAW, decodes with no network or privileges, and reports
# per-connection facts. The target here is a plain client container making Python/OpenSSL connections to a
# hybrid-preferring server and to a secp256r1-only server. Requires Docker.

load crypto_fixture

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"

setup_file() {
    crypto_fixture_begin
    crypto_require_images tls-probe-client
    local pki="$CRYPTO_WORK/pki" net probe
    mkdir -p "$pki"
    probe="$(crypto_image tls-probe-client)"
    crypto_run --rm --user "$(id -u):$(id -g)" -v "$pki:/w" -w /w --network none "$probe" sh -ec '
        openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout ca.key -out ca.crt -days 2 -subj "/CN=bioaf test CA" 2>/dev/null
        openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout srv.key -out srv.csr -subj "/CN=hybrid.test" 2>/dev/null
        printf "subjectAltName=DNS:hybrid.test,DNS:classical.test\n" > san
        openssl x509 -req -in srv.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out srv.crt -days 1 -extfile san 2>/dev/null
        chmod 0644 ca.crt srv.crt srv.key; rm -f ca.key ca.srl srv.csr san'
    cat > "$pki/peer.py" <<'EOF'
import socket, ssl, sys, threading
ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
ctx.load_cert_chain("/w/srv.crt", "/w/srv.key")
if sys.argv[1] == "classical":
    ctx.set_ecdh_curve("prime256v1")
s = socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(("0.0.0.0", 8443)); s.listen(16)
def serve(c):
    try:
        t = ctx.wrap_socket(c, server_side=True); t.recv(4096)
        t.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"); t.close()
    except Exception:
        pass
while True:
    c, _ = s.accept(); threading.Thread(target=serve, args=(c,), daemon=True).start()
EOF
    cat > "$pki/client.py" <<'EOF'
import socket, ssl, sys, threading
host, trusted, count = sys.argv[1], sys.argv[2] == "trusted", int(sys.argv[3])
def one():
    ctx = ssl.create_default_context(cafile="/w/ca.crt") if trusted else ssl.create_default_context()
    try:
        with socket.create_connection((host, 8443), timeout=10) as s, ctx.wrap_socket(s, server_hostname=host) as t:
            t.sendall(b"GET / HTTP/1.1\r\nHost: x\r\n\r\n"); print("ok" if t.recv(64).startswith(b"HTTP/1.1 200") else "bad")
    except ssl.SSLCertVerificationError:
        print("refused")
threads = [threading.Thread(target=one) for _ in range(count)]
[t.start() for t in threads]; [t.join() for t in threads]
EOF
    chmod 0644 "$pki"/*.py
    net="$(crypto_network obs)"
    crypto_run -d --network "$net" --network-alias hybrid.test -v "$pki:/w:ro" "$probe" python3 -u /w/peer.py hybrid >/dev/null
    crypto_run -d --network "$net" --network-alias classical.test -v "$pki:/w:ro" "$probe" python3 -u /w/peer.py classical >/dev/null
    CRYPTO_OBS_CLIENT="$(crypto_run -d --network "$net" -v "$pki:/w:ro" "$probe" sleep 600)"
    export CRYPTO_OBS_CLIENT CRYPTO_OBS_WORK="$CRYPTO_WORK"
}

teardown_file() {
    local leftover
    leftover="$(docker ps -aq --filter label=bioaf.diagnostics=observer)"
    crypto_fixture_end
    [ -z "$leftover" ] || { echo "observer containers left: $leftover" >&2; return 1; }
}

# observe_during <peer> <client args...>: run one observation of the client container, and once the observer says
# it is capturing, make the client's connections. Leaves the report in $output and the exit status in $status.
observe_during() {
    local peer="$1" err="$CRYPTO_OBS_WORK/observe.err" report="$CRYPTO_OBS_WORK/observe.json" pid tries=0
    shift
    : > "$err"
    python3 -I "$REPO/scripts/security/crypto_diagnostics.py" --observe-container "$CRYPTO_OBS_CLIENT" \
        --observe-peer "$peer" --observe-seconds 8 --operation-ref "bats-$BATS_TEST_NUMBER" --allow-pull \
        --allow-build --output "$report" 2>"$err" &
    pid=$!
    until grep -q 'perform the operation now' "$err"; do
        tries=$((tries + 1))
        if [ "$tries" -ge 900 ] || ! kill -0 "$pid" 2>/dev/null; then
            cat "$err" >&2
            return 1
        fi
        sleep 1
    done
    # The logging driver of every observer container running now (the capture streams packets over stdout).
    OBS_LOG_DRIVERS="$(docker ps -q --filter label=bioaf.diagnostics=observer | xargs docker inspect --format '{{.HostConfig.LogConfig.Type}}' | sort -u | tr '\n' ' ')"
    CLIENT_OUT="$(docker exec "$CRYPTO_OBS_CLIENT" python3 /w/client.py "$@")"
    status=0
    wait "$pid" || status=$?
    output="$(cat "$report")"
}

obs() { printf '%s' "$output" | python3 -c "import json,sys; v=[o for o in json.load(sys.stdin)['observations'] if o['kind']=='tls_observation'][0]
for k in sys.argv[1].split('.'):
    v=v[k] if not isinstance(v,list) else v[int(k)]
print(json.dumps(v) if isinstance(v,(dict,list)) else v)" "$1"; }

@test "a completed connection to a hybrid-preferring server is observed as hybrid ML-KEM" {
    observe_during hybrid.test:8443 hybrid.test trusted 1
    [ "$CLIENT_OUT" = ok ]
    [ "$status" -eq 0 ]
    [ "$(obs status)" = observed ]
    [ "$(obs operation_ref)" = bats-1 ]
    [ "$(obs connections.0.group)" = X25519MLKEM768 ]
    [ "$(obs connections.0.status)" = hybrid_observed ]
    [ "$(obs connections.0.client_outcome)" = continued ]
    [ "$(obs observer.tshark)" = 4.4.19-0+deb13u1 ]
}

@test "a classical-only server is observed as classical after a HelloRetryRequest" {
    observe_during classical.test:8443 classical.test trusted 1
    [ "$CLIENT_OUT" = ok ]
    [ "$(obs connections.0.hello_retry)" = true ] || [ "$(obs connections.0.hello_retry)" = True ]
    [ "$(obs connections.0.group)" = secp256r1 ]
    [ "$(obs connections.0.status)" = classical_observed ]
}

@test "only connections to the designated peer are reported, each concurrent one on its own" {
    observe_during hybrid.test:8443 hybrid.test trusted 3
    [ "$(printf '%s' "$output" | python3 -c "import json,sys; print(len([o for o in json.load(sys.stdin)['observations'] if o['kind']=='tls_observation'][0]['connections']))")" = 3 ]
    [ "$(obs connections.2.status)" = hybrid_observed ]
}

@test "a client that refuses the certificate is never reported as protected, and the run is partial" {
    observe_during hybrid.test:8443 hybrid.test untrusted 1
    [ "$CLIENT_OUT" = refused ]
    [ "$status" -eq 1 ]
    [ "$(obs connections.0.client_outcome)" = refused ]
    [ "$(obs connections.0.status)" = not_established ]
}

@test "a window with no connection to the peer is none_seen, never a result" {
    observe_during hybrid.test:8443 classical.test trusted 1
    [ "$status" -eq 1 ]
    [ "$(obs status)" = none_seen ]
    [ "$(obs connections)" = "[]" ]
}

@test "the report carries no payload, key log or capture, and nothing is left behind" {
    observe_during hybrid.test:8443 hybrid.test trusted 1
    [[ "$output" != *"HTTP/1.1"* ]]
    [[ "$output" != *"BEGIN"* ]]
    [ -z "$(docker ps -aq --filter label=bioaf.diagnostics=observer)" ]
    [ -z "$(find "$CRYPTO_OBS_WORK" -name '*.pcap*' -print)" ]
}

@test "no observer container hands packets to a Docker logging driver" {
    observe_during hybrid.test:8443 hybrid.test trusted 1
    [ "$(obs status)" = observed ]
    [ "$OBS_LOG_DRIVERS" = "none " ]
}
