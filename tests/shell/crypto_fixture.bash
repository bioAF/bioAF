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

# crypto_host_id: a short stable id of this host, for names that cannot carry labels (Compose projects).
crypto_host_id() { _crypto_host | python3 -I -c 'import hashlib,sys; print(hashlib.sha256(sys.stdin.read().strip().encode()).hexdigest()[:8])'; }

# crypto_owner_ended <host or host id> <pid>: true only for a run started on this host whose process has ended.
# A run from another host (a shared or remote daemon) is never treated as ended here.
crypto_owner_ended() {
    local host="$1" pid="$2"
    [ "$host" = "$(_crypto_host)" ] || [ "$host" = "$(crypto_host_id)" ] || return 1
    [[ "$pid" =~ ^[0-9]+$ ]] || return 1
    # Only "no such process" means ended. kill -0 also fails when the process exists but belongs to someone
    # else (permission denied); that, and any other uncertainty, keeps the resources.
    python3 -I -c '
import os, sys
try:
    os.kill(int(sys.argv[1]), 0)
except ProcessLookupError:
    sys.exit(0)
except OSError:
    sys.exit(1)
sys.exit(1)' "$pid"
}

# _crypto_query <kind> <filter>: ids of matching containers, networks or volumes. Fails if Docker cannot answer:
# an unanswered query is never "nothing there".
_crypto_query() {
    local kind="$1" filter="$2"
    case "$kind" in
        container) docker ps -aq --filter "$filter" ;;
        network) docker network ls -q --filter "$filter" ;;
        volume) docker volume ls -q --filter "$filter" ;;
        *) return 2 ;;
    esac
}

_crypto_remove() {
    case "$1" in
        container) docker rm -f -v "$2" >/dev/null 2>&1 ;;
        network) docker network rm "$2" >/dev/null 2>&1 ;;
        volume) docker volume rm "$2" >/dev/null 2>&1 ;;
    esac
}

_crypto_label() {
    docker "$1" inspect --format "{{ index .${2} \"$3\" }}" "$4" 2>/dev/null
}

# crypto_remove_matching <filter> <what>: remove every container, network and volume matching the filter, then
# verify none remains. Fails, naming what, if a query fails (cleanup unverified) or anything remains.
crypto_remove_matching() {
    local filter="$1" what="$2" kind ids id remaining=""
    for kind in container network volume; do
        if ! ids="$(_crypto_query "$kind" "$filter")"; then
            echo "Cleanup of $what is unverified: Docker could not list ${kind}s." >&2
            return 1
        fi
        for id in $ids; do _crypto_remove "$kind" "$id" || true; done
    done
    for kind in container network volume; do
        if ! ids="$(_crypto_query "$kind" "$filter")"; then
            echo "Cleanup of $what is unverified: Docker could not list ${kind}s." >&2
            return 1
        fi
        [ -z "$ids" ] || remaining="$remaining $kind"
    done
    if [ -n "$remaining" ]; then
        echo "Resources of $what were not removed:$remaining" >&2
        return 1
    fi
}

# crypto_remove_stale: remove owned leftovers of runs started on this host whose process has ended.
crypto_remove_stale() {
    local kind ids id host pid labels_path
    for kind in container network volume; do
        case "$kind" in
            container) labels_path="Config.Labels" ;;
            *) labels_path="Labels" ;;
        esac
        if ! ids="$(_crypto_query "$kind" "label=bioaf.test.owner=$CRYPTO_OWNER")"; then
            echo "Stale cleanup is unverified: Docker could not list ${kind}s." >&2
            return 1
        fi
        for id in $ids; do
            host="$(_crypto_label "$kind" "$labels_path" bioaf.test.host "$id")"
            pid="$(_crypto_label "$kind" "$labels_path" bioaf.test.pid "$id")"
            crypto_owner_ended "$host" "$pid" || continue
            _crypto_remove "$kind" "$id" || { echo "Could not remove stale test $kind $id." >&2; return 1; }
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

