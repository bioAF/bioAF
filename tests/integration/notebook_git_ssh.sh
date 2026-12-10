#!/usr/bin/env bash
# shellcheck disable=SC2016  # container scripts are single-quoted on purpose
# Git over SSH from a notebook session, in the pinned notebook base image (dec-sec step 03).
#
# The backend image built from this checkout renders an RStudio session's pod (KubernetesNotebookProvider
# _build_pod_manifest) with a Git repository and the user's key. The main container's startup script is run as the
# pod runs it (root, the image's own environment) in the pinned notebook base image (notebook_runtime
# NOTEBOOK_BASE_IMAGE, the scipy-notebook pin in docker/image-inputs.json) against a Debian OpenSSH 10.0p1 Git
# server, with the final `exec rserver` replaced by `true` (RStudio is added by bioAF's image build, not the base).
# The script's final step is replaced by a marker, so the run shows whether RStudio would have started. Then the
# session user clones interactively, as a scientist would in the RStudio terminal. Finally the git-autocommit
# sidecar's own script runs in its pinned image on the same home volume, as root as in the pod, with `sleep` and
# `date +%s` shims so its 15-minute save interval passes at once; the Git server shows whether a push arrived.
#
# Reported: whether the startup clone used the user's key and the pinned server key, and the key exchange the Git
# server logged for each connection. The base image is large (about 1.5 GB) and is removed afterwards unless it was
# already present. Containers, networks, keys and built images are this run's and removed; a failed cleanup fails.
#
#   tests/integration/notebook_git_ssh.sh
set -euo pipefail

REPO="$(git -C "$(dirname "$0")" rev-parse --show-toplevel)"
# shellcheck source-path=SCRIPTDIR source=../shell/crypto_fixture.bash
source "$REPO/tests/shell/crypto_fixture.bash"
# shellcheck disable=SC2034  # read by crypto_fixture.bash
CRYPTO_IMAGES_DIR="$REPO/tests/shell/fixtures/crypto/images"
NOTEBOOK_IMAGE="$(python3 -I -c 'import json, sys
print(next(e["reference"] for e in json.load(open(sys.argv[1]))["images"] if e["name"] == "scipy-notebook"))' \
    "$REPO/docker/image-inputs.json")"
PULLED_NOTEBOOK=no

finish() {
    local status=$?
    if ! crypto_fixture_end; then
        echo "CLEANUP FAILED for run $CRYPTO_RUN_ID" >&2
        status=1
    fi
    if [ "$PULLED_NOTEBOOK" = yes ] && ! crypto_remove_image_ref "$NOTEBOOK_IMAGE"; then
        echo "CLEANUP FAILED: the pulled notebook image" >&2
        status=1
    fi
    exit "$status"
}

crypto_fixture_begin
trap finish EXIT
crypto_require_images tls-probe-client
if ! docker image inspect --platform linux/amd64 "$NOTEBOOK_IMAGE" >/dev/null 2>&1; then
    PULLED_NOTEBOOK=yes
    docker pull -q --platform linux/amd64 "$NOTEBOOK_IMAGE" >/dev/null
fi

keys="$CRYPTO_WORK/git"
mkdir -p "$keys/secret"
backend="$(crypto_build_backend "$REPO")"
server="$(crypto_build_git_server)"
crypto_run --rm --network none -e "OWNER=$(id -u):$(id -g)" -v "$keys:/k" "$server" sh -ec '
    ssh-keygen -q -t ed25519 -N "" -C fixture -f /k/host
    ssh-keygen -q -t rsa -b 4096 -N "" -C fixture -f /k/secret/id_rsa
    printf "[gitserver.test]:2222 %s\n" "$(cut -d" " -f1,2 /k/host.pub)" > /k/known_hosts
    printf "Port 2222\nHostKey /etc/ssh/fixture_host\nAuthorizedKeysFile /k/secret/id_rsa.pub\nPasswordAuthentication no\nKbdInteractiveAuthentication no\nUsePAM no\nStrictModes no\nLogLevel DEBUG1\nPerSourcePenalties no\n" > /k/sshd_git
    chmod -R a+rX /k
    chown -R "$OWNER" /k'

# The product renders the RStudio pod; the startup script is its main container's command.
crypto_run --rm --network none --user "$(id -u):$(id -g)" -e BIOAF_COMPUTE_MODE=local \
    -e "BIOAF_ENCRYPTION_KEYS=$(python3 -c 'import base64, os; print(base64.urlsafe_b64encode(os.urandom(32)).decode())')" \
    -v "$keys:/k" --entrypoint python "$backend" -c '
from unittest.mock import MagicMock, patch
from app.adapters.notebooks.kubernetes import KubernetesNotebookProvider
from app.settings_contract import ComputeMode
provider = KubernetesNotebookProvider(mode=ComputeMode.KUBERNETES)
assert not provider.is_local
provider._api_client = MagicMock()
storage = MagicMock()
storage.build_uri.side_effect = lambda b, k: f"gs://{b}/{k}"
storage.staging_image.return_value = "staging"
storage.sync_in_command.side_effect = lambda prefix, d: ["/bin/sh", "-c", "true"]
spec = {
    "session_type": "rstudio", "session_id": 42, "user_id": 7, "resource_profile": "small", "cpu_cores": 2,
    "memory_gb": 4, "experiment_id": None, "image": "notebook",
    "session_credentials": {"username": "scientist", "password": "not-a-real-password"},
    "ssh_private_key": open("/k/secret/id_rsa").read(), "git_known_hosts": open("/k/known_hosts").read(),
    "git_config": {"repo_url": "ssh://git@gitserver.test:2222/srv/repo.git", "branch": "session/42"},
}
with patch("app.adapters.registry.get_storage_adapter", return_value=storage):
    manifest = provider._build_pod_manifest(spec, has_gcs_secret=False)
