# shellcheck shell=bash disable=SC2016  # the PKI script runs inside the client container, not here
# Disposable Docker fixtures for the cryptography diagnostics tests (dec-sec step 01).
#
# Every run starts fresh and cleans up after itself:
#   - crypto_fixture_begin removes leftovers of earlier runs of these tests that are no longer running (owned
#     resources carry bioaf.test.owner=dec-sec-01 plus the run's id, host and process), then gives this run a
#     new id. A leftover whose owner is still alive is another active run and is left alone.
#   - every container, network and volume is created through crypto_* helpers with this run's labels.
#   - crypto_fixture_end removes everything labeled with this run's id and fails if anything remains.
# Images are the digest-pinned references in tests/shell/fixtures/crypto/images/*.ref (recorded in
# docker/image-inputs.json); they are verified by digest, never trusted by tag. Docker is required: a missing
# daemon fails the tests rather than skipping them.

CRYPTO_OWNER="dec-sec-01"
CRYPTO_IMAGES_DIR="${BATS_TEST_DIRNAME:-.}/fixtures/crypto/images"

crypto_image() { tr -d '[:space:]' < "$CRYPTO_IMAGES_DIR/$1.ref"; }

crypto_require_docker() {
    if ! docker info >/dev/null 2>&1; then
        echo "Docker is required for these tests and is not available." >&2
        return 1
    fi
}

_crypto_host() { hostname 2>/dev/null || uname -n; }

# _crypto_owned <kind> [filter]: ids of owned resources (containers, networks or volumes).
_crypto_owned() {
    local kind="$1" filter="${2:-label=bioaf.test.owner=$CRYPTO_OWNER}"
    case "$kind" in
        container) docker ps -aq --filter "$filter" ;;
        network) docker network ls -q --filter "$filter" ;;
        volume) docker volume ls -q --filter "$filter" ;;
    esac
}

_crypto_label() {
    docker "$1" inspect --format "{{ index .${2} \"$3\" }}" "$4" 2>/dev/null
}

# crypto_remove_stale: remove owned leftovers from runs on this host whose process has ended.
crypto_remove_stale() {
    local kind id host pid labels_path
    for kind in container network volume; do
        case "$kind" in
            container) labels_path="Config.Labels" ;;
            *) labels_path="Labels" ;;
        esac
        for id in $(_crypto_owned "$kind"); do
            host="$(_crypto_label "$kind" "$labels_path" bioaf.test.host "$id")"
            pid="$(_crypto_label "$kind" "$labels_path" bioaf.test.pid "$id")"
            [ "$host" = "$(_crypto_host)" ] || continue
            if [ -n "$pid" ] && kill -0 "$pid" 2>/dev/null; then
                continue
            fi
            case "$kind" in
                container) docker rm -f -v "$id" >/dev/null ;;
                network) docker network rm "$id" >/dev/null ;;
                volume) docker volume rm "$id" >/dev/null ;;
            esac || { echo "Could not remove stale test $kind $id." >&2; return 1; }
        done
    done
}

crypto_fixture_begin() {
    crypto_require_docker || return 1
    crypto_remove_stale || return 1
    CRYPTO_RUN_ID="$(date +%s)-$$-$RANDOM"
    CRYPTO_PID="${CRYPTO_PID:-$$}"
    CRYPTO_WORK="$(mktemp -d "${TMPDIR:-/tmp}/bioaf-crypto-$CRYPTO_RUN_ID.XXXXXX")"
    export CRYPTO_RUN_ID CRYPTO_PID CRYPTO_WORK
}

crypto_labels() {
    printf -- '--label\nbioaf.test.owner=%s\n--label\nbioaf.test.run=%s\n--label\nbioaf.test.host=%s\n--label\nbioaf.test.pid=%s\n' \
        "$CRYPTO_OWNER" "$CRYPTO_RUN_ID" "$(_crypto_host)" "$CRYPTO_PID"
}

# crypto_network <name>: a fresh labeled bridge network.
crypto_network() {
    local labels=()
    mapfile -t labels < <(crypto_labels)
    docker network create "${labels[@]}" "$1-$CRYPTO_RUN_ID" >/dev/null && echo "$1-$CRYPTO_RUN_ID"
}

# crypto_container <docker run args...>: a fresh labeled container (detached or --rm, as the caller asks).
crypto_run() {
    local labels=()
    mapfile -t labels < <(crypto_labels)
    docker run "${labels[@]}" --platform linux/amd64 "$@"
}

crypto_fixture_end() {
    local remaining="" kind id
    [ -n "${CRYPTO_RUN_ID:-}" ] || return 0
    for id in $(_crypto_owned container "label=bioaf.test.run=$CRYPTO_RUN_ID"); do docker rm -f -v "$id" >/dev/null 2>&1; done
    for id in $(_crypto_owned network "label=bioaf.test.run=$CRYPTO_RUN_ID"); do docker network rm "$id" >/dev/null 2>&1; done
    for id in $(_crypto_owned volume "label=bioaf.test.run=$CRYPTO_RUN_ID"); do docker volume rm "$id" >/dev/null 2>&1; done
    for kind in container network volume; do
        [ -z "$(_crypto_owned "$kind" "label=bioaf.test.run=$CRYPTO_RUN_ID")" ] || remaining="$remaining $kind"
    done
    [ -z "${CRYPTO_WORK:-}" ] || rm -rf "$CRYPTO_WORK"
    if [ -n "$remaining" ]; then
        echo "Test resources of run $CRYPTO_RUN_ID were not removed:$remaining" >&2
        return 1
    fi
}

