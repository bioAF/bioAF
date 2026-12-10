#!/usr/bin/env bats
# What the backend's and notebook gateway's own Kubernetes clients negotiate (dec-sec step 04c), from the built
# linux/amd64 serving image. A long-running container from that image is the observed target; inside it,
# `python -m app.cli.cluster_transport_probe all` makes one connection per transport in order (REST, pod exec,
# gateway pod-proxy HTTP, gateway pod-proxy WebSocket) to an API server stand-in, while the diagnostics' passive
# observer watches that container's connections. The stand-in (fixtures/crypto/cluster_apiserver.py) is Python
# OpenSSL, not a Go API server: this is fixture evidence for the clients, not GKE/EKS negotiation. Requires Docker.

load crypto_fixture

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"

setup_file() {
    crypto_fixture_begin
    crypto_require_images tls-probe-client
    local work="$CRYPTO_WORK/apiserver" backend net
    mkdir -p "$work"
    backend="$(crypto_build_backend "$REPO")" || { echo "backend image build failed" >&2; return 1; }
    crypto_run --rm --user "$(id -u):$(id -g)" -v "$work:/w" -w /w --network none "$(crypto_image tls-probe-client)" sh -ec '
        openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout ca.key -out ca.crt -days 2 -subj "/CN=bioaf test CA" 2>/dev/null
        openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout other.key -out other.crt -days 2 -subj "/CN=other CA" 2>/dev/null
        openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout srv.key -out srv.csr -subj "/CN=kube.test" 2>/dev/null
        printf "subjectAltName=DNS:hybrid.test,DNS:classical.test\n" > san
        openssl x509 -req -in srv.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out srv.crt -days 1 -extfile san 2>/dev/null
        head -c 24 /dev/urandom | od -An -tx1 | tr -d " \n" > token
        chmod 0644 ca.crt other.crt srv.crt srv.key token; rm -f ca.key other.key ca.srl srv.csr san'
    cp "$REPO/tests/shell/fixtures/crypto/cluster_apiserver.py" "$work/"
    chmod 0644 "$work/cluster_apiserver.py"
    net="$(crypto_network k8s)"
    local kind
    for kind in hybrid classical; do
        crypto_run -d --network "$net" --network-alias "$kind.test" -v "$work:/w:ro" -e BIOAF_COMPUTE_MODE=local \
            --entrypoint python "$backend" /w/cluster_apiserver.py "$kind" >/dev/null
    done
    # The gateway's grant module loads the encryption service at import: a throwaway Fernet key is enough here.
    local fernet
    fernet="$(python3 -I -c 'import base64,os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())')"
    CRYPTO_K8S_TARGET="$(crypto_run -d --network "$net" -v "$work:/w:ro" -e BIOAF_COMPUTE_MODE=local \
        -e BIOAF_ENCRYPTION_KEYS="$fernet" --entrypoint sleep "$backend" 1800)"
    export CRYPTO_K8S_TARGET CRYPTO_K8S_WORK="$CRYPTO_WORK"
    # The stand-ins are up when the probe gets an answer (any outcome but unreachable) from both.
    local tries=0
    until docker exec "$CRYPTO_K8S_TARGET" python -m app.cli.cluster_transport_probe rest \
        --api-server https://hybrid.test:8443 --ca-file /w/ca.crt --token-file /w/token --timeout 5 >/dev/null 2>&1 &&
        docker exec "$CRYPTO_K8S_TARGET" python -m app.cli.cluster_transport_probe rest \
            --api-server https://classical.test:8443 --ca-file /w/ca.crt --token-file /w/token --timeout 5 >/dev/null 2>&1; do
        tries=$((tries + 1))
        [ "$tries" -lt 60 ] || { echo "API server stand-ins did not start" >&2; return 1; }
        sleep 2
    done
}

teardown_file() {
    local leftover
    leftover="$(docker ps -aq --filter label=bioaf.diagnostics=observer)"
    crypto_fixture_end
    [ -z "$leftover" ] || { echo "observer containers left: $leftover" >&2; return 1; }
}

