#!/usr/bin/env bats
# Git over SSH from each managed client bioAF runs (dec-sec step 03), against a Debian OpenSSH 10.0p1 Git server.
#
# The clone commands are the product's own, rendered by the backend image built from this checkout:
#   - the custom-pipeline clone init container (CustomPipelineService._build_git_clone_init), run in the pinned
#     alpine/git client that notebook git-autocommit sidecars also use (git_trust.GIT_CLIENT_IMAGE);
#   - a Work Node's startup-script clone (GCE builder on an Ubuntu 26.04 stand-in, EC2 builder on 22.04).
# The server's own debug log records the key exchange each connection negotiated. Host verification is strict: a
# client given the wrong server key refuses. The user key is RSA-4096, like scientists' generated keys. Everything
# is this run's and is removed afterwards. Requires Docker.

load crypto_fixture

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"

setup_file() {
    crypto_fixture_begin
    crypto_require_images tls-probe-client ubuntu-22.04 ubuntu-26.04 alpine-git
    local keys="$CRYPTO_WORK/git" backend server node26 node22 net
    mkdir -p "$keys/secret" "$keys/wrong"
    backend="$(crypto_build_backend "$REPO")" || { echo "backend image build failed" >&2; return 1; }
    server="$(crypto_build_git_server)" || return 1
    node26="$(crypto_build_ubuntu_node ubuntu-26.04)" || return 1
    node22="$(crypto_build_ubuntu_node ubuntu-22.04)" || return 1
    crypto_run --rm --network none -e "OWNER=$(id -u):$(id -g)" -v "$keys:/k" "$server" sh -ec '
        ssh-keygen -q -t ed25519 -N "" -C fixture -f /k/host
        ssh-keygen -q -t ed25519 -N "" -C fixture -f /k/other
        ssh-keygen -q -t rsa -b 4096 -N "" -C fixture -f /k/secret/id_rsa
        printf "[gitserver.test]:2222 %s\n" "$(cut -d" " -f1,2 /k/host.pub)" > /k/known_hosts
        printf "[gitserver.test]:2222 %s\n" "$(cut -d" " -f1,2 /k/other.pub)" > /k/known_hosts_wrong
        printf "Port 2222\nHostKey /etc/ssh/fixture_host\nAuthorizedKeysFile /k/secret/id_rsa.pub\nPasswordAuthentication no\nKbdInteractiveAuthentication no\nUsePAM no\nStrictModes no\nLogLevel DEBUG1\nPerSourcePenalties no\n" > /k/sshd_git
        chmod -R a+rX /k
        chown -R "$OWNER" /k'
    # Rendering only: importing the pipeline service needs a keyring, so it gets a throwaway one for this process.
    crypto_run --rm --network none --user "$(id -u):$(id -g)" -e BIOAF_COMPUTE_MODE=local \
        -e "BIOAF_ENCRYPTION_KEYS=$(python3 -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())')" \
        -v "$keys:/k" --entrypoint python "$backend" -c '
from types import SimpleNamespace
from app.services.custom_pipeline_service import CustomPipelineService
from app.adapters.work_nodes.gce import _build_startup_script
from app.adapters.work_nodes.ec2 import _build_ec2_startup_script
url = "ssh://git@gitserver.test:2222/srv/repo.git"
repo = SimpleNamespace(git_ssh_url=url, display_name="repo")
trusted, wrong = open("/k/known_hosts").read(), open("/k/known_hosts_wrong").read()
for name, hosts in (("clone-init.sh", trusted), ("clone-init-wrong.sh", wrong)):
    step = CustomPipelineService._build_git_clone_init(repo, known_hosts=hosts)
    assert step.command[:2] == ("/bin/sh", "-c")
    open("/k/" + name, "w").write(step.command[2] + "\n")
    open("/k/" + name + ".image", "w").write(step.image + "\n")
spec = {
    "session_credentials": {"username": "scientist", "password_hash": "!"},
    "ssh_private_key": open("/k/secret/id_rsa").read(), "git_known_hosts": trusted,
    "github_repos": [{"git_ssh_url": url, "display_name": "repo"}],
}
open("/k/startup-gce.sh", "w").write(_build_startup_script(spec) + "\n")
open("/k/startup-ec2.sh", "w").write(_build_ec2_startup_script(spec) + "\n")
'
    net="$(crypto_network git)"
    # A bare repository with one commit, served by sshd as the account "git".
    CRYPTO_GIT_SERVER="$(crypto_run -d --network "$net" --network-alias gitserver.test -v "$keys:/k:ro" "$server" sh -c '
        install -m 600 /k/host /etc/ssh/fixture_host
        mkdir -p /srv && git init -q --bare /srv/repo.git && git init -q /tmp/w && cd /tmp/w &&
        echo fixture > README && git add README && git -c user.name=f -c user.email=f@f commit -q -m one &&
        git push -q /srv/repo.git HEAD:refs/heads/main && git --git-dir=/srv/repo.git symbolic-ref HEAD refs/heads/main &&
        chown -R git /srv/repo.git && exec /usr/sbin/sshd -D -e -f /k/sshd_git')"
    export CRYPTO_NET="$net" CRYPTO_GIT_KEYS="$keys" CRYPTO_GIT_SERVER CRYPTO_NODE26="$node26" CRYPTO_NODE22="$node22"
    local tries=0
    until docker exec "$CRYPTO_GIT_SERVER" sh -c 'test -s /run/sshd.pid && kill -0 "$(cat /run/sshd.pid)"' 2>/dev/null; do
        tries=$((tries + 1))
        [ "$tries" -lt 60 ] || { echo "Git server did not start" >&2; docker logs --tail 20 "$CRYPTO_GIT_SERVER" >&2; return 1; }
        sleep 1
    done
}

