#!/usr/bin/env bats
# The optional container TLS probe (dec-sec step 01) on both Docker image stores. For each store there are
# two fresh Docker-in-Docker daemons with empty data roots: an offline one whose registry traffic goes to a
# closed proxy, and a connected one. The collector runs inside the pinned Python 3.10 / OpenSSL 3.0 client with
# the dind image's docker CLI, as an operator's host would run it. The probe image is found only by the typed
# local identities docker/image-inputs.json approves for the active store, verified for linux/amd64, run by ID
# with --pull=never, and always removed. A pull happens only with --allow-pull. Requires Docker.

load crypto_fixture

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
STORES="classic containerd"
PROBE_INDEX="sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016"

setup_file() {
    crypto_fixture_begin
    crypto_require_images tls-peer tls-probe-client classical-client dind
    local pki="$CRYPTO_WORK/pki" net store mode name outer peer_id
    mkdir -p "$pki" "$CRYPTO_WORK/bin" "$CRYPTO_WORK/images"
    crypto_pki "$pki"
    printf 'events {}\nhttp {\n    ssl_protocols TLSv1.2 TLSv1.3;\n    ssl_ciphers HIGH:!aNULL:!MD5:!RC4;\n    ssl_prefer_server_ciphers on;\n    server { listen 8443 ssl; ssl_certificate /pki/srv.crt; ssl_certificate_key /pki/srv.key; return 200 ok; }\n}\n' > "$pki/nginx.conf"
    crypto_docker_cli "$CRYPTO_WORK/bin"
    # Approved pins arrive in the offline daemons as archives from this host's daemon: a verified pinned
    # upstream image may be reused, its containers and state never are.
    local ref
    for ref in tls-peer tls-probe-client; do
        docker pull -q --platform linux/amd64 "$(crypto_image "$ref")" >/dev/null
        docker save --platform linux/amd64 "$(crypto_image "$ref")" -o "$CRYPTO_WORK/images/$ref.tar"
    done
    outer="$(docker info --format '{{json .}}' | python3 -I "$REPO/scripts/docker_runtime.py" store)"
    net="$(crypto_network container)"
    for store in $STORES; do
        for mode in offline connected; do
            name="$mode-$store"
            crypto_dind "$name" "$store" "$mode" "$net" -v "$pki:/pki:ro"
            # An archive saved by digest loads untagged, so the peer runs by its loaded image ID.
            peer_id="$(crypto_in_dind "$name" load -q < "$CRYPTO_WORK/images/tls-peer.tar" | sed -n 's/^Loaded image ID: //p')"
            [ -n "$peer_id" ] || { echo "the nginx archive did not load into $name" >&2; return 1; }
            printf '%s' "$peer_id" > "$CRYPTO_WORK/peer-$name.id"
            # Labeled like bioAF's Compose nginx, so the collector inspects it as a serving container.
            crypto_in_dind "$name" run -d --platform linux/amd64 --pull=never -p 8443:8443 -v /pki:/pki:ro \
                --label com.docker.compose.service=nginx --label com.docker.compose.project=docker \
                "$peer_id" nginx -c /pki/nginx.conf -g 'daemon off;' >/dev/null
        done
    done
    export CRYPTO_NET="$net" CRYPTO_PKI="$pki" CRYPTO_OUTER_STORE="$outer"
}

teardown_file() {
    crypto_fixture_end
}

# diag <dind name> <collector args...>: the collector from this checkout inside the classical client, as a
# non-root user on a read-only filesystem, talking to that daemon. Both clients probe <dind name>:8443.
diag() {
    local name="$1"
    shift
    run crypto_run --rm --user 65532:65532 --read-only --tmpfs /tmp --network "$CRYPTO_NET" \
        -e HOME=/tmp -e "DOCKER_HOST=tcp://$name:2375" \
        -v "$CRYPTO_WORK/bin/docker:/usr/local/bin/docker:ro" -v "$REPO:/src:ro" -v "$CRYPTO_PKI/ca.crt:/ca/ca.crt:ro" \
        "$(crypto_image classical-client)" python3 -I /src/scripts/security/crypto_diagnostics.py \
        --tls-target "$name:8443" --verify-name probe.test --ca-file /ca/ca.crt "$@"
}

