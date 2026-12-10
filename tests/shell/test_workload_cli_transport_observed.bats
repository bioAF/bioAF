#!/usr/bin/env bats
# What the workload storage tools negotiate, run from the pinned staging images bioAF uses for stage-in and save
# (dec-sec step 04d, observation feasibility against current images; nothing is changed). The images are the
# `cloud-sdk-slim` and `aws-cli` references in docker/image-inputs.json. Inside them, `gcloud storage`, `curl` (the
# GCS staging fallback) and `aws s3` each make one request to a stand-in (fixtures/crypto/sdk/sdk_standin.py,
# Python OpenSSL, not Google or AWS) while the passive observer watches that container. Requires Docker.

load crypto_fixture

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"

pin() { python3 -I -c 'import json,sys; print([x["reference"] for x in json.load(open(sys.argv[1]))["images"] if x["name"]==sys.argv[2]][0])' "$REPO/docker/image-inputs.json" "$1"; }

setup_file() {
    crypto_fixture_begin
    crypto_require_images tls-probe-client
    local w="$CRYPTO_WORK/cli" net kind gcloud_image aws_image
    mkdir -p "$w"
    gcloud_image="$(pin cloud-sdk-slim)" aws_image="$(pin aws-cli)"
    docker pull -q --platform linux/amd64 "$gcloud_image" >/dev/null
    docker pull -q --platform linux/amd64 "$aws_image" >/dev/null
    crypto_run --rm --user "$(id -u):$(id -g)" -v "$w:/w" -w /w --network none "$(crypto_image tls-probe-client)" sh -ec '
        # Strict X.509 verification (Python 3.13+, as bundled with gcloud) needs these extensions.
        openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout ca.key -out ca.crt -days 2 -subj "/CN=bioaf test CA" \
            -addext basicConstraints=critical,CA:TRUE -addext keyUsage=critical,keyCertSign,cRLSign 2>/dev/null
        openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout srv.key -out srv.csr -subj "/CN=hybrid.test" 2>/dev/null
        printf "subjectAltName=DNS:hybrid.test,DNS:classical.test\nauthorityKeyIdentifier=keyid\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=serverAuth\n" > san
        openssl x509 -req -in srv.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out srv.crt -days 1 -extfile san 2>/dev/null
        echo fixture-token > token
        chmod 0644 ca.crt srv.crt srv.key token; rm -f ca.key ca.srl srv.csr san'
    cp "$REPO/tests/shell/fixtures/crypto/sdk/sdk_standin.py" "$w/"
    chmod 0644 "$w/sdk_standin.py"
    net="$(crypto_network cli)"
    for kind in hybrid classical; do
        crypto_run -d --network "$net" --network-alias "$kind.test" -v "$w:/w:ro" "$(crypto_image tls-probe-client)" \
            python3 -u /w/sdk_standin.py "$kind" >/dev/null
    done
    CRYPTO_GCLOUD="$(crypto_run -d --network "$net" -v "$w:/w:ro" -e CLOUDSDK_CORE_CUSTOM_CA_CERTS_FILE=/w/ca.crt \
        -e CLOUDSDK_AUTH_ACCESS_TOKEN_FILE=/w/token -e CLOUDSDK_CORE_DISABLE_PROMPTS=1 --entrypoint sleep "$gcloud_image" 1800)"
    CRYPTO_AWSCLI="$(crypto_run -d --network "$net" -v "$w:/w:ro" -e AWS_ACCESS_KEY_ID=AKIAFIXTURE \
        -e AWS_SECRET_ACCESS_KEY=fixture -e AWS_DEFAULT_REGION=us-east-1 -e AWS_CA_BUNDLE=/w/ca.crt \
        --entrypoint sleep "$aws_image" 1800)"
    export CRYPTO_GCLOUD CRYPTO_AWSCLI CRYPTO_CLI_WORK="$CRYPTO_WORK"
    local tries=0
    until docker exec "$CRYPTO_GCLOUD" curl -s -o /dev/null --cacert /w/ca.crt https://hybrid.test:9443/x &&
        docker exec "$CRYPTO_GCLOUD" curl -s -o /dev/null --cacert /w/ca.crt https://classical.test:9443/x; do
        tries=$((tries + 1)); [ "$tries" -lt 60 ] || { echo "stand-ins did not start" >&2; return 1; }; sleep 1
    done
}

