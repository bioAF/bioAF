#!/usr/bin/env bats
# What Terraform and its cloud providers negotiate, from the built linux/amd64 serving image where bioAF runs them
# (dec-sec step 04e). A long-running container from that image is observed with the diagnostics' passive observer
# while `terraform plan` runs inside it: Terraform core reaches an http state backend on :8443 and the provider
# reaches a cloud API endpoint on :9443 of a stand-in (fixtures/crypto/go/api_standin.py, Python OpenSSL). Each is a
# separate observation, so each binary's own connections are measured. Providers are the versions bioAF's lock files
# pin, downloaded by `terraform init` from the public registry (network needed). Requires Docker.

load crypto_fixture

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
GOOGLE_VERSION=5.45.2
AWS_VERSION=5.100.0

setup_file() {
    crypto_fixture_begin
    crypto_require_images tls-probe-client
    local w="$CRYPTO_WORK/tf" backend net kind
    mkdir -p "$w/google" "$w/aws" "$w/cache"
    backend="$(crypto_build_backend "$REPO")" || { echo "backend image build failed" >&2; return 1; }
    crypto_run --rm --user "$(id -u):$(id -g)" -v "$w:/w" -w /w --network none "$(crypto_image tls-probe-client)" sh -ec '
        openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout ca.key -out ca.crt -days 2 -subj "/CN=bioaf test CA" 2>/dev/null
        openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout srv.key -out srv.csr -subj "/CN=hybrid.test" 2>/dev/null
        printf "subjectAltName=DNS:hybrid.test,DNS:classical.test\n" > san
        openssl x509 -req -in srv.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out srv.crt -days 1 -extfile san 2>/dev/null
        chmod 0644 ca.crt srv.crt srv.key; rm -f ca.key ca.srl srv.csr san'
    cp "$REPO/tests/shell/fixtures/crypto/go/api_standin.py" "$w/"
    # Terraform core reaches the state backend; the provider reaches only its custom API endpoint.
    for kind in hybrid classical; do
        mkdir -p "$w/google-$kind" "$w/aws-$kind"
        cat > "$w/google-$kind/main.tf" <<EOF
terraform {
  backend "http" { address = "https://$kind.test:8443/state" }
  required_providers {
    google = { source = "hashicorp/google", version = "$GOOGLE_VERSION" }
  }
}
provider "google" {
  access_token            = "fixture-token"
  project                 = "fixture-project"
  storage_custom_endpoint = "https://$kind.test:9443/storage/v1/"
}
data "google_storage_bucket" "b" { name = "b" }
EOF
        cat > "$w/aws-$kind/main.tf" <<EOF
terraform {
  backend "http" { address = "https://$kind.test:8443/state" }
  required_providers {
    aws = { source = "hashicorp/aws", version = "$AWS_VERSION" }
  }
}
provider "aws" {
  region                      = "us-east-1"
  access_key                  = "AKIAFIXTURE"
  secret_key                  = "fixture-secret"
  skip_credentials_validation = true
  skip_requesting_account_id  = true
  skip_metadata_api_check     = true
  s3_use_path_style           = true
  endpoints { s3 = "https://$kind.test:9443" }
}
data "aws_s3_bucket" "b" { bucket = "b" }
EOF
    done
    chmod -R a+rwX "$w"
    net="$(crypto_network tf)"
    for kind in hybrid classical; do
        crypto_run -d --network "$net" --network-alias "$kind.test" -v "$w:/w:ro" "$(crypto_image tls-probe-client)" \
            python3 -u /w/api_standin.py "$kind" >/dev/null
    done
    # The target: the serving image, idle; terraform runs in it with the test CA as its trust store (Go honours
    # SSL_CERT_FILE, which bioAF's Terraform executor passes through) and a shared provider cache.
    CRYPTO_TF_TARGET="$(crypto_run -d --network "$net" -v "$w:/w" -e SSL_CERT_FILE=/w/ca.crt \
        -e TF_PLUGIN_CACHE_DIR=/w/cache -e TF_IN_AUTOMATION=1 --entrypoint sleep "$backend" 3600)"
    export CRYPTO_TF_TARGET CRYPTO_TF_WORK="$CRYPTO_WORK"
    local dir
    for dir in google-hybrid google-classical aws-hybrid aws-classical; do
        docker exec -w "/w/$dir" "$CRYPTO_TF_TARGET" terraform init -input=false -no-color >/dev/null ||
            { echo "terraform init failed in $dir" >&2; return 1; }
    done
}