# crypto_require_images <name...>: make the named pinned images (fixtures/crypto/images/<name>.ref) present for
# linux/amd64 before any test output is captured, pulling quietly by digest only what is missing.
crypto_require_images() {
    local name ref
    for name in "$@"; do
        ref="$(crypto_image "$name")"
        docker image inspect --platform linux/amd64 "$ref" >/dev/null 2>&1 && continue
        docker pull -q --platform linux/amd64 "$ref" >/dev/null || { echo "could not pull pinned image $name" >&2; return 1; }
    done
}

# crypto_run <docker run args...>: a fresh labeled container (detached or --rm, as the caller asks). Never pulls:
# images come from crypto_require_images, so pull output can never mix into a test's captured output.
crypto_run() {
    local labels=()
    mapfile -t labels < <(crypto_labels)
    docker run "${labels[@]}" --platform linux/amd64 --pull=never "$@"
}

# crypto_deadline <seconds> <command...>: run the command, stopping it and every process it started if it
# outlives the deadline (status 124, like timeout(1), which macOS lacks). The command runs in its own process
# group (job control on just for its start) and the whole group is signalled, so no child is left holding a
# captured output open. A retry count alone never bounds a call that blocks, such as a handshake with a
# listener that accepts and never answers. A stopped crypto_run client leaves a labeled container that
# crypto_fixture_end removes and verifies.
crypto_deadline() {
    local limit="$1" pid ticks=0 monitor=+m
    shift
    case $- in *m*) monitor=-m ;; esac
    set -m
    "$@" &
    pid=$!
    set "$monitor"
    while kill -0 "$pid" 2>/dev/null; do
        if [ "$ticks" -ge $((limit * 10)) ]; then
            # The group when job control gave it one (not inside every subshell), and the process itself.
            kill -TERM -- "-$pid" 2>/dev/null
            kill -TERM "$pid" 2>/dev/null
            sleep 1
            kill -KILL -- "-$pid" 2>/dev/null
            kill -KILL "$pid" 2>/dev/null
            wait "$pid" 2>/dev/null
            return 124
        fi
        sleep 0.1
        ticks=$((ticks + 1))
    done
    wait "$pid"
}

# crypto_remove_images <filter> <what>: remove images built for a run and verify none remains.
crypto_remove_images() {
    local filter="$1" what="$2" ids id
    if ! ids="$(docker image ls -q --filter "$filter")"; then
        echo "Cleanup of $what images is unverified: Docker could not list images." >&2
        return 1
    fi
    for id in $ids; do docker image rm -f "$id" >/dev/null 2>&1 || true; done
    if ! ids="$(docker image ls -q --filter "$filter")"; then
        echo "Cleanup of $what images is unverified: Docker could not list images." >&2
        return 1
    fi
    [ -z "$ids" ] || { echo "Images of $what were not removed: $ids" >&2; return 1; }
}

# OpenSSH from Debian trixie, exactly this version, for the SSH fixture (client and server).
CRYPTO_OPENSSH_VERSION="1:10.0p1-7+deb13u4"

