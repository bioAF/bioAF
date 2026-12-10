#!/usr/bin/env bats
# The backend's own SSH transport, from the built linux/amd64 serving image (dec-sec step 03).
#
# The backend image is built from this checkout. Its AsyncSSH connects exactly as it reaches a Work Node (node_ssh:
# bioaf-sync, the recorded host key only) to:
#   - Debian OpenSSH 10.0p1 fixtures (the step-01 fixture image): default, curve25519-only and SNTRUP-only servers;
#   - Ubuntu 26.04 and 22.04 containers with the distribution's openssh-server that ran the product's own rendered
#     Work Node startup script (GCE and EC2 builders): launch host key, account-scoped policy, bioaf-sync account.
# Keys are generated fresh by the product (generate_node_identity). Every image, container, network and key is this
# run's and is removed afterwards. Requires Docker.

load crypto_fixture

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"

setup_file() {
    crypto_fixture_begin
    crypto_require_images tls-probe-client ubuntu-22.04 ubuntu-26.04
    local keys="$CRYPTO_WORK/ssh" backend sshd node26 node22 net
    mkdir -p "$keys"
    backend="$(crypto_build_backend "$REPO")" || { echo "backend image build failed" >&2; return 1; }
    sshd="$(crypto_build_sshd)" || return 1
    node26="$(crypto_build_ubuntu_node ubuntu-26.04)" || return 1
    node22="$(crypto_build_ubuntu_node ubuntu-22.04)" || return 1
    # The product makes the identities and renders both providers' startup scripts.
    crypto_run --rm --network none --user "$(id -u):$(id -g)" -e BIOAF_COMPUTE_MODE=local -v "$keys:/k" \
        --entrypoint python "$backend" -c '
from app.adapters.work_nodes.node_ssh import generate_node_identity
from app.adapters.work_nodes.gce import _build_startup_script
from app.adapters.work_nodes.ec2 import _build_ec2_startup_script
node, other = generate_node_identity(), generate_node_identity()
files = {
    "sync": node.sync_private_key, "sync.pub": node.sync_public_key, "host": node.host_private_key,
    "host.pub": node.host_public_key, "other_host.pub": other.host_public_key,
    "authorized_keys": node.sync_public_key,
}
spec = {
    "session_credentials": {"username": "scientist", "password_hash": "!"},
    "host_private_key": node.host_private_key, "host_public_key": node.host_public_key,
    "sync_public_key": node.sync_public_key, "ssh_policy": {"ranges": ["10.0.0.0/8"]},
}
files["startup-gce.sh"] = _build_startup_script(spec)
files["startup-ec2.sh"] = _build_ec2_startup_script(spec)
for name, text in files.items():
    with open("/k/" + name, "w") as f:
        f.write(text.strip() + "\n")
'
    printf 'Port 2222\nHostKey /etc/ssh/fixture_host\nAuthorizedKeysFile /k/authorized_keys\nPasswordAuthentication no\nKbdInteractiveAuthentication no\nUsePAM no\nStrictModes no\n' > "$keys/sshd_default"
    { cat "$keys/sshd_default"; echo "KexAlgorithms curve25519-sha256"; } > "$keys/sshd_classical"
    { cat "$keys/sshd_default"; echo "KexAlgorithms sntrup761x25519-sha512"; } > "$keys/sshd_sntrup"
    for h in default.test classical.test sntrup.test; do printf '[%s]:2222 %s\n' "$h" "$(cut -d' ' -f1,2 "$keys/host.pub")"; done > "$keys/known_hosts"
    chmod 0644 "$keys"/*
    net="$(crypto_network sshb)"
    local kind ids=()
    # sshd refuses a host key others can read, so each server copies it to a private file first.
    for kind in default classical sntrup; do
        ids+=("$(crypto_run -d --network "$net" --network-alias "$kind.test" -v "$keys:/k:ro" "$sshd" sh -c "
            install -m 600 /k/host /etc/ssh/fixture_host && useradd -m bioaf-sync && usermod -p '*' bioaf-sync &&
            exec /usr/sbin/sshd -D -e -f /k/sshd_$kind")")
    done
    # Each node runs the product's startup script once, then serves SSH as the Work Node does after boot.
    ids+=("$(crypto_run -d --network "$net" --network-alias node26.test -v "$keys:/k:ro" "$node26" \
        bash -c 'bash /k/startup-gce.sh >/dev/null 2>&1; exec /usr/sbin/sshd -D -e')")
    ids+=("$(crypto_run -d --network "$net" --network-alias node22.test -v "$keys:/k:ro" "$node22" \
        bash -c 'bash /k/startup-ec2.sh >/dev/null 2>&1; exec /usr/sbin/sshd -D -e')")
    export CRYPTO_NET="$net" CRYPTO_SSH_KEYS="$keys" CRYPTO_BACKEND="$backend" CRYPTO_SSH_IMAGE="$sshd"
    export CRYPTO_NODE26_ID="${ids[3]}" CRYPTO_NODE22_ID="${ids[4]}"
    # Readiness from inside each container (a listening sshd's pid file): network probes without authentication
    # would trip OpenSSH's per-source penalties for the tests that follow.
    local tries=0 id
    ready() {
        for id in "${ids[@]}"; do
            docker exec "$id" sh -c 'test -s /run/sshd.pid && kill -0 "$(cat /run/sshd.pid)"' 2>/dev/null || return 1
        done
    }
    until ready; do
        tries=$((tries + 1))
        if [ "$tries" -ge 60 ]; then
            echo "SSH fixtures did not start" >&2
            for c in $(docker ps -aq --filter "label=bioaf.test.run=$CRYPTO_RUN_ID"); do
                docker inspect --format '{{.Config.Image}} {{.State.Status}}' "$c" >&2
                docker logs --tail 5 "$c" >&2 2>&1
            done
            return 1
        fi
        sleep 1
    done
}

teardown_file() {
    crypto_fixture_end
}

# probe <args...>: the transport probe in the built backend image, as the image's own service identity.
probe() {
    run crypto_deadline 90 crypto_run --rm --network "$CRYPTO_NET" -v "$CRYPTO_SSH_KEYS:/k:ro" \
        --entrypoint python "$CRYPTO_BACKEND" -m app.cli.ssh_transport_probe "$@"
}

connect() {
    local target="$1" host_key="${2:-host.pub}"
    shift 2 || shift
    probe connect --target "$target" --sync-key /k/sync --host-key "/k/$host_key" "$@"
}

field() { printf '%s' "$output" | python3 -c 'import json,sys
v=json.load(sys.stdin)
for k in sys.argv[1].split("."): v=v[k]
print(json.dumps(v) if isinstance(v,(dict,list)) else v)' "$1"; }

@test "the built backend image is hybrid capable through pyca ML-KEM, with SNTRUP reported apart" {
    probe capability
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ "$(field capability.status)" = hybrid_capable ]
    [ "$(field capability.mlkem_available)" = True ]
    [ "$(field capability.sntrup_available)" = False ]
    [[ "$(field capability.crypto_library)" == OpenSSL\ * ]]
    [ "$(field capability.asyncssh)" = "$(grep -A1 '^name = "asyncssh"' "$REPO/backend/uv.lock" | sed -n 's/^version = "\(.*\)"/\1/p')" ]
    [ "$(field capability.cryptography)" = "$(grep -A1 '^name = "cryptography"' "$REPO/backend/uv.lock" | sed -n 's/^version = "\(.*\)"/\1/p')" ]
}

@test "AsyncSSH to OpenSSH 10.0 negotiates mlkem768x25519-sha256 with the pinned host key" {
    connect default.test:2222
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ "$(field observation.status)" = hybrid_observed ]
    [ "$(field observation.exchanges)" = '["mlkem768x25519-sha256"]' ]
    [ "$(field observation.trust)" = verified ]
    [ "$(field observation.authenticated)" = True ]
    [[ "$(field observation.server_version)" == SSH-2.0-OpenSSH_10.0* ]]
}

@test "a rekey against OpenSSH stays on ML-KEM" {
    connect default.test:2222 host.pub --rekey
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ "$(field observation.rekeyed)" = True ]
    [ "$(field observation.status)" = hybrid_observed ]
    printf '%s' "$output" | python3 -c 'import json,sys
e=json.load(sys.stdin)["observation"]["exchanges"]
assert len(e) >= 2 and set(e) == {"mlkem768x25519-sha256"}, e'
}

@test "an OpenSSH server limited to curve25519-sha256 is observed as classical" {
    connect classical.test:2222
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ "$(field observation.status)" = classical_observed ]
    [ "$(field observation.exchanges)" = '["curve25519-sha256"]' ]
}

@test "OpenSSH to an SNTRUP-only OpenSSH server negotiates the SNTRUP hybrid" {
    run crypto_run --rm --user probe --read-only --tmpfs /tmp:mode=1777 --network "$CRYPTO_NET" -e HOME=/tmp \
        -v "$REPO:/src:ro" -v "$CRYPTO_SSH_KEYS:/k:ro" "$CRYPTO_SSH_IMAGE" sh -c '
        umask 077; cp /k/sync /tmp/id
        exec python3 -I /src/scripts/security/crypto_diagnostics.py --ssh-target sntrup.test:2222 --ssh-user bioaf-sync \
            --ssh-identity /tmp/id --ssh-known-hosts /k/known_hosts'
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    printf '%s' "$output" | python3 -c 'import json,sys
o=[o for o in json.load(sys.stdin)["observations"] if o["kind"]=="ssh"][0]
assert o["status"] == "hybrid_observed" and o["kex"] == "sntrup761x25519-sha512", o'
}

@test "an SNTRUP-only server has no group in common with AsyncSSH and is refused, not weakened" {
    connect sntrup.test:2222
    [ "$status" -eq 1 ]
    [ "$(field observation.error)" = key_exchange_failed ]
    [ "$(field observation.exchanges)" = '[]' ]
}

@test "a server holding a different host key is rejected before any command" {
    connect default.test:2222 other_host.pub
    [ "$status" -eq 1 ]
    [ "$(field observation.error)" = host_key_rejected ]
    [ "$(field observation.trust)" = failed ]
    [ "$(field observation.exchanges)" = '[]' ]
}

@test "a peer that accepts and never answers times out within the deadline" {
    local id
    id="$(crypto_run -d --network "$CRYPTO_NET" --network-alias silent.test "$(crypto_image tls-probe-client)" \
        python3 -c 'import socket,time
s=socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(("0.0.0.0", 22)); s.listen()
c=s.accept(); time.sleep(120)')"
    sleep 2
    local started=$SECONDS
    connect silent.test:22 host.pub --timeout 5
    [ "$status" -eq 1 ]
    [ "$(field observation.error)" = timeout ]
    [ $((SECONDS - started)) -lt 60 ]
    docker rm -f "$id" >/dev/null
}

@test "a peer sending oversized garbage is a protocol failure" {
    local id
    id="$(crypto_run -d --network "$CRYPTO_NET" --network-alias garbage.test "$(crypto_image tls-probe-client)" \
        python3 -c 'import socket,time
s=socket.socket(); s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1); s.bind(("0.0.0.0", 22)); s.listen()
while True:
    c,_=s.accept()
    try: c.sendall(b"X"*300000)
    except OSError: pass
    time.sleep(1); c.close()')"
    sleep 2
    connect garbage.test:22 host.pub --timeout 10
    [ "$status" -eq 1 ]
    [[ "$(field observation.error)" =~ ^(protocol_error|connection_lost)$ ]]
    docker rm -f "$id" >/dev/null
}

# node_ops <host> <container>: the product's liveness report and Stop-time save, from the backend image, to a node.
# The scientist's output (1 MiB of random bytes in /outputs) is saved by the product's save command to /saved, which
# stands in for the bucket; the saved bytes must match. A second save to a destination bioaf-sync cannot write must
# fail (the backend then keeps the node) and leave the output in place.
node_ops() {
    local host="$1" node="$2" sum saved
    docker exec "$node" bash -c 'set -e
        head -c 1048576 /dev/urandom > /outputs/result.bin && chown scientist /outputs/result.bin
        install -d -o bioaf-sync /saved && install -d -o root -m 755 /readonly' || return 1
    sum="$(docker exec "$node" sha256sum /outputs/result.bin | cut -d' ' -f1)"
    run crypto_deadline 90 crypto_run --rm --network "$CRYPTO_NET" -v "$CRYPTO_SSH_KEYS:/k:ro" \
        --entrypoint python "$CRYPTO_BACKEND" -c '
import asyncio, sys
from app.adapters.work_nodes.node_ssh import read_node_report, run_sync_command, sync_outputs_command
sync, host = open("/k/sync").read(), open("/k/host.pub").read().strip()
async def main():
    report = await read_node_report(sys.argv[1], sync_private_key=sync, host_public_key=host, timeout=20)
    saved = await run_sync_command(sys.argv[1], sync_private_key=sync, host_public_key=host,
                                   command=sync_outputs_command("cp -R /outputs/. /saved/"), timeout=30)
    refused = await run_sync_command(sys.argv[1], sync_private_key=sync, host_public_key=host,
                                     command=sync_outputs_command("cp -R /outputs/. /readonly/"), timeout=30)
    print(f"policy={report.ssh_policy_status} save={saved} refused_save={refused}")
asyncio.run(main())' "$host"
    [ "$status" -eq 0 ] || return 1
    saved="$(docker exec "$node" sha256sum /saved/result.bin | cut -d' ' -f1)"
    [ "$saved" = "$sum" ] || { echo "saved bytes differ: $saved != $sum"; return 1; }
    docker exec "$node" test -s /outputs/result.bin || { echo "output removed"; return 1; }
}

@test "a new Work Node on Ubuntu 26.04 negotiates ML-KEM with the backend and keeps its policy, report and save" {
    connect node26.test:22
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ "$(field observation.status)" = hybrid_observed ]
    [ "$(field observation.exchanges)" = '["mlkem768x25519-sha256"]' ]
    [[ "$(field observation.server_version)" == SSH-2.0-OpenSSH_10.* ]]
    node_ops node26.test "$CRYPTO_NODE26_ID" || { echo "$output"; return 1; }
    [ "$output" = "policy=applied save=0 refused_save=1" ] || { echo "$output"; return 1; }
}

@test "an old Ubuntu 22.04 Work Node stays classical and keeps verified report and save" {
    connect node22.test:22
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ "$(field observation.status)" = classical_observed ]
    [ "$(field observation.exchanges)" = '["curve25519-sha256"]' ]
    [[ "$(field observation.server_version)" == SSH-2.0-OpenSSH_8.9* ]]
    node_ops node22.test "$CRYPTO_NODE22_ID" || { echo "$output"; return 1; }
    [ "$output" = "policy=applied save=0 refused_save=1" ] || { echo "$output"; return 1; }
}