# observed_probe <peer host> <ca file>: observe the target while the probe runs all four transports against the peer.
# Sets PROBE (the probe's JSON), output (the diagnostics report) and status (the diagnostics' exit status).
observed_probe() {
    local host="$1" ca="$2" err="$CRYPTO_K8S_WORK/observe.err" report="$CRYPTO_K8S_WORK/observe.json" pid tries=0
    : > "$err"
    python3 -I "$REPO/scripts/security/crypto_diagnostics.py" --observe-container "$CRYPTO_K8S_TARGET" \
        --observe-peer "$host:8443" --observe-seconds 20 --operation-ref "k8s-$BATS_TEST_NUMBER" --allow-pull \
        --allow-build --output "$report" 2>"$err" &
    pid=$!
    until grep -q 'perform the operation now' "$err"; do
        tries=$((tries + 1))
        if [ "$tries" -ge 900 ] || ! kill -0 "$pid" 2>/dev/null; then cat "$err" >&2; return 1; fi
        sleep 1
    done
    PROBE="$(docker exec "$CRYPTO_K8S_TARGET" python -m app.cli.cluster_transport_probe all \
        --api-server "https://$host:8443" --ca-file "$ca" --token-file /w/token --namespace bioaf-notebooks \
        --pod bioaf-notebook-7 --session-type jupyter --timeout 10)" || true
    status=0
    wait "$pid" || status=$?
    output="$(cat "$report")"
}

# outcomes: the probe's outcome per transport, in order. groups/statuses: the observed connections', in order.
outcomes() { printf '%s' "$PROBE" | python3 -c 'import json,sys; print(" ".join(r["transport"]+"="+r["outcome"] for r in json.load(sys.stdin)["results"]))'; }
conns() { printf '%s' "$output" | python3 -c 'import json,sys
o=[o for o in json.load(sys.stdin)["observations"] if o["kind"]=="tls_observation"][0]
print(" ".join(str(c[sys.argv[1]]) for c in o["connections"]))' "$1"; }

@test "every transport negotiates X25519MLKEM768 with a hybrid-preferring API server, one connection each" {
    observed_probe hybrid.test /w/ca.crt
    [ "$(outcomes)" = "rest=ok exec=ok gateway-http=ok gateway-ws=ok" ]
    [ "$(conns status)" = "hybrid_observed hybrid_observed hybrid_observed hybrid_observed" ]
    [ "$(conns group)" = "X25519MLKEM768 X25519MLKEM768 X25519MLKEM768 X25519MLKEM768" ]
    [ "$(conns client_offered_key_shares | tr -d "[]',")" = "X25519MLKEM768 X25519 X25519MLKEM768 X25519 X25519MLKEM768 X25519 X25519MLKEM768 X25519" ]
    [ "$status" -eq 0 ]
}

@test "against a classical-only API server every transport falls back to secp256r1, after a HelloRetryRequest" {
    observed_probe classical.test /w/ca.crt
    [ "$(outcomes)" = "rest=ok exec=ok gateway-http=ok gateway-ws=ok" ]
    [ "$(conns status)" = "classical_observed classical_observed classical_observed classical_observed" ]
    [ "$(conns hello_retry)" = "True True True True" ]
}

@test "an API server certificate from another authority is refused by every transport, never reported protected" {
    observed_probe hybrid.test /w/other.crt
    [ "$(outcomes)" = "rest=tls_failed exec=tls_failed gateway-http=tls_failed gateway-ws=tls_failed" ]
    # urllib3 and websocket-client (blocking ssl) send a plaintext alert; httpx and websockets (asyncio ssl) just close.
    # Neither is ever reported as an established connection: the probe's tls_failed is the authority on trust.
    [ "$(conns client_outcome)" = "refused refused unknown unknown" ]
    [ "$(conns status)" = "not_established not_established unknown unknown" ]
    [[ "$output" != *hybrid_observed* ]]
    [ "$status" -eq 1 ]
}

@test "a certificate for another name is refused by every transport" {
    run docker exec "$CRYPTO_K8S_TARGET" sh -c 'getent hosts hybrid.test | cut -d" " -f1'
    local ip="$output"
    run docker exec "$CRYPTO_K8S_TARGET" python -m app.cli.cluster_transport_probe all --api-server "https://$ip:8443" \
        --ca-file /w/ca.crt --token-file /w/token --namespace bioaf-notebooks --pod bioaf-notebook-7 --timeout 10
    [ "$status" -eq 1 ]
    [ "$(PROBE="$output" outcomes)" = "rest=tls_failed exec=tls_failed gateway-http=tls_failed gateway-ws=tls_failed" ]
}
