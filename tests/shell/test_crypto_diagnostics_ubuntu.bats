#!/usr/bin/env bats
# The cryptography diagnostics on each supported host release's userspace (dec-sec step 01): digest-pinned
# Ubuntu 22.04, 24.04 and 26.04 containers with that release's own python3, openssl and openssh-client from the
# Ubuntu archive, running the collector from this checkout as a non-root user. 22.04 runs it on Python 3.10, the
# host minimum. Each release's actual tools decide what is observed against one fresh hybrid-capable nginx peer.
# This is userspace evidence only: not the host kernel, systemd, an OS upgrade or a live Installation.
# Set CRYPTO_EVIDENCE_DIR to keep each release's resolved package versions and report.

load crypto_fixture

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
RELEASES="22.04 24.04 26.04"

setup_file() {
    crypto_fixture_begin
    crypto_require_images tls-peer tls-probe-client ubuntu-22.04 ubuntu-24.04 ubuntu-26.04
    local pki="$CRYPTO_WORK/pki" net release
    mkdir -p "$pki"
    crypto_pki "$pki"
    printf 'events {}\nhttp {\n    ssl_protocols TLSv1.2 TLSv1.3;\n    ssl_ciphers HIGH:!aNULL:!MD5:!RC4;\n    ssl_prefer_server_ciphers on;\n    server { listen 8443 ssl; ssl_certificate /pki/srv.crt; ssl_certificate_key /pki/srv.key; return 200 ok; }\n}\n' > "$pki/nginx.conf"
    net="$(crypto_network ubuntu)"
    crypto_run -d --network "$net" --network-alias probe.test -v "$pki:/pki:ro" \
        "$(crypto_image tls-peer)" nginx -c /pki/nginx.conf -g 'daemon off;' >/dev/null
    for release in $RELEASES; do
        crypto_run -d --name "ubuntu-$release-$CRYPTO_RUN_ID" --network "$net" -v "$REPO:/src:ro" \
            -v "$pki/ca.crt:/ca/ca.crt:ro" "$(crypto_image "ubuntu-$release")" sleep 3600 >/dev/null
        docker exec "ubuntu-$release-$CRYPTO_RUN_ID" sh -ec 'export DEBIAN_FRONTEND=noninteractive
            apt-get update -qq >/dev/null
            apt-get install -y -qq --no-install-recommends python3 openssl openssh-client ca-certificates >/dev/null' \
            || { echo "Ubuntu $release packages did not install" >&2; return 1; }
    done
    export CRYPTO_NET="$net"
}

teardown_file() {
    crypto_fixture_end
}

# diag <release> <collector args...>: the collector as an unprivileged user on that release's own python3.
diag() {
    local release="$1"
    shift
    run docker exec --user 65534:65534 "ubuntu-$release-$CRYPTO_RUN_ID" python3 -I /src/scripts/security/crypto_diagnostics.py "$@"
    if [ -n "${CRYPTO_EVIDENCE_DIR:-}" ]; then
        mkdir -p "$CRYPTO_EVIDENCE_DIR"
        printf '%s\n' "$output" > "$CRYPTO_EVIDENCE_DIR/ubuntu-$release-report.json"
        docker exec "ubuntu-$release-$CRYPTO_RUN_ID" dpkg-query -W python3 openssl openssh-client ca-certificates \
            > "$CRYPTO_EVIDENCE_DIR/ubuntu-$release-packages.txt"
    fi
}

field() { printf '%s' "$output" | python3 -c "import json,sys; v=json.load(sys.stdin)
for k in sys.argv[1].split('.'):
    v=v[k] if not isinstance(v,list) else v[int(k)]
print(json.dumps(v) if isinstance(v,(dict,list)) else v)" "$1"; }

@test "Ubuntu 22.04 runs the collector on Python 3.10 and its OpenSSL 3.0 client observes classical" {
    diag 22.04 --tls-target probe.test:8443 --client host --ca-file /ca/ca.crt
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [[ "$(field host.python.version)" == 3.10.* ]]
    [ "$(field host.os_release.version_id)" = 22.04 ]
    [[ "$(field host.tools.openssl.version)" == "OpenSSL 3.0."* ]]
    [ "$(field host.tools.openssl.ml_kem)" = False ]
    [[ "$(field host.tools.ssh.hybrid_kex)" != *mlkem768x25519-sha256* ]]
    [ "$(field observations.0.status)" = classical_observed ]
    [ "$(field observations.0.trust)" = verified ]
}

@test "Ubuntu 24.04's OpenSSL client also observes classical against the same hybrid-capable peer" {
    diag 24.04 --tls-target probe.test:8443 --client host --ca-file /ca/ca.crt
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ "$(field host.os_release.version_id)" = 24.04 ]
    [ "$(field host.tools.openssl.ml_kem)" = False ]
    [ "$(field observations.0.status)" = classical_observed ]
}

@test "Ubuntu 26.04's own OpenSSL client negotiates X25519MLKEM768 and its OpenSSH offers ML-KEM key exchange" {
    diag 26.04 --tls-target probe.test:8443 --client host --ca-file /ca/ca.crt
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ "$(field host.os_release.version_id)" = 26.04 ]
    [ "$(field host.tools.openssl.ml_kem)" = True ]
    [[ "$(field host.tools.ssh.hybrid_kex)" == *mlkem768x25519-sha256* ]]
    [ "$(field observations.0.status)" = hybrid_observed ]
    [ "$(field observations.0.negotiated_group)" = X25519MLKEM768 ]
}

@test "on every release, a host without Docker still completes the local inspection" {
    local release
    for release in $RELEASES; do
        diag "$release"
        [ "$status" -eq 0 ] || { echo "$release: $output"; return 1; }
        [ "$(field docker.present)" = False ]
        [ "$(field completeness)" = complete ]
    done
}