teardown_file() {
    local leftover
    leftover="$(docker ps -aq --filter label=bioaf.diagnostics=observer)"
    crypto_fixture_end
    [ -z "$leftover" ] || { echo "observer containers left: $leftover" >&2; return 1; }
}

# observed_plan <dir> <peer>: observe the target's connections to <peer> while `terraform plan` runs in /w/<dir>.
observed_plan() {
    local dir="$1" peer="$2" err="$CRYPTO_TF_WORK/observe.err" report="$CRYPTO_TF_WORK/observe.json" pid tries=0
    : > "$err"
    python3 -I "$REPO/scripts/security/crypto_diagnostics.py" --observe-container "$CRYPTO_TF_TARGET" \
        --observe-peer "$peer" --observe-seconds 45 --operation-ref "tf-$BATS_TEST_NUMBER" --allow-pull \
        --allow-build --output "$report" 2>"$err" &
    pid=$!
    until grep -q 'perform the operation now' "$err"; do
        tries=$((tries + 1))
        if [ "$tries" -ge 900 ] || ! kill -0 "$pid" 2>/dev/null; then cat "$err" >&2; return 1; fi
        sleep 1
    done
    docker exec -w "/w/$dir" "$CRYPTO_TF_TARGET" timeout 40 terraform plan -input=false -no-color -lock=false \
        >/dev/null 2>&1 || true
    status=0
    wait "$pid" || status=$?
    output="$(cat "$report")"
}

conns() { printf '%s' "$output" | python3 -c 'import json,sys
o=[o for o in json.load(sys.stdin)["observations"] if o["kind"]=="tls_observation"][0]
print(" ".join(sorted(set(str(c[sys.argv[1]]) for c in o["connections"]))))' "$1"; }
offered() { printf '%s' "$output" | python3 -c 'import json,sys
o=[o for o in json.load(sys.stdin)["observations"] if o["kind"]=="tls_observation"][0]
print(" ".join(sorted(set(",".join(c["client_offered_key_shares"]) for c in o["connections"]))))'; }

@test "Terraform core reaches its state backend with X25519MLKEM768" {
    observed_plan google-hybrid hybrid.test:8443
    [ "$(conns status)" = hybrid_observed ]
    [ "$(conns group)" = X25519MLKEM768 ]
    [ "$(conns client_outcome)" = continued ]
}

@test "Terraform core falls back to secp256r1 after a HelloRetryRequest with a classical-only state backend" {
    observed_plan google-classical classical.test:8443
    [ "$(conns status)" = classical_observed ]
    [ "$(conns group)" = secp256r1 ]
    [ "$(conns hello_retry)" = True ]
}

@test "the pinned google provider negotiates classical X25519 even with a hybrid-preferring API" {
    observed_plan google-hybrid hybrid.test:9443
    [ "$(conns group)" = X25519 ]
    [ "$(conns status)" = classical_observed ]
    [[ "$(offered)" != *MLKEM* ]]
}

@test "the pinned aws provider negotiates classical X25519 even with a hybrid-preferring API" {
    observed_plan aws-hybrid hybrid.test:9443
    [ "$(conns group)" = X25519 ]
    [ "$(conns status)" = classical_observed ]
    [[ "$(offered)" != *MLKEM* ]]
    [[ "$(offered)" != *Kyber* ]]
}

@test "the serving image's terraform binary and the cached providers carry the Go defaults that explain this" {
    local tf="$CRYPTO_TF_WORK/terraform.bin"
    docker cp "$CRYPTO_TF_TARGET:/usr/local/bin/terraform" "$tf"
    run python3 -I "$REPO/scripts/security/go_buildinfo.py" "$tf" \
        "$(find "$CRYPTO_TF_WORK/tf/cache" -name "terraform-provider-google_v${GOOGLE_VERSION}_x5" | head -1)" \
        "$(find "$CRYPTO_TF_WORK/tf/cache" -name "terraform-provider-aws_v${AWS_VERSION}_x5" | head -1)"
    [ "$status" -eq 0 ]
    [ "$(printf '%s' "$output" | python3 -c 'import json,sys; print(" ".join(b["default_key_exchange"] for b in json.load(sys.stdin)["binaries"]))')" = "hybrid_default classical_default classical_default" ]
}
