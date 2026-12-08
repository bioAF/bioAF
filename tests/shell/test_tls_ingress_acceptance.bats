#!/usr/bin/env bats
# Hybrid TLS acceptance for bioAF's two ingress listeners (dec-sec step 02): the application origin (443) and the
# notebook origin (8443). nginx runs exactly as docker/docker-compose.yml runs it: the pinned image, its own
# entrypoint rendering docker/nginx.conf as the template, the same environment filter, capabilities and mounts.
# Only the certificate (a throwaway test CA), the ACME webroot and update gate directories, and the upstreams (one
# stub standing in for frontend, backend and notebook-gateway) belong to the fixture.
#
# Each handshake is real, from the pinned probe client (OpenSSL 3.5.9) or the Python 3.10 / OpenSSL 3.0 client.
# What is asserted is what was negotiated: the group, whether the server asked for a different key share, the
# protocol, and whether the peer verified. Group preference is proved with a client that lists the classical
# group first and sends only a classical key share. Requires Docker and Docker Compose; every resource is created
# for this run and removed afterwards.

load crypto_fixture

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"
EDGE_TOKEN="fixture-edge-token"
LISTENERS="443 8443"

# compose_nginx_args <certs dir> <acme dir> <gate dir>: docker run arguments for the nginx service as Compose
# renders it, one per line, ending with the image. Mount sources outside the repository are the fixture's.
compose_nginx_args() {
    SSL_CERT_DIR="$1" LETSENCRYPT_WEBROOT="$2" BIOAF_EDGE_TOKEN="$EDGE_TOKEN" \
        docker compose -f "$REPO/docker/docker-compose.yml" config --format json |
        python3 -I -c '
import json, sys
gate = sys.argv[1]
svc = json.load(sys.stdin)["services"]["nginx"]
args = []
for opt in svc.get("security_opt", []):
    args += ["--security-opt", opt]
for cap in svc.get("cap_drop", []):
    args += ["--cap-drop", cap]
for cap in svc.get("cap_add", []):
    args += ["--cap-add", cap]
for key, value in sorted(svc.get("environment", {}).items()):
    args += ["-e", f"{key}={value}"]
for vol in svc["volumes"]:
    source = gate if vol["target"] == "/etc/nginx/update-gate" else vol["source"]
    args += ["-v", source + ":" + vol["target"] + (":ro" if vol.get("read_only") else "")]
args.append(svc["image"])
print("\n".join(args))' "$3"
}

# start_ingress <alias> <certificate pair dir>: production nginx serving that pair, reachable as <alias>.
start_ingress() {
    local alias="$1" pair="$2" certs="$CRYPTO_WORK/certs-$1" args=()
    mkdir -p "$certs" "$CRYPTO_WORK/acme" "$CRYPTO_WORK/gate"
    cp "$pair.crt" "$certs/tls.crt"
    cp "$pair.key" "$certs/tls.key"
    mapfile -t args < <(compose_nginx_args "$certs" "$CRYPTO_WORK/acme" "$CRYPTO_WORK/gate")
    [ "${#args[@]}" -gt 1 ] || { echo "could not render the nginx service from docker-compose.yml" >&2; return 1; }
    crypto_run -d --network "$CRYPTO_NET" --network-alias "$alias" "${args[@]}" > "$CRYPTO_WORK/id-$alias"
}

# Deadlines. s_client is stopped inside its container after ATTEMPT_SECONDS; the docker client around it after
# CLIENT_SECONDS, in case Docker itself stalls. A listener gets READY_SECONDS in all to complete a handshake.
ATTEMPT_SECONDS=10
CLIENT_SECONDS=20
READY_SECONDS=60

# wait_listener <alias> <port> [seconds]: until that listener completes a handshake, failing after the deadline.
wait_listener() {
    local deadline=$((SECONDS + ${3:-$READY_SECONDS}))
    until crypto_deadline "$CLIENT_SECONDS" crypto_run --rm --network "$CRYPTO_NET" "$(crypto_image tls-probe-client)" \
        sh -c "timeout $ATTEMPT_SECONDS openssl s_client -connect $1:$2 </dev/null >/dev/null 2>&1"; do
        [ "$SECONDS" -lt "$deadline" ] || {
            echo "nginx fixture $1:$2 did not complete a handshake within ${3:-$READY_SECONDS} s" >&2
            return 1
        }
        sleep 1
    done
}

