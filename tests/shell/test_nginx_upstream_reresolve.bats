#!/usr/bin/env bats
# The shipped nginx ingress (docker/nginx.conf) must follow an application container that is recreated
# with a new address while nginx keeps running, as ./bioaf update does: nginx is not restarted after the
# frontend, backend and notebook gateway are replaced. A name resolved only once at start keeps the old
# address and every page returns 502 (or reaches whichever container now holds that address).
#
# Uses the digest-pinned nginx and Python images already recorded in docker/image-inputs.json. Docker is
# required. Everything created carries this run's label and is removed in teardown.

REPO_ROOT="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
IMAGES="$BATS_TEST_DIRNAME/fixtures/crypto/images"

setup() {
    docker info >/dev/null 2>&1 || { echo "Docker is required for these tests." >&2; return 1; }
    NGINX_IMAGE="$(tr -d '[:space:]' < "$IMAGES/tls-peer.ref")"
    STUB_IMAGE="$(tr -d '[:space:]' < "$IMAGES/tls-probe-client.ref")"
    RUN="bioaf-nginx-reresolve-$$-$RANDOM"
    LABEL="bioaf.test.run=$RUN"
    WORK="$(mktemp -d)"
    docker image inspect "$NGINX_IMAGE" >/dev/null 2>&1 || docker pull -q "$NGINX_IMAGE" >/dev/null
    docker image inspect "$STUB_IMAGE" >/dev/null 2>&1 || docker pull -q "$STUB_IMAGE" >/dev/null
    docker network create --label "$LABEL" "$RUN" >/dev/null
}

teardown() {
    local ids
    ids="$(docker ps -aq --filter "label=$LABEL")"
    [ -z "$ids" ] || docker rm -f -v $ids >/dev/null
    docker network rm "$RUN" >/dev/null 2>&1 || true
    rm -rf "$WORK"
    [ -z "$(docker ps -aq --filter "label=$LABEL")" ]
    [ -z "$(docker network ls -q --filter "label=$LABEL")" ]
}

# stub <name> <body>: an application stand-in answering every upstream name with <body> at /who.
stub() {
    docker run -d --pull=never --label "$LABEL" --name "$RUN-$1" --network "$RUN" \
        --network-alias frontend --network-alias backend --network-alias notebook-gateway \
        "$STUB_IMAGE" sh -c "mkdir -p /srv && echo $2 > /srv/who && cd /srv && exec python -m http.server 3000" \
        >/dev/null
}

start_nginx() {
    mkdir -p "$WORK/certs" "$WORK/update-gate"
    openssl req -x509 -newkey rsa:2048 -nodes -days 1 -subj /CN=localhost \
        -keyout "$WORK/certs/tls.key" -out "$WORK/certs/tls.crt" >/dev/null 2>&1
    chmod 0644 "$WORK/certs/tls.key"
    # Rendered at start exactly as docker/docker-compose.yml does.
    docker run -d --pull=never --label "$LABEL" --name "$RUN-nginx" --network "$RUN" -p 127.0.0.1::443 \
        -e NGINX_ENVSUBST_FILTER='^BIOAF_' -e BIOAF_EDGE_TOKEN=test-edge-token \
        -v "$REPO_ROOT/docker/nginx.conf:/etc/nginx/templates/default.conf.template:ro" \
        -v "$WORK/update-gate:/etc/nginx/update-gate:ro" -v "$WORK/certs:/etc/nginx/certs:ro" \
        "$NGINX_IMAGE" >/dev/null
    INGRESS="https://$(docker port "$RUN-nginx" 443/tcp | head -n 1)"
}

who() { curl -sk --max-time 5 "$INGRESS/who" 2>/dev/null || true; }

# await <body> <seconds>: true once nginx serves <body> at /who.
await() {
    local i
    for ((i = 0; i < $2; i++)); do
        [ "$(who)" = "$1" ] && return 0
        sleep 1
    done
    echo "nginx served '$(who)' at /who, expected '$1'" >&2
    docker logs --tail 10 "$RUN-nginx" 2>&1 | sed 's/^/nginx: /' >&2
    return 1
}

@test "nginx reaches a frontend recreated with a new address without being restarted" {
    stub first first
    start_nginx
    await first 30

    # The replacement exists before the original is removed, so its address is certainly different.
    stub second second
    docker rm -f -v "$RUN-first" >/dev/null
    old_nginx="$(docker inspect -f '{{.State.StartedAt}}' "$RUN-nginx")"

    await second 30
    [ "$(docker inspect -f '{{.State.StartedAt}}' "$RUN-nginx")" = "$old_nginx" ]
}

@test "nginx starts while an application container is not running yet" {
    start_nginx
    sleep 2
    [ "$(docker inspect -f '{{.State.Running}}' "$RUN-nginx")" = true ]
    stub late late
    await late 30
}
