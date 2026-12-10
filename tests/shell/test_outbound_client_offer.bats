#!/usr/bin/env bats
# What bioAF's outbound integration clients offer, from the built linux/amd64 serving image (dec-sec step 04f).
# Webhook delivery and URL fetch build their TLS context with httpx.create_ssl_context; the LLM, literature, GitHub,
# metrics and Slack clients use httpx's default. Both are the serving image's Python OpenSSL. Each client here makes
# one request to a hybrid-preferring stand-in (fixtures/crypto/cluster_apiserver.py) while the passive observer
# watches. This measures the client side only: what an external provider negotiates is that provider's, and stays
# unknown until observed against it. Requires Docker.

load crypto_fixture

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"

setup_file() {
    crypto_fixture_begin
    crypto_require_images tls-probe-client
    local w="$CRYPTO_WORK/out" backend net fernet
    mkdir -p "$w"
    backend="$(crypto_build_backend "$REPO")" || { echo "backend image build failed" >&2; return 1; }
    crypto_run --rm --user "$(id -u):$(id -g)" -v "$w:/w" -w /w --network none "$(crypto_image tls-probe-client)" sh -ec '
        openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout ca.key -out ca.crt -days 2 -subj "/CN=bioaf test CA" 2>/dev/null
        openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout srv.key -out srv.csr -subj "/CN=hybrid.test" 2>/dev/null
        printf "subjectAltName=DNS:hybrid.test\n" > san
        openssl x509 -req -in srv.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out srv.crt -days 1 -extfile san 2>/dev/null
        echo token > token
        chmod 0644 ca.crt srv.crt srv.key token; rm -f ca.key ca.srl srv.csr san'
    cp "$REPO/tests/shell/fixtures/crypto/cluster_apiserver.py" "$w/"
    chmod 0644 "$w/cluster_apiserver.py"
    net="$(crypto_network out)"
    crypto_run -d --network "$net" --network-alias hybrid.test -v "$w:/w:ro" -e BIOAF_COMPUTE_MODE=local \
        --entrypoint python "$backend" /w/cluster_apiserver.py hybrid >/dev/null
    fernet="$(python3 -I -c 'import base64,os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())')"
    CRYPTO_OUT_TARGET="$(crypto_run -d --network "$net" -v "$w:/w:ro" -e BIOAF_COMPUTE_MODE=local \
        -e BIOAF_ENCRYPTION_KEYS="$fernet" --entrypoint sleep "$backend" 1800)"
    export CRYPTO_OUT_TARGET CRYPTO_OUT_WORK="$CRYPTO_WORK"
    local tries=0
    until docker exec "$CRYPTO_OUT_TARGET" python -c 'import socket; socket.create_connection(("hybrid.test", 8443), 2)' 2>/dev/null; do
        tries=$((tries + 1)); [ "$tries" -lt 60 ] || { echo "stand-in did not start" >&2; return 1; }; sleep 1
    done
}

teardown_file() {
    local leftover
    leftover="$(docker ps -aq --filter label=bioaf.diagnostics=observer)"
    crypto_fixture_end
    [ -z "$leftover" ] || { echo "observer containers left: $leftover" >&2; return 1; }
}

# observed <python statement>: observe the target while it runs the statement (one request to the stand-in).
observed() {
    local code="$1" err="$CRYPTO_OUT_WORK/observe.err" report="$CRYPTO_OUT_WORK/observe.json" pid tries=0
    : > "$err"
    python3 -I "$REPO/scripts/security/crypto_diagnostics.py" --observe-container "$CRYPTO_OUT_TARGET" \
        --observe-peer hybrid.test:8443 --observe-seconds 15 --operation-ref "out-$BATS_TEST_NUMBER" --allow-pull \
        --allow-build --output "$report" 2>"$err" &
    pid=$!
    until grep -q 'perform the operation now' "$err"; do
        tries=$((tries + 1))
        if [ "$tries" -ge 900 ] || ! kill -0 "$pid" 2>/dev/null; then cat "$err" >&2; return 1; fi
        sleep 1
    done
    CLIENT="$(docker exec "$CRYPTO_OUT_TARGET" python -c "import httpx; $code" 2>&1 | tail -1)"
    status=0
    wait "$pid" || status=$?
    output="$(cat "$report")"
}

conn() { printf '%s' "$output" | python3 -c 'import json,sys
o=[o for o in json.load(sys.stdin)["observations"] if o["kind"]=="tls_observation"][0]
print(" ".join(str(c[sys.argv[1]]) for c in o["connections"]))' "$1"; }

@test "the context webhook delivery and URL fetch build (httpx.create_ssl_context) offers and gets X25519MLKEM768" {
    observed 'print(httpx.Client(verify=httpx.create_ssl_context(verify="/w/ca.crt")).get("https://hybrid.test:8443/version/").status_code)'
    [ "$CLIENT" = 401 ]
    [ "$(conn status)" = hybrid_observed ]
    [ "$(conn client_offered_key_shares | tr -d "[]',")" = "X25519MLKEM768 X25519" ]
}

@test "httpx's default client, used by the LLM, literature, GitHub, metrics and Slack integrations, offers it too" {
    observed 'import os; os.environ["SSL_CERT_FILE"]="/w/ca.crt"; print(httpx.get("https://hybrid.test:8443/version/", verify="/w/ca.crt").status_code)'
    [ "$CLIENT" = 401 ]
    [ "$(conn status)" = hybrid_observed ]
}
