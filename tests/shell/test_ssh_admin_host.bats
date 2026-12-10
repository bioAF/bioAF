#!/usr/bin/env bats
# Administrator SSH to an application host (dec-sec step 03). bioAF sets no key exchange on the host: Ubuntu's own
# sshd defaults apply, with the installer's administrator login policy (installer/ssh_access.sh) installed for the
# bioafadmin account. The host stand-in is an Ubuntu 26.04 container with the distribution's openssh-server; its own
# host key is read through `docker exec` (never scanned over the network) into a pinned known_hosts file.
#
# Clients: this workstation's own OpenSSH through the step-01 collector (the client an bioafadmin actually uses), and
# the stock OpenSSH clients of Ubuntu 22.04, 24.04 and 26.04. A key exchange counts only for a login that succeeded. Requires Docker; everything is this run's and removed.

load crypto_fixture

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"

setup_file() {
    crypto_fixture_begin
    crypto_require_images ubuntu-22.04 ubuntu-24.04 ubuntu-26.04
    local keys="$CRYPTO_WORK/admin" host22 host24 host26 net policy id
    mkdir -p "$keys"
    host26="$(crypto_build_ubuntu_node ubuntu-26.04)" || return 1
    host24="$(crypto_build_ubuntu_node ubuntu-24.04)" || return 1
    host22="$(crypto_build_ubuntu_node ubuntu-22.04)" || return 1
    ssh-keygen -q -t ed25519 -N "" -C fixture -f "$keys/admin_ed25519"
    # The installer's own policy script for the bioafadmin account.
    policy="$(bash -c 'source "$1/installer/ssh_access.sh" && ssh_access_admin_policy_script bioafadmin' _ "$REPO")"
    printf '%s\n' "$policy" > "$keys/admin-policy.sh"
    chmod 0644 "$keys"/*
    net="$(crypto_network admin)"
    id="$(crypto_run -d --network "$net" --network-alias host.test -p 127.0.0.1::22 -v "$keys:/k:ro" "$host26" bash -c '
        set -e
        useradd -m -s /bin/bash bioafadmin && echo "bioafadmin:not-a-real-password" | chpasswd
        install -d -m 700 -o bioafadmin /home/bioafadmin/.ssh
        install -m 600 -o bioafadmin /k/admin_ed25519.pub /home/bioafadmin/.ssh/authorized_keys
        ssh-keygen -A >/dev/null
        bash /k/admin-policy.sh > /run/admin-policy.out 2>&1 || true
        exec /usr/sbin/sshd -D -e')"
    local tries=0
    until docker exec "$id" sh -c 'test -s /run/sshd.pid && kill -0 "$(cat /run/sshd.pid)"' 2>/dev/null; do
        tries=$((tries + 1)); [ "$tries" -lt 60 ] || { docker logs "$id" >&2; return 1; }
        sleep 1
    done
    # The host key, taken from the host itself, pinned for both routes (network alias and published port).
    local port pub
    port="$(docker port "$id" 22/tcp | head -1 | sed 's/.*://')"
    pub="$(docker exec "$id" cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub)"
    printf 'host.test %s\n[127.0.0.1]:%s %s\n' "$pub" "$port" "$pub" > "$keys/known_hosts"
    chmod 0644 "$keys/known_hosts"
    export CRYPTO_NET="$net" CRYPTO_ADMIN_KEYS="$keys" CRYPTO_HOST_ID="$id" CRYPTO_HOST_PORT="$port"
    export CRYPTO_CLIENT22="$host22" CRYPTO_CLIENT24="$host24" CRYPTO_CLIENT26="$host26"
}

teardown_file() {
    crypto_fixture_end
}

@test "the installer's administrator policy applies on the 26.04 host" {
    run docker exec "$CRYPTO_HOST_ID" cat /run/admin-policy.out
    [[ "$output" == *BIOAF_ADMIN_POLICY=applied* ]] || { echo "$output"; return 1; }
}

@test "this workstation's OpenSSH, with its built-in defaults (ssh -F /dev/null), reaches the host with the key exchange its version prefers and the pinned host key" {
    local work="$CRYPTO_WORK/client"
    mkdir -p "$work" && cp "$CRYPTO_ADMIN_KEYS/admin_ed25519" "$work/id" && chmod 600 "$work/id"
    run crypto_deadline 60 python3 -I "$REPO/scripts/security/crypto_diagnostics.py" --ssh-target "127.0.0.1:$CRYPTO_HOST_PORT" \
        --ssh-user bioafadmin --ssh-identity "$work/id" --ssh-known-hosts "$CRYPTO_ADMIN_KEYS/known_hosts"
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    printf '%s' "$output" | python3 -c 'import json, re, sys
o = [o for o in json.load(sys.stdin)["observations"] if o["kind"] == "ssh"][0]
assert o["trust"] == "verified" and o["authenticated"], o
version = re.match(r"OpenSSH_(\d+)\.(\d+)", o["client"]["version"])
assert version, o
release = (int(version.group(1)), int(version.group(2)))
# This host offers ML-KEM and SNTRUP. OpenSSH 10.0 made ML-KEM the default; 9.0-9.9 prefer SNTRUP (9.9 offers ML-KEM
# without preferring it); older clients prefer curve25519.
if release >= (10, 0):
    assert o["kex"] == "mlkem768x25519-sha256", o
elif release >= (9, 0):
    assert o["status"] == "hybrid_observed", o
else:
    assert o["status"] == "classical_observed", o
print("workstation", o["client"]["version"], o["kex"])'
}

# stock_client <image>: the image's own OpenSSH client, verbose, to host.test as the bioafadmin.
stock_client() {
    run crypto_deadline 60 crypto_run --rm --network "$CRYPTO_NET" -v "$CRYPTO_ADMIN_KEYS:/k:ro" "$1" bash -c '
        install -m 600 /k/admin_ed25519 /tmp/id
        ssh -V 2>&1
        # The key exchange is settled before authentication, so it counts only when the login itself succeeds.
        ssh -v -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=/k/known_hosts \
            -o GlobalKnownHostsFile=/dev/null -o IdentitiesOnly=yes -i /tmp/id bioafadmin@host.test "echo authenticated" \
            > /tmp/out 2> /tmp/err && grep -qx authenticated /tmp/out && echo login=ok
        sed -n "s/.*kex: algorithm: \([^ ]*\).*/kex=\1/p" /tmp/err'
}

