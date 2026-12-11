#!/usr/bin/env bats
# What the backend's cloud SDK clients negotiate, from the built linux/amd64 serving image (dec-sec step 04a,
# observation feasibility against current clients; no client is changed). Each client makes one call to a stand-in
# (fixtures/crypto/sdk/sdk_standin.py, Python OpenSSL) while the passive observer watches the backend-image container:
# boto3 (S3 over urllib3), google-cloud-storage (requests/urllib3) and Secret Manager (gRPC, which carries its own
# BoringSSL rather than Python's OpenSSL). Stand-ins are not AWS or Google endpoints. Requires Docker.

load crypto_fixture

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"

setup_file() {
    crypto_fixture_begin
    crypto_require_images tls-probe-client
    local w="$CRYPTO_WORK/sdk" backend net fernet kind
    mkdir -p "$w"
    backend="$(crypto_build_backend "$REPO")" || { echo "backend image build failed" >&2; return 1; }
    crypto_run --rm --user "$(id -u):$(id -g)" -v "$w:/w" -w /w --network none "$(crypto_image tls-probe-client)" sh -ec '
        openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout ca.key -out ca.crt -days 2 -subj "/CN=bioaf test CA" 2>/dev/null
        openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout srv.key -out srv.csr -subj "/CN=hybrid.test" 2>/dev/null
        printf "subjectAltName=DNS:hybrid.test,DNS:classical.test\n" > san
        openssl x509 -req -in srv.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out srv.crt -days 1 -extfile san 2>/dev/null
        chmod 0644 ca.crt srv.crt srv.key; rm -f ca.key ca.srl srv.csr san'
    cp "$REPO/tests/shell/fixtures/crypto/sdk/sdk_standin.py" "$w/"
    chmod 0644 "$w/sdk_standin.py"
    net="$(crypto_network sdk)"
    for kind in hybrid classical; do
        crypto_run -d --network "$net" --network-alias "$kind.test" -v "$w:/w:ro" "$(crypto_image tls-probe-client)" \
            python3 -u /w/sdk_standin.py "$kind" >/dev/null
    done
    fernet="$(python3 -I -c 'import base64,os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())')"
    CRYPTO_SDK_TARGET="$(crypto_run -d --network "$net" -v "$w:/w:ro" -e BIOAF_COMPUTE_MODE=local \
        -e BIOAF_ENCRYPTION_KEYS="$fernet" -e REQUESTS_CA_BUNDLE=/w/ca.crt -e GRPC_DEFAULT_SSL_ROOTS_FILE_PATH=/w/ca.crt \
        --entrypoint sleep "$backend" 1800)"
    export CRYPTO_SDK_TARGET CRYPTO_SDK_WORK="$CRYPTO_WORK"
    local tries=0
    until docker exec "$CRYPTO_SDK_TARGET" python -c 'import socket; [socket.create_connection((h, p), 2) for h in ("hybrid.test", "classical.test") for p in (9443, 10443)]' 2>/dev/null; do
        tries=$((tries + 1)); [ "$tries" -lt 60 ] || { echo "stand-ins did not start" >&2; return 1; }; sleep 1
    done
}

teardown_file() {
    local leftover
    leftover="$(docker ps -aq --filter label=bioaf.diagnostics=observer)"
    crypto_fixture_end
    [ -z "$leftover" ] || { echo "observer containers left: $leftover" >&2; return 1; }
}

# observed <peer> <python statements>: observe the target while it runs the statements once.
observed() {
    local peer="$1" code="$2" err="$CRYPTO_SDK_WORK/observe.err" report="$CRYPTO_SDK_WORK/observe.json" pid tries=0
    : > "$err"
    python3 -I "$REPO/scripts/security/crypto_diagnostics.py" --observe-container "$CRYPTO_SDK_TARGET" \
        --observe-peer "$peer" --observe-seconds 20 --operation-ref "sdk-$BATS_TEST_NUMBER" --allow-pull \
        --allow-build --output "$report" 2>"$err" &
    pid=$!
    until grep -q 'perform the operation now' "$err"; do
        tries=$((tries + 1))
        if [ "$tries" -ge 900 ] || ! kill -0 "$pid" 2>/dev/null; then cat "$err" >&2; return 1; fi
        sleep 1
    done
    CLIENT="$(docker exec "$CRYPTO_SDK_TARGET" timeout 15 python -c "$code" 2>&1 | tail -1)"
    status=0
    wait "$pid" || status=$?
    output="$(cat "$report")"
}

groups() { printf '%s' "$output" | python3 -c 'import json,sys
o=[o for o in json.load(sys.stdin)["observations"] if o["kind"]=="tls_observation"][0]
print(" ".join(sorted(set(str(c[sys.argv[1]]) for c in o["connections"]))))' "$1"; }

BOTO='import boto3
c = boto3.client("s3", endpoint_url="https://HOST:9443", verify="/w/ca.crt", region_name="us-east-1", aws_access_key_id="AKIAFIXTURE", aws_secret_access_key="fixture")
print(len(c.list_buckets()["Buckets"]))'
GCS='from google.auth.credentials import AnonymousCredentials
from google.cloud import storage
c = storage.Client(project="p", credentials=AnonymousCredentials(), client_options={"api_endpoint": "https://HOST:9443"})
print(c.get_bucket("b").name)'
GRPC='from google.auth.credentials import AnonymousCredentials
from google.cloud import secretmanager
c = secretmanager.SecretManagerServiceClient(credentials=AnonymousCredentials(), client_options={"api_endpoint": "HOST:10443"})
try:
    c.access_secret_version(name="projects/p/secrets/s/versions/1", timeout=5)
except Exception as e:
    print(type(e).__name__)'

@test "boto3 (S3) negotiates X25519MLKEM768 with a hybrid-preferring endpoint" {
    observed hybrid.test:9443 "${BOTO//HOST/hybrid.test}"
    [ "$CLIENT" = 0 ]
    [ "$(groups status)" = hybrid_observed ]
}

@test "boto3 falls back to secp256r1 with a classical-only endpoint" {
    observed classical.test:9443 "${BOTO//HOST/classical.test}"
    [ "$CLIENT" = 0 ]
    [ "$(groups status)" = classical_observed ]
    [ "$(groups group)" = secp256r1 ]
}

@test "google-cloud-storage negotiates X25519MLKEM768 with a hybrid-preferring endpoint" {
    observed hybrid.test:9443 "${GCS//HOST/hybrid.test}"
    [ "$CLIENT" = b ]
    [ "$(groups status)" = hybrid_observed ]
}

@test "the gRPC client (Secret Manager, grpcio's own BoringSSL) negotiates X25519MLKEM768 on its own connection" {
    observed hybrid.test:10443 "${GRPC//HOST/hybrid.test}"
    [ "$(groups status)" = hybrid_observed ]
    [ "$(groups client_offered_key_shares | tr -d "[]',")" = "X25519MLKEM768 X25519" ]
}

@test "the gRPC client falls back to secp256r1 with a classical-only endpoint" {
    observed classical.test:10443 "${GRPC//HOST/classical.test}"
    [ "$(groups status)" = classical_observed ]
    [ "$(groups group)" = secp256r1 ]
}