# crypto_pki <dir>: a throwaway CA, a server certificate for probe.test and 127.0.0.1, a renewal of it under a
# new key, and an expired one, made fresh with the pinned probe client's OpenSSL. Nothing here is reused.
crypto_pki() {
    local dir="$1"
    crypto_run --rm --user "$(id -u):$(id -g)" -v "$dir:/w" -w /w --network none \
        "$(crypto_image tls-probe-client)" sh -ec '
        san="subjectAltName=DNS:probe.test,IP:127.0.0.1"
        openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout ca.key -out ca.crt -days 2 -subj "/CN=bioaf test CA" 2>/dev/null
        for leaf in srv renewed; do
            openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout $leaf.key -out $leaf.csr -subj "/CN=probe.test" 2>/dev/null
            openssl x509 -req -in $leaf.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out $leaf.crt -days 1 -extfile /dev/stdin 2>/dev/null <<EOF
$san
EOF
        done
        openssl req -newkey ec -pkeyopt ec_paramgen_curve:P-256 -nodes -keyout expired.key -out expired.csr -subj "/CN=probe.test" 2>/dev/null
        openssl x509 -req -in expired.csr -CA ca.crt -CAkey ca.key -CAcreateserial -out expired.crt \
            -not_before 20200101000000Z -not_after 20200102000000Z -extfile /dev/stdin 2>/dev/null <<EOF
$san
EOF
        for c in srv renewed expired; do openssl x509 -in $c.crt -outform DER | sha256sum | cut -d" " -f1 > $c.sha256; done
        chmod 0644 ca.crt srv.crt renewed.crt expired.crt *.key
        rm -f ca.key ca.srl *.csr'
}

# crypto_docker_cli <dir>: the pinned dind image's static linux/amd64 docker CLI, copied out of a fresh
# (never started) labeled container, for running the collector inside a pinned client container.
crypto_docker_cli() {
    local labels=() id
    mapfile -t labels < <(crypto_labels)
    local vols v status=0
    id="$(docker create "${labels[@]}" --platform linux/amd64 "$(crypto_image dind)")" || return 1
    # The image declares VOLUME /var/lib/docker, so creating it made an unlabeled anonymous volume: remove the
    # container with its volumes and prove they are gone.
    vols="$(docker inspect --format '{{range .Mounts}}{{if eq .Type "volume"}}{{.Name}} {{end}}{{end}}' "$id")"
    docker cp "$id:/usr/local/bin/docker" "$1/docker" >/dev/null && chmod 0755 "$1/docker" || status=1
    docker rm -f -v "$id" >/dev/null || status=1
    for v in $vols; do
        if docker volume inspect "$v" >/dev/null 2>&1; then
            echo "anonymous volume $v of the CLI copy container was not removed" >&2
            status=1
        fi
    done
    return "$status"
}

# crypto_dind <name> <classic|containerd> <offline|connected> <network> [extra docker run args...]: a fresh
# Docker-in-Docker daemon with an empty data root and the requested image store, reachable as
# tcp://<name>:2375 on <network>. Offline daemons send registry traffic to a closed proxy, so no pull can
# succeed; daemon debug logging records every API call, so a pull attempt is visible in `docker logs`.
crypto_dind() {
    local name="$1" store="$2" mode="$3" network="$4" conf snapshotter=false
    shift 4
    [ "$store" = containerd ] && snapshotter=true
    conf="$CRYPTO_WORK/daemon-$name.json"
    if [ "$mode" = offline ]; then
        printf '{"debug": true, "features": {"containerd-snapshotter": %s}, "proxies": {"http-proxy": "http://127.0.0.1:9", "https-proxy": "http://127.0.0.1:9"}}\n' "$snapshotter" > "$conf"
    else
        printf '{"debug": true, "features": {"containerd-snapshotter": %s}}\n' "$snapshotter" > "$conf"
    fi
    crypto_run -d --privileged --name "$name-$CRYPTO_RUN_ID" --network "$network" --network-alias "$name" \
        -e DOCKER_TLS_CERTDIR= -v "$conf:/etc/docker/daemon.json:ro" "$@" "$(crypto_image dind)" >/dev/null || return 1
    local tries=0
    until docker exec "$name-$CRYPTO_RUN_ID" docker info >/dev/null 2>&1; do
        tries=$((tries + 1)); [ "$tries" -lt 90 ] || { echo "dind $name did not start" >&2; return 1; }
        sleep 1
    done
    local actual
    actual="$(docker exec "$name-$CRYPTO_RUN_ID" docker info --format '{{json .}}' \
        | python3 -I "$BATS_TEST_DIRNAME/../../scripts/docker_runtime.py" store)"
    if [ "$actual" != "$store" ]; then
        echo "dind $name reports image store '$actual', expected '$store'" >&2
        return 1
    fi
}

# crypto_in_dind <name> <docker args...>: the docker CLI inside that daemon's container.
crypto_in_dind() {
    local name="$1"
    shift
    docker exec -i "$name-$CRYPTO_RUN_ID" docker "$@"
}
