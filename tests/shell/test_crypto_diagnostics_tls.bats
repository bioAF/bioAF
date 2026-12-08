#!/usr/bin/env bats
# Real TLS handshakes for the cryptography diagnostics (dec-sec step 01). A fresh throwaway CA, a fresh nginx
# peer on the pinned image with bioAF's production ssl_* settings, and the collector run inside the pinned
# clients: the probe client (OpenSSL 3.5.9, offers X25519MLKEM768) and a Python 3.10 / OpenSSL 3.0 client that
# cannot. What is asserted is what the handshake actually negotiated and whether the peer verified; nothing is
# mocked. Requires Docker; every resource is created for this run and removed afterwards.

load crypto_fixture

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"

setup_file() {
    crypto_fixture_begin
    crypto_require_images tls-peer tls-probe-client classical-client
    local pki="$CRYPTO_WORK/pki" net peer
    mkdir -p "$pki"
    crypto_pki "$pki"
    cat > "$pki/nginx.conf" <<'EOF'
events {}
http {
    # bioAF's production TLS lines (docker/nginx.conf), no ssl_ecdh_curve: the library default groups.
    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_ciphers HIGH:!aNULL:!MD5:!RC4;
    ssl_prefer_server_ciphers on;
    server { listen 8443 ssl; ssl_certificate /pki/srv.crt; ssl_certificate_key /pki/srv.key; return 200 ok; }
    server { listen 8444 ssl; ssl_certificate /pki/srv.crt; ssl_certificate_key /pki/srv.key; ssl_ecdh_curve X25519; return 200 ok; }
    server { listen 8445 ssl; ssl_certificate /pki/expired.crt; ssl_certificate_key /pki/expired.key; return 200 ok; }
    server { listen 8446 ssl; ssl_certificate /pki/renewed.crt; ssl_certificate_key /pki/renewed.key; return 200 ok; }
}
EOF
    net="$(crypto_network tls)"
    peer="$(crypto_run -d --network "$net" --network-alias probe.test -v "$pki:/pki:ro" \
        "$(crypto_image tls-peer)" nginx -c /pki/nginx.conf -g 'daemon off;')"
    # A listener that accepts and never answers, for the bounded-timeout case.
    crypto_run -d --network "$net" --network-alias silent.test "$(crypto_image tls-probe-client)" \
        python3 -c 'import socket,time; s=socket.socket(); s.bind(("0.0.0.0",8447)); s.listen(); c=s.accept(); time.sleep(600)' >/dev/null
    export CRYPTO_NET="$net" CRYPTO_PEER="$peer" CRYPTO_PKI="$pki"
    local tries=0
    until crypto_run --rm --network "$net" "$(crypto_image tls-probe-client)" \
        sh -c 'openssl s_client -connect probe.test:8443 </dev/null >/dev/null 2>&1'; do
        tries=$((tries + 1)); [ "$tries" -lt 20 ] || { echo "nginx fixture did not start" >&2; return 1; }
        sleep 1
    done
}

teardown_file() {
    crypto_fixture_end
}

# diag_in <client-image-name> [docker args --] <collector args...>: run the collector from this checkout inside
# that pinned client, as a non-root user on a read-only filesystem, on the fixture network.
diag_in() {
    local image="$1" network="$CRYPTO_NET"
    shift
    if [ "$1" = --netns ]; then network="container:$CRYPTO_PEER"; shift; fi
    run crypto_run --rm --user 65532:65532 --read-only --network "$network" \
        -v "$REPO:/src:ro" -v "$CRYPTO_PKI/ca.crt:/ca/ca.crt:ro" \
        "$(crypto_image "$image")" python3 -I /src/scripts/security/crypto_diagnostics.py "$@"
}