row() { printf '%s' "$output" | python3 -c 'import json,sys
d=json.load(sys.stdin)
r=[o for o in d["observations"] if o["client"]["mode"]==sys.argv[1]][0]
for k in sys.argv[2].split("."): r=r[k]
print(json.dumps(r) if isinstance(r,(dict,list)) else r)' "$1" "$2"; }

# pulls <dind>: image pull requests the daemon has received (its debug log records every API request).
pulls() { docker logs "$1-$CRYPTO_RUN_ID" 2>&1 | grep -c 'request-url="/v[0-9.]*/images/create' || true; }

probe_containers() { crypto_in_dind "$1" ps -aq --filter label=bioaf.diagnostics=probe | wc -l | tr -d ' '; }

@test "without the probe image or --allow-pull, the container probe is a recorded gap and nothing is pulled" {
    local store before
    for store in $STORES; do
        before="$(pulls "offline-$store")"
        diag "offline-$store" --client host --client container --container-network host
        [ "$status" -eq 1 ] || { echo "$store: $status $output"; return 1; }
        [ "$(row container status)" = inspection_error ]
        [ "$(row container error)" = probe_image_missing ]
        [ "$(row container client.image_store)" = "$store" ]
        [ "$(row host status)" = classical_observed ]
        [ "$(pulls "offline-$store")" = "$before" ]
        [ "$(probe_containers "offline-$store")" = 0 ]
    done
}

@test "a running nginx service reports the OpenSSL its own process loads" {
    local store
    for store in $STORES; do
        diag "offline-$store" --client host
        [ "$status" -eq 0 ] || { echo "$store: $output"; return 1; }
        printf '%s' "$output" | python3 -c 'import json,sys
rows=[r for r in json.load(sys.stdin)["serving_containers"] if r["service"]=="nginx"]
assert len(rows)==1, rows
assert rows[0]["tls_library"].startswith("OpenSSL 3.5.9"), rows[0]
assert rows[0]["source"]=="nginx -V", rows[0]
assert rows[0]["image_id"].startswith("sha256:"), rows[0]'
    done
}

@test "a local image wearing the approved tag but other content is never run" {
    local store before
    for store in $STORES; do
        local peer
        peer="$(cat "$CRYPTO_WORK/peer-connected-$store.id")"
        crypto_in_dind "connected-$store" tag "$peer" python:3.12.16-slim-trixie
        crypto_in_dind "connected-$store" tag "$peer" docker.io/library/python:3.12.16-slim-trixie
        before="$(pulls "connected-$store")"
        diag "connected-$store" --client container --container-network host
        [ "$status" -eq 1 ]
        [ "$(row container error)" = probe_image_missing ]
        [ "$(pulls "connected-$store")" = "$before" ]
        [ "$(probe_containers "connected-$store")" = 0 ]
        # Untag only: the peer container keeps using the image.
        crypto_in_dind "connected-$store" rmi -f python:3.12.16-slim-trixie docker.io/library/python:3.12.16-slim-trixie >/dev/null
    done
}

@test "an approved index without its linux/amd64 content is not executed" {
    crypto_in_dind connected-containerd pull -q --platform linux/arm64 "$(crypto_image tls-probe-client)" >/dev/null
    diag connected-containerd --client container --container-network host
    [ "$status" -eq 1 ]
    [ "$(row container error)" = probe_image_platform_mismatch ]
    [ "$(probe_containers connected-containerd)" = 0 ]
}

@test "an approved archive loaded offline verifies by its typed local ID and observes the hybrid group" {
    local store kind
    for store in $STORES; do
        crypto_in_dind "offline-$store" load -q < "$CRYPTO_WORK/images/tls-probe-client.tar" >/dev/null
        before="$(pulls "offline-$store")"
        diag "offline-$store" --client host --client container --container-network host
        [ "$status" -eq 0 ] || { echo "$store: $output"; return 1; }
        [ "$(row container status)" = hybrid_observed ]
        [ "$(row container negotiated_group)" = X25519MLKEM768 ]
        [ "$(row container trust)" = verified ]
        [ "$(row container route)" = container_host_network ]
        [ "$(row container client.image_store)" = "$store" ]
        [ "$(row container client.repo_digests)" = '[]' ]
        [ "$(row container client.verification)" = typed_local_id ]
        [[ "$(row container client.openssl_version)" == "OpenSSL 3.5."* ]]
        [ "$(row container client.approved_index_digest)" = "$PROBE_INDEX" ]
        if [ "$store" = classic ]; then
            kind=config
        elif [ "$CRYPTO_OUTER_STORE" = containerd ]; then
            kind=manifest
        else
            kind=docker-archive-manifest
        fi
        [ "$(row container client.identity_kind)" = "$kind" ]
        # The same target from the classical host tool stays its own, separately attributed observation.
        [ "$(row host status)" = classical_observed ]
        [ "$(row host id)" != "$(row container id)" ]
        [ "$(pulls "offline-$store")" = "$before" ]
        [ "$(probe_containers "offline-$store")" = 0 ]
    done
}

@test "--allow-pull acquires only the approved pin on a connected daemon, then verifies and runs it by ID" {
    local store kind before
    for store in $STORES; do
        before="$(pulls "connected-$store")"
        diag "connected-$store" --client container --container-network host --allow-pull
        [ "$status" -eq 0 ] || { echo "$store: $output"; return 1; }
        [ "$(row container status)" = hybrid_observed ]
        [ "$(row container client.pulled)" = True ]
        kind=config
        [ "$store" = classic ] || kind=index
        [ "$(row container client.identity_kind)" = "$kind" ]
        [[ "$(row container client.repo_digests)" == *"python@$PROBE_INDEX"* ]]
        # The only pull asked for the approved index by digest (the daemon logs it URL-encoded).
        [ "$(pulls "connected-$store")" = $((before + 1)) ]
        docker logs "connected-$store-$CRYPTO_RUN_ID" 2>&1 | grep 'request-url="/v[0-9.]*/images/create' | tail -n 1 \
            | grep -q "fromImage=docker.io%2Flibrary%2Fpython.*tag=sha256%3A${PROBE_INDEX#sha256:}"
        [ "$(probe_containers "connected-$store")" = 0 ]
    done
}

@test "--allow-pull on an offline daemon is a bounded partial result, not a different client" {
    # The archive loaded by the earlier test is removed, so only a pull could supply the image.
    crypto_in_dind offline-classic rmi -f sha256:d497f3e5689c500c07dd6c13dee73cd21ed4da604e09ecd99059843c09ab8cd6 >/dev/null
    diag offline-classic --client container --container-network host --allow-pull --timeout 20
    [ "$status" -eq 1 ]
    [ "$(row container error)" = probe_image_pull_failed ]
    [ "$(row container client.pulled)" = False ]
    [ "$(probe_containers offline-classic)" = 0 ]
}

# silent <dind> <image id>: a listener inside that daemon that accepts and never answers, on port 8447.
silent() {
    crypto_in_dind "$1" run -d --pull=never --platform linux/amd64 -p 8447:8447 "$2" \
        python3 -c 'import socket,time; s=socket.socket(); s.bind(("0.0.0.0",8447)); s.listen(); c=s.accept(); time.sleep(600)' >/dev/null
}

@test "a probe that times out is stopped and its container removed, keeping the other observations" {
    # Classic: the image pulled by the --allow-pull test. Containerd: the archive loaded offline.
    silent connected-classic sha256:d497f3e5689c500c07dd6c13dee73cd21ed4da604e09ecd99059843c09ab8cd6
    silent offline-containerd sha256:4a68d3169325c47e1bafbb86425220f03fbdff6f079a419e8d39407183288217
    local name
    for name in connected-classic offline-containerd; do
        run crypto_run --rm --user 65532:65532 --read-only --tmpfs /tmp --network "$CRYPTO_NET" \
            -e HOME=/tmp -e "DOCKER_HOST=tcp://$name:2375" \
            -v "$CRYPTO_WORK/bin/docker:/usr/local/bin/docker:ro" -v "$REPO:/src:ro" -v "$CRYPTO_PKI/ca.crt:/ca/ca.crt:ro" \
            "$(crypto_image classical-client)" python3 -I /src/scripts/security/crypto_diagnostics.py \
            --tls-target "$name:8447" --tls-target "$name:8443" --verify-name probe.test --ca-file /ca/ca.crt \
            --client container --container-network host --timeout 5
        [ "$status" -eq 1 ] || { echo "$name: $output"; return 1; }
        printf '%s' "$output" | python3 -c 'import json,sys
rows={o["target"]["port"]: o for o in json.load(sys.stdin)["observations"]}
assert rows[8447]["error"] == "timeout", rows[8447]
assert rows[8443]["status"] == "hybrid_observed", rows[8443]
assert "cleanup" not in rows[8447], rows[8447]'
        [ "$(probe_containers "$name")" = 0 ]
    done
}

@test "an interrupted collector removes its running probe container and reports no partial result" {
    local collector
    collector="diag-interrupt-$CRYPTO_RUN_ID"
    crypto_run -d --name "$collector" --user 65532:65532 --read-only --tmpfs /tmp --network "$CRYPTO_NET" \
        -e HOME=/tmp -e "DOCKER_HOST=tcp://offline-containerd:2375" \
        -v "$CRYPTO_WORK/bin/docker:/usr/local/bin/docker:ro" -v "$REPO:/src:ro" -v "$CRYPTO_PKI/ca.crt:/ca/ca.crt:ro" \
        "$(crypto_image classical-client)" python3 -I /src/scripts/security/crypto_diagnostics.py \
        --tls-target offline-containerd:8447 --verify-name probe.test --ca-file /ca/ca.crt \
        --client container --container-network host --timeout 60 >/dev/null
    local tries=0
    until [ "$(probe_containers offline-containerd)" = 1 ]; do
        tries=$((tries + 1)); [ "$tries" -lt 60 ] || { echo "the probe container never started"; return 1; }
        sleep 1
    done
    docker kill --signal TERM "$collector" >/dev/null
    run docker wait "$collector"
    [ "$output" = 3 ]
    run docker logs "$collector"
    [[ "$output" == *interrupted* ]]
    [[ "$output" != *'"observations"'* ]]
    [ "$(probe_containers offline-containerd)" = 0 ]
    docker rm -f "$collector" >/dev/null
}

@test "a caller's verified-TLS Docker settings are kept: a plaintext daemon is refused, not silently used" {
    mkdir -p "$CRYPTO_WORK/client-certs"
    run crypto_run --rm --user 65532:65532 --read-only --tmpfs /tmp --network "$CRYPTO_NET" \
        -e HOME=/tmp -e "DOCKER_HOST=tcp://offline-classic:2375" -e DOCKER_TLS_VERIFY=1 -e DOCKER_CERT_PATH=/certs \
        -v "$CRYPTO_WORK/client-certs:/certs:ro" \
        -v "$CRYPTO_WORK/bin/docker:/usr/local/bin/docker:ro" -v "$REPO:/src:ro" \
        "$(crypto_image classical-client)" python3 -I /src/scripts/security/crypto_diagnostics.py
    [ "$status" -eq 1 ]
    printf '%s' "$output" | python3 -c 'import json,sys
d=json.load(sys.stdin)
assert d["docker"]["engine"] is None, d["docker"]
assert "docker_unavailable" in d["errors"], d["errors"]
assert d["serving_containers"] == [], d["serving_containers"]'
}