main = next(c for c in manifest["spec"]["containers"] if c["name"] == "notebook")
assert main.get("securityContext", {}).get("runAsUser") == 0, main.get("securityContext")
script = main["command"][2]
head, sep, _ = script.rpartition("exec /usr/lib/rstudio-server/bin/rserver")
assert sep, "startup script shape changed"
open("/k/startup.sh", "w").write(head + "echo REACHED_RSERVER_START\n")
sidecar = next(c for c in manifest["spec"]["containers"] if c["name"] == "git-autocommit")
open("/k/autocommit.sh", "w").write(sidecar["command"][2] + "\n")
open("/k/autocommit.image", "w").write(sidecar["image"] + "\n")
'

net="$(crypto_network nbgit)"
# The session home, shared by the notebook container and its sidecar as the pod's home volume is.
mapfile -t volume_labels < <(crypto_labels)
home="nbhome-$CRYPTO_RUN_ID"
docker volume create "${volume_labels[@]}" "$home" >/dev/null
git_server="$(crypto_run -d --network "$net" --network-alias gitserver.test -v "$keys:/k:ro" "$server" sh -c '
    install -m 600 /k/host /etc/ssh/fixture_host
    mkdir -p /srv && git init -q --bare /srv/repo.git && git init -q /tmp/w && cd /tmp/w &&
    echo fixture > README && git add README && git -c user.name=f -c user.email=f@f commit -q -m one &&
    git push -q /srv/repo.git HEAD:refs/heads/main && git --git-dir=/srv/repo.git symbolic-ref HEAD refs/heads/main &&
    chown -R git /srv/repo.git && exec /usr/sbin/sshd -D -e -f /k/sshd_git')"
tries=0
until docker exec "$git_server" sh -c 'test -s /run/sshd.pid && kill -0 "$(cat /run/sshd.pid)"' 2>/dev/null; do
    tries=$((tries + 1)); [ "$tries" -lt 60 ] || { echo "Git server did not start" >&2; exit 1; }
    sleep 1
done
kex_lines() { docker logs "$git_server" 2>&1 | sed -n 's/.*kex: algorithm: \([^ ]*\).*/\1/p'; }
accepted() { docker logs "$git_server" 2>&1 | grep -c 'Accepted publickey' || true; }

printf '\n=== notebook image %s\n' "$NOTEBOOK_IMAGE"
before_kex="$(kex_lines | wc -l | tr -d ' ')"
before_auth="$(accepted)"
# shellcheck disable=SC2016  # runs inside the container
crypto_deadline 300 crypto_run --rm --user 0 --network "$net" -v "$keys:/k:ro" -v "$home:/home/jovyan" \
    --entrypoint /bin/bash "$NOTEBOOK_IMAGE" -c '
    ssh -V 2>&1
    sh -c "$(cat /k/startup.sh)" > /tmp/startup.log 2>&1
    echo "startup_exit=$?"
    grep -q REACHED_RSERVER_START /tmp/startup.log && echo "rserver_start=reached" || echo "rserver_start=not_reached"
    if [ -f /home/jovyan/notebooks/README ]; then echo "startup_clone=cloned"; else echo "startup_clone=not_cloned"; fi
    # The session user, as in the RStudio terminal.
    su - scientist -c "git clone -q ssh://git@gitserver.test:2222/srv/repo.git /tmp/interactive && cat /tmp/interactive/README" \
        > /tmp/interactive.log 2>&1 && echo "interactive_clone=cloned" || { echo "interactive_clone=failed"; tail -5 /tmp/interactive.log; }
    # A notebook edit for the sidecar to save, if the startup left a repository.
    if [ -d /home/jovyan/notebooks/.git ]; then echo edit > /home/jovyan/notebooks/analysis.txt; echo "notebooks_repo=present"; else echo "notebooks_repo=absent"; fi
'
printf '\n=== autocommit sidecar %s\n' "$(cat "$keys/autocommit.image")"
mkdir -p "$keys/shim"
printf '#!/bin/sh\nexit 0\n' > "$keys/shim/sleep"
printf '#!/bin/sh\nif [ "$1" = "+%%s" ]; then n=$(cat /tmp/clock 2>/dev/null || echo 0); echo $((n)); echo $((n + 1000)) > /tmp/clock; else exec /bin/date "$@"; fi\n' > "$keys/shim/date"
chmod 0755 "$keys/shim/sleep" "$keys/shim/date"
crypto_deadline 60 crypto_run --rm --user 0 --network "$net" -v "$keys:/k:ro" -v "$home:/home/jovyan" \
    -e PATH=/k/shim:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin --entrypoint /bin/sh \
    "$(cat "$keys/autocommit.image")" -c 'timeout 20 sh /k/autocommit.sh > /tmp/sidecar.log 2>&1; tail -5 /tmp/sidecar.log' || true
if docker exec "$git_server" git --git-dir=/srv/repo.git rev-parse -q --verify refs/heads/session/42 >/dev/null 2>&1; then
    echo "autocommit_push=arrived"
else
    echo "autocommit_push=none"
fi
echo "server_accepted_logins=$(( $(accepted) - before_auth ))"
echo "server_kex=$(kex_lines | tail -n +"$((before_kex + 1))" | sort | uniq -c | tr -s ' ' | tr '\n' ';')"
echo "=== done (run $CRYPTO_RUN_ID)"