obs() { printf '%s' "$output" | python3 -c 'import json,sys
d=json.load(sys.stdin)
rows=[o for o in d["observations"] if o["target"]["port"]==int(sys.argv[1])]
v=rows[0]
for k in sys.argv[2].split("."): v=v[k]
print(json.dumps(v) if isinstance(v,(dict,list)) else v)' "$1" "$2"; }

top() { printf '%s' "$output" | python3 -c 'import json,sys; v=json.load(sys.stdin)[sys.argv[1]]; print(json.dumps(v) if isinstance(v,(dict,list)) else v)' "$1"; }

@test "a hybrid-capable client and peer negotiate X25519MLKEM768, verified, with the served leaf's identity" {
    diag_in tls-probe-client --tls-target probe.test:8443 --client host --ca-file /ca/ca.crt
    [ "$status" -eq 0 ]
    [ "$(obs 8443 status)" = hybrid_observed ]
    [ "$(obs 8443 negotiated_group)" = X25519MLKEM768 ]
    [ "$(obs 8443 protocol)" = TLSv1.3 ]
    [ "$(obs 8443 trust)" = verified ]
    [ "$(obs 8443 evidence_class)" = live_handshake ]
    [ "$(obs 8443 client.mode)" = host ]
    [[ "$(obs 8443 client.version)" == "OpenSSL 3.5."* ]]
    [ "$(obs 8443 target.verify_name)" = probe.test ]
    [ "$(obs 8443 target.verify_kind)" = dns ]
    [[ "$(obs 8443 trust_store)" == ca_file:* ]]
    [ "$(obs 8443 peer_leaf_sha256)" = "$(cat "$CRYPTO_PKI/srv.sha256")" ]
    [ "$(top completeness)" = complete ]
}

@test "a hybrid-capable client against a classical-only peer observes classical, not its own capability" {
    diag_in tls-probe-client --tls-target probe.test:8444 --client host --ca-file /ca/ca.crt
    [ "$status" -eq 0 ]
    [ "$(obs 8444 status)" = classical_observed ]
    [ "$(obs 8444 negotiated_group)" = X25519 ]
    [ "$(obs 8444 trust)" = verified ]
}

@test "a classical-only client on Python 3.10 observes classical against the hybrid-capable peer" {
    diag_in classical-client --tls-target probe.test:8443 --client host --ca-file /ca/ca.crt
    [ "$status" -eq 0 ]
    [ "$(obs 8443 status)" = classical_observed ]
    [[ "$(obs 8443 client.version)" == "OpenSSL 3.0."* ]]
    [ "$(obs 8443 peer_leaf_sha256)" = "$(cat "$CRYPTO_PKI/srv.sha256")" ]
    printf '%s' "$output" | python3 -c 'import json,sys; assert json.load(sys.stdin)["host"]["python"]["version"].startswith("3.10.")'
}

@test "a wrong verification name is a trust failure, never a protected result, and the run is partial" {
    diag_in tls-probe-client --tls-target probe.test:8443 --client host --ca-file /ca/ca.crt --verify-name other.test
    [ "$status" -eq 1 ]
    [ "$(obs 8443 status)" = inspection_error ]
    [ "$(obs 8443 trust)" = failed ]
    [ "$(obs 8443 negotiated_group)" = None ]
    [ "$(top completeness)" = partial ]
}

@test "a peer the trust store does not know is a trust failure" {
    diag_in tls-probe-client --tls-target probe.test:8443 --client host
    [ "$status" -eq 1 ]
    [ "$(obs 8443 trust)" = failed ]
    [ "$(obs 8443 trust_store)" = client_default ]
}

@test "an expired certificate is a trust failure" {
    diag_in tls-probe-client --tls-target probe.test:8445 --client host --ca-file /ca/ca.crt
    [ "$status" -eq 1 ]
    [ "$(obs 8445 trust)" = failed ]
    [ "$(obs 8445 trust_error)" = "certificate has expired" ]
}

@test "an IP address target is verified against the certificate's IP name" {
    diag_in tls-probe-client --netns --tls-target 127.0.0.1:8443 --client host --ca-file /ca/ca.crt
    [ "$status" -eq 0 ]
    [ "$(obs 8443 status)" = hybrid_observed ]
    [ "$(obs 8443 target.verify_kind)" = ip ]
    [ "$(obs 8443 target.verify_name)" = 127.0.0.1 ]
}

@test "a renewed certificate changes the leaf identity, not the negotiation" {
    diag_in tls-probe-client --tls-target probe.test:8443 --tls-target probe.test:8446 --client host --ca-file /ca/ca.crt
    [ "$status" -eq 0 ]
    [ "$(obs 8446 status)" = hybrid_observed ]
    [ "$(obs 8446 peer_leaf_sha256)" = "$(cat "$CRYPTO_PKI/renewed.sha256")" ]
    [ "$(obs 8446 peer_leaf_sha256)" != "$(obs 8443 peer_leaf_sha256)" ]
    [ "$(obs 8446 peer_leaf_not_after)" != None ]
}

@test "a closed port and a peer that never answers are bounded inspection errors" {
    diag_in tls-probe-client --timeout 3 --tls-target probe.test:9 --tls-target silent.test:8447 --client host --ca-file /ca/ca.crt
    [ "$status" -eq 1 ]
    [ "$(obs 9 status)" = inspection_error ]
    [ "$(obs 9 error)" = handshake_failed ]
    [ "$(obs 8447 status)" = inspection_error ]
    [ "$(obs 8447 error)" = timeout ]
}