setup_file() {
    crypto_fixture_begin
    crypto_require_images tls-probe-client classical-client
    local image
    image="$(SSL_CERT_DIR=/x LETSENCRYPT_WEBROOT=/x docker compose -f "$REPO/docker/docker-compose.yml" config --format json |
        python3 -I -c 'import json,sys; print(json.load(sys.stdin)["services"]["nginx"]["image"])')"
    docker image inspect --platform linux/amd64 "$image" >/dev/null 2>&1 ||
        docker pull -q --platform linux/amd64 "$image" >/dev/null || { echo "could not pull $image" >&2; return 1; }
    local pki="$CRYPTO_WORK/pki"
    mkdir -p "$pki"
    crypto_pki "$pki"
    CRYPTO_NET="$(crypto_network ingress)"
    CRYPTO_PKI="$pki"
    export CRYPTO_NET CRYPTO_PKI
    # One stub for all three upstreams: it names the upstream by the port it was reached on and reports whether
    # the request carried the fixture's edge token.
    crypto_run -d --network "$CRYPTO_NET" --network-alias frontend --network-alias backend \
        --network-alias notebook-gateway "$(crypto_image tls-probe-client)" python3 -I -c '
import http.server, sys, threading
NAMES = {3000: "frontend", 8000: "backend", 8001: "notebook-gateway"}
def handler(name):
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            token = self.headers.get("X-Bioaf-Edge-Token")
            body = f"{name} edge={token}".encode()
            self.send_response(200); self.send_header("Content-Length", str(len(body))); self.end_headers()
            self.wfile.write(body)
        def log_message(self, *a): pass
    return H
servers = [http.server.ThreadingHTTPServer(("0.0.0.0", p), handler(n)) for p, n in NAMES.items()]
for s in servers[1:]: threading.Thread(target=s.serve_forever, daemon=True).start()
servers[0].serve_forever()' >/dev/null
    # Accepts TCP and never answers: a listener that hangs mid-handshake.
    crypto_run -d --network "$CRYPTO_NET" --network-alias silent.test "$(crypto_image tls-probe-client)" \
        python3 -I -c 'import socket,time; s=socket.socket(); s.bind(("0.0.0.0",8447)); s.listen(8); c=[]
while True: c.append(s.accept())' >/dev/null
    start_ingress probe.test "$pki/srv"
    start_ingress expired.test "$pki/expired"
    for port in $LISTENERS; do
        wait_listener probe.test "$port"
        wait_listener expired.test "$port"
    done
}

teardown_file() {
    crypto_fixture_end
}

# handshake <port> <s_client args...>: one verified handshake from the probe client to probe.test:<port>.
# Sets $facts (key-share facts, tests/shell/fixtures/crypto/tls_trace.py) and $label (the collector's
# classification of the same output). Fails if the handshake does not finish within its deadline.
handshake() { handshake_to probe.test "$@"; }

handshake_to() {
    local host="$1" port="$2" out="$CRYPTO_WORK/handshake.out" rc
    shift 2
    crypto_deadline "$CLIENT_SECONDS" crypto_run --rm --network "$CRYPTO_NET" -v "$CRYPTO_PKI/ca.crt:/ca/ca.crt:ro" \
        "$(crypto_image tls-probe-client)" sh -c 'limit="$0" target="$1:$2"; shift 2
            timeout "$limit" openssl s_client -connect "$target" -verify_return_error \
            -verify_hostname probe.test -CAfile /ca/ca.crt -trace "$@" </dev/null 2>&1' \
        "$ATTEMPT_SECONDS" "$host" "$port" "$@" > "$out"
    rc=$?
    facts="$(python3 -I "$REPO/tests/shell/fixtures/crypto/tls_trace.py" < "$out")" || return 1
    label="$(python3 -I -c '
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("cd", sys.argv[1])
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
print(json.dumps(mod.observe_tls(open(sys.argv[2], encoding="utf-8").read(), int(sys.argv[3]))))' \
        "$REPO/scripts/security/crypto_diagnostics.py" "$out" "$rc")"
}