teardown_file() {
    crypto_fixture_end
}

# server_kex_since <count>: the server's negotiated key exchanges logged after the first <count>, one per line.
kex_lines() { docker logs "$CRYPTO_GIT_SERVER" 2>&1 | sed -n 's/.*kex: algorithm: \([^ ]*\).*/\1/p'; }
kex_count() { kex_lines | wc -l | tr -d ' '; }

@test "the pipeline clone init runs the recorded alpine/git pin" {
    [ "$(cat "$CRYPTO_GIT_KEYS/clone-init.sh.image")" = "$(crypto_image alpine-git)" ]
}

@test "the pinned alpine/git client clones with mlkem768x25519-sha256 and the pinned server key" {
    local before
    before="$(kex_count)"
    run crypto_deadline 120 crypto_run --rm --network "$CRYPTO_NET" --tmpfs /code -v "$CRYPTO_GIT_KEYS/secret:/secrets/ssh:ro" \
        -v "$CRYPTO_GIT_KEYS:/k:ro" --entrypoint /bin/sh "$(crypto_image alpine-git)" -c \
        'sh -e /k/clone-init.sh && cat /code/repo/README && ssh -V'
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [[ "$output" == *fixture* ]]
    [[ "$output" == *OpenSSH_10.6* ]]
    [ "$(kex_lines | tail -n +"$((before + 1))" | sort -u)" = mlkem768x25519-sha256 ]
}

@test "a new Work Node on Ubuntu 26.04 clones with mlkem768x25519-sha256" {
    local before
    before="$(kex_count)"
    run crypto_deadline 180 crypto_run --rm --network "$CRYPTO_NET" -v "$CRYPTO_GIT_KEYS:/k:ro" "$CRYPTO_NODE26" bash -c \
        'bash /k/startup-gce.sh >/tmp/startup.log 2>&1; cat /home/scientist/repos/repo/README || tail -20 /tmp/startup.log; ssh -V'
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [[ "$output" == fixture* ]] || { echo "$output"; return 1; }
    [[ "$output" == *OpenSSH_10.* ]]
    [ "$(kex_lines | tail -n +"$((before + 1))" | sort -u)" = mlkem768x25519-sha256 ]
}

@test "an old Ubuntu 22.04 Work Node still clones, with classical curve25519-sha256" {
    local before
    before="$(kex_count)"
    run crypto_deadline 180 crypto_run --rm --network "$CRYPTO_NET" -v "$CRYPTO_GIT_KEYS:/k:ro" "$CRYPTO_NODE22" bash -c \
        'bash /k/startup-ec2.sh >/tmp/startup.log 2>&1; cat /home/scientist/repos/repo/README || tail -20 /tmp/startup.log; ssh -V'
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [[ "$output" == fixture* ]] || { echo "$output"; return 1; }
    [[ "$output" == *OpenSSH_8.9* ]]
    # OpenSSH 8.9 has no ML-KEM, and its default order puts curve25519 before its SNTRUP hybrid (SNTRUP became the
    # default in 9.0), so even a server offering both negotiates classical.
    local seen
    seen="$(kex_lines | tail -n +"$((before + 1))" | sort -u)"
    [ "$seen" = curve25519-sha256 ] || { echo "observed: $seen"; return 1; }
}

@test "a clone given the wrong server key refuses before authenticating" {
    run crypto_deadline 120 crypto_run --rm --network "$CRYPTO_NET" --tmpfs /code -v "$CRYPTO_GIT_KEYS/secret:/secrets/ssh:ro" \
        -v "$CRYPTO_GIT_KEYS:/k:ro" --entrypoint /bin/sh "$(crypto_image alpine-git)" -c 'sh -e /k/clone-init-wrong.sh'
    [ "$status" -ne 0 ]
    [[ "$output" == *"Host key verification failed"* ]] || [[ "$output" == *"REMOTE HOST IDENTIFICATION HAS CHANGED"* ]]
    ! docker logs "$CRYPTO_GIT_SERVER" 2>&1 | tail -20 | grep -q "Accepted publickey"
}