# crypto_build_sshd: a fresh fixture image (never cached) from the pinned probe base with Debian's OpenSSH at
# CRYPTO_OPENSSH_VERSION and an unlocked account "probe". Labeled with this run, so the run's end removes it.
# Prints the image reference.
crypto_build_sshd() {
    local labels=() tag="bioaf-crypto-sshd:$CRYPTO_RUN_ID"
    mapfile -t labels < <(crypto_labels)
    docker build -q --no-cache --platform linux/amd64 "${labels[@]}" -t "$tag" - >/dev/null <<EOF || return 1
FROM $(crypto_image tls-probe-client)
RUN apt-get -o Acquire::Retries=5 update -qq \
    && apt-get install -y -qq --no-install-recommends openssh-server=$CRYPTO_OPENSSH_VERSION openssh-client=$CRYPTO_OPENSSH_VERSION \
    && rm -rf /var/lib/apt/lists/* \
    && useradd -m probe && usermod -p '*' probe && mkdir -p /run/sshd
EOF
    echo "$tag"
}

# crypto_build_git_server: a fresh image (never cached) from the SSH fixture image with Debian's git and an account
# "git", for Git over SSH. Prints the image reference.
crypto_build_git_server() {
    local base labels=() tag="bioaf-crypto-git:$CRYPTO_RUN_ID"
    base="$(crypto_build_sshd)" || return 1
    mapfile -t labels < <(crypto_labels)
    docker build -q --no-cache --platform linux/amd64 "${labels[@]}" -t "$tag" - >/dev/null <<EOF || return 1
FROM $base
RUN apt-get update -qq && apt-get install -y -qq --no-install-recommends git && rm -rf /var/lib/apt/lists/* \
    && useradd -m git && usermod -p '*' git
EOF
    echo "$tag"
}

# crypto_build_backend <repo>: the backend serving image (docker/Dockerfile.backend, default target) built from the
# checkout for linux/amd64, as a release builds it. Layers may come from Docker's build cache (same locked inputs);
# the tag and labels are this run's, so the run's end removes it. Prints the image reference.
# With CRYPTO_BACKEND_IMAGE set (dec-sec step 05), that exact image is used instead and nothing is built: it must be an
# immutable repository@sha256:<digest> reference, present locally or pullable. It is not this run's, so the run's end
# leaves it alone. A tag-only or unavailable reference fails; there is no fallback to a source build.
crypto_build_backend() {
    if [ -n "${CRYPTO_BACKEND_IMAGE:-}" ]; then
        if ! [[ "$CRYPTO_BACKEND_IMAGE" =~ ^[a-z0-9][a-z0-9./_-]*@sha256:[0-9a-f]{64}$ ]]; then
            echo "CRYPTO_BACKEND_IMAGE must be a repository@sha256:<digest> reference: $CRYPTO_BACKEND_IMAGE" >&2
            return 1
        fi
        docker image inspect "$CRYPTO_BACKEND_IMAGE" >/dev/null 2>&1 ||
            docker pull -q --platform linux/amd64 "$CRYPTO_BACKEND_IMAGE" >/dev/null || {
            echo "The injected backend image is not available: $CRYPTO_BACKEND_IMAGE" >&2
            return 1
        }
        echo "$CRYPTO_BACKEND_IMAGE"
        return 0
    fi
    local repo="$1" labels=() tag="bioaf-crypto-backend:$CRYPTO_RUN_ID"
    mapfile -t labels < <(crypto_labels)
    docker build -q --platform linux/amd64 "${labels[@]}" --target serving -f "$repo/docker/Dockerfile.backend" \
        -t "$tag" "$repo/backend" >/dev/null || return 1
    echo "$tag"
}

# crypto_build_ubuntu_node <ubuntu-22.04|ubuntu-26.04>: a fresh image (never cached) from the pinned Ubuntu base with
# the distribution's openssh-server and git, as the Work Node Packer templates install them. A stand-in for the
# Work Node image's SSH server, not the cloud image itself. Prints the image reference.
crypto_build_ubuntu_node() {
    local base="$1" labels=() tag="bioaf-crypto-node-$1:$CRYPTO_RUN_ID"
    mapfile -t labels < <(crypto_labels)
    docker build -q --no-cache --platform linux/amd64 "${labels[@]}" -t "$tag" - >/dev/null <<EOF || return 1
FROM $(crypto_image "$base")
RUN apt-get -o Acquire::Retries=5 update -qq \
    && DEBIAN_FRONTEND=noninteractive apt-get -o Acquire::Retries=5 install -y -qq --no-install-recommends openssh-server git \
    && rm -rf /var/lib/apt/lists/* && mkdir -p /run/sshd
EOF
    echo "$tag"
}

# crypto_remove_image_ref <reference>: remove one image a run pulled and prove it is gone. Absence counts only when
# Docker says the image does not exist; any other inspection failure leaves the cleanup unverified and fails.
crypto_remove_image_ref() {
    local ref="$1" err
    docker image rm "$ref" >/dev/null 2>&1 || true
    if err="$(docker image inspect --format '{{.Id}}' "$ref" 2>&1 >/dev/null)"; then
        echo "Image $ref was not removed." >&2
        return 1
    fi
    case "$err" in
        *"No such image"* | *"no such image"*) return 0 ;;
    esac
    echo "Cleanup of image $ref is unverified: Docker could not inspect it." >&2
    return 1
}

crypto_fixture_end() {
    local status=0
    [ -n "${CRYPTO_RUN_ID:-}" ] || return 0
    crypto_remove_matching "label=bioaf.test.run=$CRYPTO_RUN_ID" "test run $CRYPTO_RUN_ID" || status=1
    crypto_remove_images "label=bioaf.test.run=$CRYPTO_RUN_ID" "test run $CRYPTO_RUN_ID" || status=1
    [ -z "${CRYPTO_WORK:-}" ] || rm -rf "$CRYPTO_WORK" || status=1
    return "$status"
}

# --- delivery runs (tests/integration/crypto_diagnostics_delivery.sh) -------------------------------------
# A release's Compose resources cannot carry these labels (its own updater recreates them), so a delivery run's
# owner is in its Compose project name: decsec01d-<host id>-<pid>-<random>, with candidate version
# 9999.<random>.<pid> and the matching git and image tags.
CRYPTO_DELIVERY_REPOS="bioaf-backend bioaf-backend-init bioaf-frontend"

crypto_delivery_project() { echo "decsec01d-$(crypto_host_id)-$1-$2"; }

# crypto_remove_delivery_run <repo> <project> <version>: remove one delivery run's Compose resources, candidate
# image tags and git tag, and verify all are gone.
crypto_remove_delivery_run() {
    local repo_dir="$1" project="$2" version="$3" status=0 image remaining=""
    crypto_remove_matching "label=com.docker.compose.project=$project" "delivery run $project" || status=1
    for image in $CRYPTO_DELIVERY_REPOS; do
        docker image rm "ghcr.io/bioaf/$image:v$version" >/dev/null 2>&1 || true
        if docker image inspect "ghcr.io/bioaf/$image:v$version" >/dev/null 2>&1; then
            remaining="$remaining $image:v$version"
        elif ! docker image ls -q >/dev/null 2>&1; then
            remaining="$remaining images-unverified"
        fi
    done
    git -C "$repo_dir" tag -d "v$version" >/dev/null 2>&1 || true
    ! git -C "$repo_dir" rev-parse -q --verify "refs/tags/v$version" >/dev/null || remaining="$remaining git-tag"
    if [ -n "$remaining" ]; then
        echo "Delivery run $project left:$remaining" >&2
        status=1
    fi
    return "$status"
}

# crypto_remove_stale_delivery_runs [repo]: remove delivery runs started on this host whose process has ended.
crypto_remove_stale_delivery_runs() {
    local repo_dir="${1:-.}" listing projects project rest host pid rand status=0
    if ! listing="$(docker ps -a --format '{{.Label "com.docker.compose.project"}}' && docker volume ls --format '{{.Label "com.docker.compose.project"}}')"; then
        echo "Stale delivery cleanup is unverified: Docker could not list resources." >&2
        return 1
    fi
    projects="$(printf '%s\n' "$listing" | grep -E '^decsec01d-[0-9a-f]{8}-[0-9]+-[0-9]+$' | sort -u || true)"
    for project in $projects; do
        rest="${project#decsec01d-}"; host="${rest%%-*}"; rest="${rest#*-}"; pid="${rest%%-*}"; rand="${rest#*-}"
        crypto_owner_ended "$host" "$pid" || continue
        crypto_remove_delivery_run "$repo_dir" "$project" "9999.$rand.$pid" || status=1
    done
    return "$status"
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