fact() { printf '%s' "$facts" | python3 -c 'import json,sys; v=json.load(sys.stdin)[sys.argv[1]]; print(",".join(v) if isinstance(v,list) else v)' "$1"; }
labeled() { printf '%s' "$label" | python3 -c 'import json,sys; print(json.load(sys.stdin)[sys.argv[1]])' "$1"; }

# diag <client image> [--netns <alias>] <collector args...>: the collector from this checkout in that pinned client,
# on the fixture network or (--netns) inside that nginx's own network namespace, to reach it by IP address.
diag() {
    local image="$1" network="$CRYPTO_NET"
    shift
    if [ "$1" = --netns ]; then network="container:$(cat "$CRYPTO_WORK/id-$2")"; shift 2; fi
    # The collector bounds each probe itself (default 10 s); this bounds the whole run.
    run crypto_deadline 60 crypto_run --rm --user 65532:65532 --read-only --network "$network" \
        -v "$REPO:/src:ro" -v "$CRYPTO_PKI/ca.crt:/ca/ca.crt:ro" \
        "$(crypto_image "$image")" python3 -I /src/scripts/security/crypto_diagnostics.py "$@"
}

obs() { printf '%s' "$output" | python3 -c 'import json,sys
d=json.load(sys.stdin)
v=[o for o in d["observations"] if o["target"]["port"]==int(sys.argv[1])][0]
for k in sys.argv[2].split("."): v=v[k]
print(v)' "$1" "$2"; }

# fetch <url> [header]: status and body of one verified request from the probe client.
fetch() {
    run crypto_deadline "$CLIENT_SECONDS" crypto_run --rm --network "$CRYPTO_NET" -v "$CRYPTO_PKI/ca.crt:/ca/ca.crt:ro" \
        "$(crypto_image tls-probe-client)" python3 -I -c '
import ssl, sys, urllib.error, urllib.request
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a): return None
ctx = ssl.create_default_context(cafile="/ca/ca.crt")
opener = urllib.request.build_opener(NoRedirect, urllib.request.HTTPSHandler(context=ctx))
req = urllib.request.Request(sys.argv[1], headers=dict([sys.argv[2].split(": ", 1)]) if len(sys.argv) > 2 else {})
try:
    r = opener.open(req, timeout=10)
    print(r.status, r.read().decode())
except urllib.error.HTTPError as e:
    print(e.code, e.headers.get("Location", ""))' "$@"
}

@test "a hybrid-first client negotiates X25519MLKEM768 directly on both listeners" {
    for port in $LISTENERS; do
        handshake "$port" -groups X25519MLKEM768:X25519
        [ "$(labeled status)" = hybrid_observed ] || { echo "port $port: $label"; false; }
        [ "$(labeled trust)" = verified ]
        [ "$(fact protocol)" = TLSv1.3 ]
        [ "$(fact final_group)" = X25519MLKEM768 ]
        [ "$(fact hello_retry)" = False ]
    done
}

@test "a hybrid-only client negotiates X25519MLKEM768 on both listeners" {
    for port in $LISTENERS; do
        handshake "$port" -groups X25519MLKEM768
        [ "$(labeled status)" = hybrid_observed ] || { echo "port $port: $label"; false; }
        [ "$(fact final_group)" = X25519MLKEM768 ]
    done
}

@test "the server prefers the hybrid group: a classical-first client with a classical share is retried to X25519MLKEM768" {
    for port in $LISTENERS; do
        handshake "$port" -groups X25519:X25519MLKEM768
        # The offer really led with the classical group and carried only a classical key share...
        [ "$(fact offered_groups)" = X25519,X25519MLKEM768 ] || { echo "port $port: $facts"; false; }
        [ "$(fact initial_key_shares)" = X25519 ]
        # ...and the server asked for the hybrid share instead of accepting it.
        [ "$(fact hello_retry)" = True ] || { echo "port $port accepted the classical share: $facts"; false; }
        [ "$(fact retry_group)" = X25519MLKEM768 ]
        [ "$(fact final_group)" = X25519MLKEM768 ]
        [ "$(labeled status)" = hybrid_observed ]
        [ "$(labeled trust)" = verified ]
    done
}

@test "a classical-only TLS 1.3 client keeps access and is labeled classical on both listeners" {
    for port in $LISTENERS; do
        handshake "$port" -groups X25519
        [ "$(labeled status)" = classical_observed ] || { echo "port $port: $label"; false; }
        [ "$(labeled trust)" = verified ]
        [ "$(fact protocol)" = TLSv1.3 ]
        [ "$(fact final_group)" = X25519 ]
    done
}

