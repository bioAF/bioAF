#!/usr/bin/env bats
# Real SSH connections for the cryptography diagnostics (dec-sec step 01). A fixture image is built fresh for this
# run (no cache) from the pinned probe base with Debian's OpenSSH 10.0p1; fresh Ed25519 host and user keys; one
# sshd with OpenSSH's default key exchange and one limited to curve25519-sha256. The collector, inside that image
# as an unprivileged user, observes the key exchange only for connections whose pinned host key verified and
# whose user key authenticated. Requires Docker; the image, containers and keys are removed afterwards.

load crypto_fixture

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"

setup_file() {
    crypto_fixture_begin
    crypto_require_images tls-probe-client
    local keys="$CRYPTO_WORK/ssh" image net
    mkdir -p "$keys"
    image="$(crypto_build_sshd)"
    # ssh-keygen needs an account for its user, so keys are made as root and handed back to the caller.
    crypto_run --rm --network none -e "OWNER=$(id -u):$(id -g)" -v "$keys:/k" "$image" sh -ec '
        for k in host user other; do ssh-keygen -q -t ed25519 -N "" -C fixture -f /k/$k; done
        cp /k/user.pub /k/authorized_keys
        printf "Port 2222\nHostKey /k/host\nAuthorizedKeysFile /k/authorized_keys\nPasswordAuthentication no\nKbdInteractiveAuthentication no\nUsePAM no\nStrictModes no\n" > /k/sshd_hybrid
        cp /k/sshd_hybrid /k/sshd_classical && echo "KexAlgorithms curve25519-sha256" >> /k/sshd_classical
        for h in ssh.test classical.test; do printf "[%s]:2222 %s\n" "$h" "$(cut -d" " -f1,2 /k/host.pub)"; done > /k/known_hosts
        printf "[ssh.test]:2222 %s\n" "$(cut -d" " -f1,2 /k/other.pub)" > /k/known_hosts_wrong
        ssh-keygen -lf /k/host.pub | cut -d" " -f2 > /k/host.fingerprint
        chmod 0644 /k/*
        chown -R "$OWNER" /k'
    net="$(crypto_network ssh)"
    crypto_run -d --network "$net" --network-alias ssh.test -v "$keys:/k:ro" "$image" /usr/sbin/sshd -D -e -f /k/sshd_hybrid >/dev/null
    crypto_run -d --network "$net" --network-alias classical.test -v "$keys:/k:ro" "$image" /usr/sbin/sshd -D -e -f /k/sshd_classical >/dev/null
    export CRYPTO_NET="$net" CRYPTO_SSH_KEYS="$keys" CRYPTO_SSH_IMAGE="$image"
    local tries=0
    until crypto_run --rm --network "$net" "$image" sh -c 'ssh-keyscan -p 2222 ssh.test classical.test 2>/dev/null | grep -c ed25519 | grep -qx 2'; do
        tries=$((tries + 1)); [ "$tries" -lt 30 ] || { echo "sshd fixtures did not start" >&2; return 1; }
        sleep 1
    done
}

teardown_file() {
    crypto_fixture_end
}

# diag <host> <identity> <known_hosts>: the collector as the unprivileged account "probe" (the OpenSSH client
# needs a real account) in the fixture image. The user key
# is copied into private tmpfs first, since ssh refuses a key file another user could read.
diag() {
    run crypto_run --rm --user probe --read-only --tmpfs /tmp:mode=1777 --network "$CRYPTO_NET" \
        -e HOME=/tmp -v "$REPO:/src:ro" -v "$CRYPTO_SSH_KEYS:/k:ro" "$CRYPTO_SSH_IMAGE" sh -c '
        umask 077; cp "/k/$2" /tmp/id
        exec python3 -I /src/scripts/security/crypto_diagnostics.py --ssh-target "$1:2222" --ssh-user probe \
            --ssh-identity /tmp/id --ssh-known-hosts "/k/$3"' _ "$1" "$2" "$3"
}

obs() { printf '%s' "$output" | python3 -c 'import json,sys
v=[o for o in json.load(sys.stdin)["observations"] if o["kind"]=="ssh"][0]
for k in sys.argv[1].split("."): v=v[k]
print(json.dumps(v) if isinstance(v,(dict,list)) else v)' "$1"; }

@test "an authenticated connection with the pinned host key negotiates mlkem768x25519-sha256" {
    diag ssh.test user known_hosts
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ "$(obs status)" = hybrid_observed ]
    [ "$(obs kex)" = mlkem768x25519-sha256 ]
    [ "$(obs authenticated)" = True ]
    [ "$(obs trust)" = verified ]
    [ "$(obs host_key_sha256)" = "$(cat "$CRYPTO_SSH_KEYS/host.fingerprint")" ]
    [[ "$(obs client.version)" == OpenSSH_10.0* ]]
    printf '%s' "$output" | python3 -c 'import json,sys; assert "mlkem768x25519-sha256" in json.load(sys.stdin)["host"]["tools"]["ssh"]["hybrid_kex"]'
}

@test "a server limited to curve25519-sha256 is observed as classical" {
    diag classical.test user known_hosts
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ "$(obs status)" = classical_observed ]
    [ "$(obs kex)" = curve25519-sha256 ]
}

@test "a host key that does not match the pinned one is rejected and reports no key exchange" {
    diag ssh.test user known_hosts_wrong
    [ "$status" -eq 1 ]
    [ "$(obs trust)" = failed ]
    [ "$(obs error)" = host_key_changed ]
    [ "$(obs kex)" = None ]
    [ "$(obs authenticated)" = False ]
}

@test "a user key the server does not accept is an authentication failure, not an observation" {
    diag ssh.test other known_hosts
    [ "$status" -eq 1 ]
    [ "$(obs error)" = authentication_failed ]
    [ "$(obs kex)" = None ]
}