teardown_file() {
    local leftover
    leftover="$(docker ps -aq --filter label=bioaf.diagnostics=observer)"
    crypto_fixture_end
    [ -z "$leftover" ] || { echo "observer containers left: $leftover" >&2; return 1; }
}

# observed <container> <peer> <command...>: observe the container while it runs the command once.
observed() {
    local target="$1" peer="$2" err="$CRYPTO_CLI_WORK/observe.err" report="$CRYPTO_CLI_WORK/observe.json" pid tries=0
    shift 2
    : > "$err"
    python3 -I "$REPO/scripts/security/crypto_diagnostics.py" --observe-container "$target" --observe-peer "$peer" \
        --observe-seconds 30 --operation-ref "cli-$BATS_TEST_NUMBER" --allow-pull --allow-build --output "$report" 2>"$err" &
    pid=$!
    until grep -q 'perform the operation now' "$err"; do
        tries=$((tries + 1))
        if [ "$tries" -ge 900 ] || ! kill -0 "$pid" 2>/dev/null; then cat "$err" >&2; return 1; fi
        sleep 1
    done
    docker exec "$target" timeout 25 "$@" >/dev/null 2>&1 || true
    status=0
    wait "$pid" || status=$?
    output="$(cat "$report")"
}

values() { printf '%s' "$output" | python3 -c 'import json,sys
o=[o for o in json.load(sys.stdin)["observations"] if o["kind"]=="tls_observation"][0]
print(" ".join(sorted(set(str(c[sys.argv[1]]) for c in o["connections"]))))' "$1"; }

@test "curl in the GCS staging image negotiates X25519MLKEM768 with a hybrid-preferring endpoint" {
    observed "$CRYPTO_GCLOUD" hybrid.test:9443 curl -fsS --cacert /w/ca.crt https://hybrid.test:9443/storage/v1/b/b
    [ "$(values status)" = hybrid_observed ]
}

@test "gcloud storage in the GCS staging image negotiates X25519MLKEM768 with a hybrid-preferring endpoint" {
    observed "$CRYPTO_GCLOUD" hybrid.test:9443 env CLOUDSDK_API_ENDPOINT_OVERRIDES_STORAGE=https://hybrid.test:9443/storage/v1/ \
        gcloud storage buckets describe gs://b '--format=value(name)'
    [ "$(values status)" = hybrid_observed ]
    [ "$(values client_offered_key_shares | tr -d "[]',")" = "X25519MLKEM768 X25519" ]
}

@test "gcloud storage falls back to secp256r1 with a classical-only endpoint" {
    observed "$CRYPTO_GCLOUD" classical.test:9443 env CLOUDSDK_API_ENDPOINT_OVERRIDES_STORAGE=https://classical.test:9443/storage/v1/ \
        gcloud storage buckets describe gs://b '--format=value(name)'
    [ "$(values status)" = classical_observed ]
    [ "$(values group)" = secp256r1 ]
}

@test "aws s3 in the S3 staging image negotiates X25519MLKEM768 with a hybrid-preferring endpoint" {
    observed "$CRYPTO_AWSCLI" hybrid.test:9443 aws s3 ls --endpoint-url https://hybrid.test:9443
    [ "$(values status)" = hybrid_observed ]
    [ "$(values client_offered_key_shares | tr -d "[]',")" = "X25519MLKEM768 X25519" ]
}

@test "aws s3 falls back to secp256r1 with a classical-only endpoint" {
    observed "$CRYPTO_AWSCLI" classical.test:9443 aws s3 ls --endpoint-url https://classical.test:9443
    [ "$(values status)" = classical_observed ]
    [ "$(values group)" = secp256r1 ]
}