@test "a TLS 1.2 client keeps access over ECDHE and is labeled classical on both listeners" {
    for port in $LISTENERS; do
        handshake "$port" -tls1_2
        [ "$(labeled status)" = classical_observed ] || { echo "port $port: $label"; false; }
        [ "$(labeled protocol)" = TLSv1.2 ]
        [ "$(labeled trust)" = verified ]
        [[ "$(labeled cipher)" == ECDHE-* ]]
    done
}

@test "the collector observes hybrid with the probe client and classical with the OpenSSL 3.0 client on both listeners" {
    diag tls-probe-client --tls-target probe.test:443 --tls-target probe.test:8443 --client host --ca-file /ca/ca.crt
    [ "$status" -eq 0 ]
    for port in $LISTENERS; do
        [ "$(obs "$port" status)" = hybrid_observed ]
        [ "$(obs "$port" peer_leaf_sha256)" = "$(cat "$CRYPTO_PKI/srv.sha256")" ]
    done
    diag classical-client --tls-target probe.test:443 --tls-target probe.test:8443 --client host --ca-file /ca/ca.crt
    [ "$status" -eq 0 ]
    for port in $LISTENERS; do
        [ "$(obs "$port" status)" = classical_observed ]
        [ "$(obs "$port" trust)" = verified ]
    done
}

@test "an IP address installation is verified against the certificate's IP name on both listeners" {
    diag tls-probe-client --netns probe.test --tls-target 127.0.0.1:443 --tls-target 127.0.0.1:8443 --client host \
        --ca-file /ca/ca.crt
    [ "$status" -eq 0 ]
    for port in $LISTENERS; do
        [ "$(obs "$port" status)" = hybrid_observed ]
        [ "$(obs "$port" target.verify_kind)" = ip ]
    done
}

@test "a wrong name, an unknown CA and an expired certificate fail verification on both listeners" {
    diag tls-probe-client --tls-target probe.test:443 --tls-target probe.test:8443 --client host --ca-file /ca/ca.crt \
        --verify-name other.test
    [ "$status" -eq 1 ]
    for port in $LISTENERS; do
        [ "$(obs "$port" trust)" = failed ]
        [ "$(obs "$port" negotiated_group)" = None ]
    done
    diag tls-probe-client --tls-target probe.test:443 --tls-target probe.test:8443 --client host
    [ "$status" -eq 1 ]
    for port in $LISTENERS; do [ "$(obs "$port" trust)" = failed ]; done
    diag tls-probe-client --tls-target expired.test:443 --tls-target expired.test:8443 --client host \
        --ca-file /ca/ca.crt --verify-name probe.test
    [ "$status" -eq 1 ]
    for port in $LISTENERS; do [ "$(obs "$port" trust_error)" = "certificate has expired" ]; done
}

@test "each origin reaches only its own upstream, and the edge token is nginx's, not the client's" {
    fetch https://probe.test/
    [ "$output" = "200 frontend edge=None" ]
    fetch https://probe.test/api/v1/anything "X-Bioaf-Edge-Token: forged"
    [ "$output" = "200 backend edge=$EDGE_TOKEN" ]
    fetch https://probe.test:8443/api/v1/anything
    [ "$output" = "200 notebook-gateway edge=None" ]
    fetch http://probe.test/projects
    [ "$output" = "301 https://probe.test/projects" ]
}

running() { docker ps -q --filter "label=bioaf.test.run=$CRYPTO_RUN_ID" | sort; }

@test "a listener that accepts but never completes TLS fails within its deadline and leaves no client behind" {
    local before start
    before="$(running)"
    start=$SECONDS
    run handshake_to silent.test 8447 -groups X25519MLKEM768
    [ "$status" -ne 0 ]
    [ $((SECONDS - start)) -le $((CLIENT_SECONDS + 5)) ]
    start=$SECONDS
    run wait_listener silent.test 8447 12
    [ "$status" -ne 0 ]
    [[ "$output" == *"silent.test:8447 did not complete a handshake within 12 s"* ]]
    [ $((SECONDS - start)) -le $((12 + CLIENT_SECONDS + 5)) ]
    [ "$(running)" = "$before" ]
}