@test "an Ubuntu 26.04 OpenSSH client negotiates mlkem768x25519-sha256" {
    stock_client "$CRYPTO_CLIENT26"
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [[ "$output" == *login=ok* ]] || { echo "$output"; return 1; }
    [[ "$output" == *"kex=mlkem768x25519-sha256"* ]] || { echo "$output"; return 1; }
}

@test "an Ubuntu 24.04 OpenSSH client negotiates its SNTRUP hybrid" {
    stock_client "$CRYPTO_CLIENT24"
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [[ "$output" == *OpenSSH_9.6* ]]
    [[ "$output" == *login=ok* ]] || { echo "$output"; return 1; }
    [[ "$output" == *"kex=sntrup761x25519-sha512@openssh.com"* ]] || { echo "$output"; return 1; }
}

@test "an Ubuntu 22.04 OpenSSH client still connects, with classical curve25519-sha256" {
    stock_client "$CRYPTO_CLIENT22"
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [[ "$output" == *OpenSSH_8.9* ]]
    [[ "$output" == *login=ok* ]] || { echo "$output"; return 1; }
    [[ "$output" == *"kex=curve25519-sha256"* ]] || { echo "$output"; return 1; }
}

@test "password login for the bioafadmin account is refused" {
    run crypto_deadline 60 crypto_run --rm --network "$CRYPTO_NET" -v "$CRYPTO_ADMIN_KEYS:/k:ro" "$CRYPTO_CLIENT26" \
        ssh -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=/k/known_hosts \
        -o PreferredAuthentications=password,keyboard-interactive -o PubkeyAuthentication=no bioafadmin@host.test true
    [ "$status" -ne 0 ]
    [[ "$output" == *"Permission denied (publickey)"* ]] || { echo "$output"; return 1; }
}
