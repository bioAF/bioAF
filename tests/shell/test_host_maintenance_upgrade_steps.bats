#!/usr/bin/env bats
# shellcheck disable=SC2016  # stub bodies are single-quoted on purpose: they expand when the stub runs
# Host maintenance steps that change the host (dec-sec step 00): quiesce, bundle, prereq, upgrade, validate,
# advance and finish. They run only for the open journal's operation; the release upgrade is non-interactive
# with a tested configuration-file policy and a watchdog that pauses (never kills) a stalled upgrade; and
# post-reboot validation refuses to start bioAF on an unexpected OS or a changed Docker store. Every
# system command is a stub that logs; nothing here changes the machine.

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"

setup() {
    # Owner-approved change (review round 1, finding 4): starting a container resolves the host's log route, so no
    # test may reach a real metadata service; this address refuses at once and the host reads as local.
    export CLOUD_IDENTITY_METADATA=http://127.0.0.1:9
    TEST_DIR="$(mktemp -d)"
    ROOT="$TEST_DIR/root"
    STUBS="$TEST_DIR/bin"
    export CALL_LOG="$TEST_DIR/calls.log"
    export FAKE_STATE="$TEST_DIR/fake"
    mkdir -p "$ROOT/etc/apt/sources.list.d" "$ROOT/etc/apt/apt.conf.d" "$ROOT/etc/update-manager" "$ROOT/run" \
        "$ROOT/var/log/dist-upgrade" "$STUBS" "$FAKE_STATE"
    : > "$CALL_LOG"
    os_release 22.04 jammy
    printf '[DEFAULT]\nPrompt=lts\n' > "$ROOT/etc/update-manager/release-upgrades"
    ln -s "$(command -v python3)" "$STUBS/python3"
    # OpenSSL 3 or newer for RSA-OAEP-SHA256 (Homebrew's on macOS, the system one on Linux).
    local c
    for c in /opt/homebrew/bin/openssl "$(command -v openssl)"; do
        if [ -x "$c" ] && "$c" version 2>/dev/null | grep -qE '^OpenSSL [3-9]'; then ln -s "$c" "$STUBS/openssl"; break; fi
    done
    stub sudo 'if [ "$1" = -n ]; then shift; fi; "$@"'
    stub env 'while [ "${1#*=}" != "$1" ]; do shift; done; "$@"'
    stub dpkg 'case "$1" in --print-architecture) echo amd64 ;; --audit) ;; -s) [ "${FAKE_INSTALLED:-yes}" = yes ] ;; esac'
    stub apt-mark 'case "$1" in showhold) cat "$FAKE_STATE/held" 2>/dev/null ;; hold|unhold) : ;; esac'
    stub apt-get 'exit "${FAKE_APT_STATUS:-0}"'
    stub pgrep 'exit 1'
    stub sync ':'
    stub systemctl 'case "$1" in
        is-enabled) echo enabled ;;
        is-active) [ "${FAKE_DOCKER_ACTIVE:-yes}" = yes ] && echo active || { echo inactive; exit 3; } ;;
        *) : ;;
    esac'
    stub docker 'case "$*" in
        "info --format {{json .}}") cat "$FAKE_STATE/docker-info" ;;
        *"image inspect"*) [ "${FAKE_IMAGES:-yes}" = yes ] ;;
        *"backend python -m app.cli.host_maintenance evidence-compare"*)
            if [ "${FAKE_EVIDENCE:-match}" = match ]; then echo '"'"'{"match": true, "mismatches": []}'"'"'
            else echo '"'"'{"match": false, "mismatches": ["tables:samples"]}'"'"'; exit 3; fi ;;
        *"backend python -m app.cli.host_maintenance evidence "*)
            [ "${FAKE_EVIDENCE_CAPTURE:-ok}" = ok ] || exit 1
            echo '"'"'{"keyring": "ok", "storage": "ok", "tables": {"samples": {"checksum": "c1", "count": 3}}, "work_nodes": "ok"}'"'"' ;;
        *"exec -T backend python -m app.cli.host_maintenance"*) [ "${FAKE_ADMISSION:-ok}" = ok ] ;;
        *"ps -q --status running "*) [ -z "${FAKE_PS_FAIL:-}" ] || exit 1; args="$*"; svc="${args##* }"; [[ " ${FAKE_STILL_RUNNING:-} " == *" $svc "* ]] && echo "cid-$svc" || true ;;
        *) : ;;
    esac'
    # Owner-approved change (review round 18, findings 3 and 5): the pin is Compose's own reading of docker/.env
    # (deploy_env_probe), which the docker stub passes to the real Docker CLI.
    { head -n 1 "$STUBS/docker"; printf 'case "$*" in *"-p bioaf-env-probe "*) exec env DOCKER_CONFIG="%s" "%s" "$@" ;; esac\n' "${DOCKER_CONFIG:-$HOME/.docker}" "$(command -v docker)"; tail -n +2 "$STUBS/docker"; } > "$STUBS/docker.new"
    mv "$STUBS/docker.new" "$STUBS/docker"; chmod +x "$STUBS/docker"
    printf '%s\n' '{"ServerVersion":"29.1.2","Driver":"overlayfs","DriverStatus":[["driver-type","io.containerd.snapshotter.v1"]],"DockerRootDir":"/var/lib/docker"}' > "$FAKE_STATE/docker-info"
    stub do-release-upgrade 'echo "upgrading" >> "$FAKE_STATE/upgrade.log"; [ "${FAKE_UPGRADE_SLEEP:-0}" = 0 ] || sleep "$FAKE_UPGRADE_SLEEP"; [ -z "${FAKE_UPGRADE_PROMPT:-}" ] || echo "Configuration file /etc/ssh/sshd_config ==> Modified (by you or by a script) since installation." ; exit "${FAKE_UPGRADE_STATUS:-0}"'

    CHECKOUT="$TEST_DIR/checkout"
    mkdir -p "$CHECKOUT/scripts" "$CHECKOUT/docker/certs" "$CHECKOUT/update-status" "$CHECKOUT/update-gate" "$CHECKOUT/backups"
    cp "$REPO/bioaf" "$CHECKOUT/"
    cp -R "$REPO/installer" "$CHECKOUT/"
    cp "$REPO/scripts/"*.py "$CHECKOUT/scripts/"
    printf 'BIOAF_IMAGE_TAG=v2026.12.20\nBIOAF_ENCRYPTION_KEYS=fernet-key-material\n' > "$CHECKOUT/docker/.env"
    printf 'cert\n' > "$CHECKOUT/docker/certs/tls.crt"
    mkdir -p "$ROOT/etc/ssh"
    printf 'ssh-ed25519 AAAAhostkey\n' > "$ROOT/etc/ssh/ssh_host_ed25519_key.pub"
    journal begin op-1 os_upgrade 26.04 24.04,26.04
}

teardown() {
    rm -rf "$TEST_DIR"
}

stub() {
    printf '#!/usr/bin/env bash\necho "%s $*" >> "$CALL_LOG"\n%s\n' "$1" "$2" > "$STUBS/$1"
    chmod +x "$STUBS/$1"
}

os_release() { printf 'ID=ubuntu\nVERSION_ID="%s"\nVERSION_CODENAME=%s\n' "$1" "$2" > "$ROOT/etc/os-release"; }
journal() { python3 -I "$REPO/scripts/host_maintenance_journal.py" "$1" "$CHECKOUT/host-state" "${@:2}" >/dev/null; }
jfield() { python3 -c 'import json,sys; v=json.load(open(sys.argv[1])).get(sys.argv[2]); print(json.dumps(v) if isinstance(v,(dict,list)) else v)' "$CHECKOUT/host-state/os-upgrade.json" "$1"; }

# step <name> <args...>: ./bioaf host-os step with backup and service lifecycle functions stubbed in.
step() {
    run env PATH="$STUBS:/usr/bin:/bin" BIOAF_HOST_ROOT="$ROOT" BIOAF_DIST_UPGRADE_LOG_DIR="$ROOT/var/log/dist-upgrade" \
        HM_UPGRADE_POLL_SECONDS="${HM_UPGRADE_POLL_SECONDS:-1}" HM_UPGRADE_STALL_SECONDS="${HM_UPGRADE_STALL_SECONDS:-60}" \
        bash -c "source '$CHECKOUT/bioaf' >/dev/null
            backup_database() { [ \"\${FAKE_BACKUP:-ok}\" = ok ] && echo dump > \"\$1\"; }
            cmd_start() { echo \"start op=\${BIOAF_MAINTENANCE_OPERATION:-}\" >> '$CALL_LOG'; [ \"\${FAKE_START:-ok}\" = ok ]; }
            wait_for_backend_ready() { [ \"\${FAKE_READY:-ok}\" = ok ]; }
            _hm_certificate_served() { [ \"\${FAKE_TLS:-ok}\" = ok ]; }
            host_maintenance_step $*"
}

# -- quiesce -------------------------------------------------------------------------------------------

@test "quiesce backs up the database, records prior services and runtime, then stops services in order" {
    step quiesce op-1
    [ "$status" -eq 0 ]
    [ -s "$CHECKOUT/backups/bioaf_pre_maintenance_op-1_24.04.sql.gz" ]
    [ "$(jfield pinned_tag)" = v2026.12.20 ]
    [ "$(jfield image_store)" = containerd ]
    [ "$(jfield data_root)" = /var/lib/docker ]
    [[ "$(jfield prior_services)" == *'"apt-daily-upgrade.timer"'* ]]
    local order
    order="$(grep -oE 'compose .* stop [a-z-]+' "$CALL_LOG" | awk '{print $NF}' | tr '\n' ' ')"
    [ "$order" = "nginx frontend notebook-gateway backend db " ]
    grep -q '^systemctl stop apt-daily.timer apt-daily-upgrade.timer bioaf-update-agent' "$CALL_LOG"
    [ "$(jfield phase)" = quiescing ]
}

@test "quiesce refuses when the database backup fails, before the recovery point, so refuse restarts bioAF" {
    FAKE_BACKUP=fail step quiesce op-1
    [ "$status" -eq 3 ]
    run grep -E 'compose .* stop db|systemctl stop' "$CALL_LOG"
    [ "$status" -ne 0 ]
    [ "$(jfield phase)" = quiescing ]
    : > "$CALL_LOG"
    step refuse op-1 backup_failed
    [ "$status" -eq 0 ]
    grep -qx 'start op=op-1' "$CALL_LOG"
}

@test "quiesce waits while apt or dpkg holds its lock and refuses when it does not finish" {
    mkdir -p "$ROOT/var/lib/dpkg"
    : > "$ROOT/var/lib/dpkg/lock-frontend"
    python3 -c '
import fcntl, os, sys, time
fd = os.open(sys.argv[1], os.O_RDWR); fcntl.lockf(fd, fcntl.LOCK_EX); open(sys.argv[2], "w").close(); time.sleep(30)
' "$ROOT/var/lib/dpkg/lock-frontend" "$TEST_DIR/locked" &
    local holder=$!
    for _ in $(seq 50); do [ -e "$TEST_DIR/locked" ] && break; sleep 0.1; done
    HM_APT_WAIT_SECONDS=2 step quiesce op-1
    kill "$holder"; wait "$holder" 2>/dev/null || true
    [ "$status" -eq 3 ]
    [[ "$output" == *"package"* ]]
    run grep -E 'compose .* stop' "$CALL_LOG"
    [ "$status" -ne 0 ]
}

@test "unattended-upgrades' always-running shutdown helper is not a package operation" {
    # Its process name is truncated to "unattended-upgr", like the upgrader's (found on a live 24.04 host).
    stub pgrep 'exit 0'
    mkdir -p "$ROOT/var/lib/dpkg"
    : > "$ROOT/var/lib/dpkg/lock-frontend"
    HM_APT_WAIT_SECONDS=2 step quiesce op-1
    [ "$status" -eq 0 ]
}

@test "the bundle is made only after quiesce completed" {
    [ -x "$STUBS/openssl" ] || skip "needs OpenSSL 3"
    "$STUBS/openssl" genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out "$TEST_DIR/k" 2>/dev/null
    "$STUBS/openssl" pkey -in "$TEST_DIR/k" -pubout -out "$TEST_DIR/k.pub"
    step bundle op-1 "$TEST_DIR/k.pub"
    [ "$status" -eq 3 ]
    [[ "$output" == *"stopped"* ]]
    [ ! -e "$CHECKOUT/host-state/maintenance/bundles/op-1-24.04.bin" ]
    [ "$(jfield phase)" != snapshotting ]
}

# -- bundle ----------------------------------------------------------------------------------------------

@test "the bundle is encrypted to the recovery key, authenticated, and decrypts to the recorded files" {
    [ -x "$STUBS/openssl" ] || skip "needs OpenSSL 3 for RSA-OAEP-SHA256"
    "$STUBS/openssl" genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out "$TEST_DIR/recovery.key" 2>/dev/null
    "$STUBS/openssl" pkey -in "$TEST_DIR/recovery.key" -pubout -out "$TEST_DIR/recovery.pub"
    step quiesce op-1
    step bundle op-1 "$TEST_DIR/recovery.pub"
    [ "$status" -eq 0 ]
    local base="$CHECKOUT/host-state/maintenance/bundles/op-1-24.04"
    [ -s "$base.bin" ] && [ -s "$base.json" ]
    run grep -c fernet-key-material "$base.bin"
    [ "$output" = 0 ]
    [ "$(jfield phase)" = snapshotting ]
    # Decrypt as the recovery boundary would: unwrap the keys, check the MAC, decrypt, list the manifest.
    python3 - "$base.json" "$base.bin" "$TEST_DIR/recovery.key" "$STUBS/openssl" "$TEST_DIR/out.tgz" <<'PY'
import base64, hashlib, hmac, json, subprocess, sys
header, blob, key, openssl, out = sys.argv[1:]
h = json.load(open(header))
assert h["alg"] == "RSA-OAEP-256+A256CTR+HS256"
wrapped = base64.b64decode(h["wrapped_key"])
keys = subprocess.run([openssl, "pkeyutl", "-decrypt", "-inkey", key, "-pkeyopt", "rsa_padding_mode:oaep",
                       "-pkeyopt", "rsa_oaep_md:sha256", "-pkeyopt", "rsa_mgf1_md:sha256"],
                      input=wrapped, capture_output=True, check=True).stdout
enc, mac = keys[:32], keys[32:]
data = open(blob, "rb").read()
assert hmac.compare_digest(hmac.new(mac, bytes.fromhex(h["iv"]) + data, hashlib.sha256).hexdigest(), h["mac"])
plain = subprocess.run([openssl, "enc", "-d", "-aes-256-ctr", "-K", enc.hex(), "-iv", h["iv"]],
                       input=data, capture_output=True, check=True).stdout
open(out, "wb").write(plain)
names = {f["path"] for f in h["manifest"]}
assert "docker/.env" in names and "docker/certs/tls.crt" in names, names
assert all(len(f["sha256"]) == 64 for f in h["manifest"])
PY
    tar -tzf "$TEST_DIR/out.tgz" | grep -qx 'docker/.env'
}

@test "a bundle without the recovery key or the keyring refuses" {
    step bundle op-1 "$TEST_DIR/missing.pub"
    [ "$status" -eq 3 ]
    printf 'BIOAF_IMAGE_TAG=v1\n' > "$CHECKOUT/docker/.env"
    rm -f "$CHECKOUT/docker/.env"
    [ -x "$STUBS/openssl" ] || skip "needs OpenSSL 3"
    "$STUBS/openssl" genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out "$TEST_DIR/k" 2>/dev/null
    "$STUBS/openssl" pkey -in "$TEST_DIR/k" -pubout -out "$TEST_DIR/k.pub"
    step bundle op-1 "$TEST_DIR/k.pub"
    [ "$status" -eq 3 ]
}

# -- prereq and upgrade -----------------------------------------------------------------------------------

@test "prereq holds the deferred runtime, updates the current release, and asks for a reboot when needed" {
    : > "$ROOT/run/reboot-required"
    step prereq op-1
    [ "$status" -eq 10 ]
    grep -q '^apt-mark hold docker-ce' "$CALL_LOG"
    grep -q 'apt-get -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold dist-upgrade' "$CALL_LOG"
    [ "$(jfield phase)" = prereq_rebooting ]
}

@test "prereq brings the held runtime up to date for this release, so the release upgrader finds nothing pending" {
    # Live 22.04 -> 26.04: between hops the held Docker packages were 22.04 builds with 24.04 builds available,
    # and do-release-upgrade refused ("Please install all available updates for your release").
    step prereq op-1
    [ "$status" -eq 0 ]
    grep -q 'apt-get -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold install --only-upgrade --allow-change-held-packages docker-ce' "$CALL_LOG"
    local install dist
    install="$(grep -n 'install --only-upgrade --allow-change-held-packages' "$CALL_LOG" | head -1 | cut -d: -f1)"
    dist="$(grep -n 'dist-upgrade' "$CALL_LOG" | head -1 | cut -d: -f1)"
    [ "$install" -lt "$dist" ]
    # Upgrading a held package clears its hold (seen live), so the runtime is held again afterwards.
    local rehold
    rehold="$(grep -n '^apt-mark hold .*docker-ce' "$CALL_LOG" | tail -1 | cut -d: -f1)"
    [ "$rehold" -gt "$install" ]
}

@test "prereq without a pending reboot moves straight on" {
    step prereq op-1
    [ "$status" -eq 0 ]
    [ "$(jfield phase)" = prereq_updating ]
}

@test "a failed package update after changes started keeps maintenance and asks for attention" {
    FAKE_APT_STATUS=100 step prereq op-1
    [ "$status" -eq 3 ]
    [ "$(jfield phase)" = failed_after_mutation ]
}

@test "the release upgrade runs non-interactively, keeps modified configuration, then asks for a reboot" {
    step upgrade op-1
    [ "$status" -eq 10 ]
    grep -q '^do-release-upgrade -f DistUpgradeViewNonInteractive' "$CALL_LOG"
    grep -q 'force-confold' "$ROOT/etc/apt/apt.conf.d/99bioaf-release-upgrade"
    [ "$(jfield phase)" = rebooting ]
}

@test "a release-upgrade prompt or a stall pauses for attention and never kills the upgrader" {
    FAKE_UPGRADE_PROMPT=1 step upgrade op-1
    [ "$status" -eq 3 ]
    [ "$(jfield phase)" = paused_needs_attention ]
    [ "$(jfield reason)" = upgrade_prompt ]
    journal set op-1 phase upgrading
    : > "$CALL_LOG"
    FAKE_UPGRADE_SLEEP=6 HM_UPGRADE_STALL_SECONDS=2 step upgrade op-1
    [ "$status" -eq 3 ]
    [ "$(jfield reason)" = upgrade_stalled ]
    run grep -E '^(kill|pkill) ' "$CALL_LOG"
    [ "$status" -ne 0 ]
}

@test "an upgrader error keeps maintenance after the host may have changed" {
    FAKE_UPGRADE_STATUS=1 step upgrade op-1
    [ "$status" -eq 3 ]
    [ "$(jfield phase)" = failed_after_mutation ]
}

@test "the upgrade refuses when the upgrader would not offer LTS releases" {
    printf '[DEFAULT]\nPrompt=never\n' > "$ROOT/etc/update-manager/release-upgrades"
    step upgrade op-1
    [ "$status" -eq 3 ]
    run grep -q do-release-upgrade "$CALL_LOG"
    [ "$status" -ne 0 ]
}

# -- validate, advance, finish ------------------------------------------------------------------------------

quiesced() {
    step quiesce op-1
    journal set op-1 phase rebooting
    : > "$CALL_LOG"
}

@test "validation on the stage's release, with the same store and images, starts bioAF as the operation" {
    quiesced
    os_release 24.04 noble
    step validate op-1
    [ "$status" -eq 0 ]
    grep -qx 'start op=op-1' "$CALL_LOG"
    [ "$(jfield phase)" = stage_complete ]
}

@test "validation on an unexpected release or with Docker down starts nothing" {
    quiesced
    step validate op-1
    [ "$status" -eq 3 ]
    [ "$(jfield reason)" = os_mismatch ]
    run grep -q '^start' "$CALL_LOG"
    [ "$status" -ne 0 ]
    os_release 24.04 noble
    journal set op-1 phase rebooting
    FAKE_DOCKER_ACTIVE=no step validate op-1
    [ "$status" -eq 3 ]
    [ "$(jfield reason)" = docker_unavailable ]
}

@test "validation refuses a changed image store or data-root, or missing pinned images" {
    quiesced
    os_release 24.04 noble
    printf '%s\n' '{"ServerVersion":"29.1.2","Driver":"overlay2","DriverStatus":[],"DockerRootDir":"/var/lib/docker"}' > "$FAKE_STATE/docker-info"
    step validate op-1
    [ "$status" -eq 3 ]
    [ "$(jfield reason)" = image_store_changed ]
    printf '%s\n' '{"ServerVersion":"29.1.2","Driver":"overlayfs","DriverStatus":[["driver-type","io.containerd.snapshotter.v1"]],"DockerRootDir":"/data/docker"}' > "$FAKE_STATE/docker-info"
    journal set op-1 phase rebooting
    step validate op-1
    [ "$(jfield reason)" = data_root_changed ]
    printf '%s\n' '{"ServerVersion":"29.1.2","Driver":"overlayfs","DriverStatus":[["driver-type","io.containerd.snapshotter.v1"]],"DockerRootDir":"/var/lib/docker"}' > "$FAKE_STATE/docker-info"
    journal set op-1 phase rebooting
    FAKE_IMAGES=no step validate op-1
    [ "$(jfield reason)" = pinned_images_missing ]
}

@test "validation re-enables Docker's repository for the new release only" {
    quiesced
    os_release 24.04 noble
    printf '# deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu jammy stable # disabled on upgrade to noble\n' \
        > "$ROOT/etc/apt/sources.list.d/docker.list"
    step validate op-1
    [ "$status" -eq 0 ]
    grep -qx 'deb \[arch=amd64 signed-by=/etc/apt/keyrings/docker.gpg\] https://download.docker.com/linux/ubuntu noble stable' \
        "$ROOT/etc/apt/sources.list.d/docker.list"
}

@test "a failed application start after the upgrade keeps maintenance with services stopped" {
    quiesced
    os_release 24.04 noble
    FAKE_READY=fail step validate op-1
    [ "$status" -eq 3 ]
    [ "$(jfield phase)" = failed_after_mutation ]
    grep -q 'compose .* stop nginx' "$CALL_LOG"
}

@test "advance moves to the next stage, and reports when there is none" {
    journal set op-1 phase stage_complete
    step advance op-1
    [ "$status" -eq 0 ]
    [ "$(jfield stage)" = 26.04 ]
    journal set op-1 phase stage_complete
    step advance op-1
    [ "$status" -eq 3 ]
}

@test "finish restores prior services and holds, reopens admission, and closes the journal" {
    printf 'docker-ce\n' > "$FAKE_STATE/held"
    step quiesce op-1
    step prereq op-1
    : > "$CALL_LOG"
    : > "$ROOT/etc/apt/apt.conf.d/99bioaf-release-upgrade"
    os_release 26.04 resolute
    journal set op-1 stage 26.04
    journal set op-1 phase stage_complete
    step finish op-1 26.04
    [ "$status" -eq 0 ]
    grep -q '^systemctl start apt-daily.timer apt-daily-upgrade.timer bioaf-update-agent' "$CALL_LOG"
    run grep -q 'apt-mark unhold docker-ce$' "$CALL_LOG"
    [ "$status" -ne 0 ]
    grep -q '^apt-mark unhold' "$CALL_LOG"
    [ ! -e "$ROOT/etc/apt/apt.conf.d/99bioaf-release-upgrade" ]
    [ "$(jfield phase)" = completed ]
    [ ! -e "$CHECKOUT/update-gate/work-node-launch.closed" ]
}

@test "finish refuses unless the host is on the requested target with its last stage complete" {
    step quiesce op-1
    : > "$CALL_LOG"
    os_release 24.04 noble
    journal set op-1 stage 24.04
    journal set op-1 phase stage_complete
    step finish op-1 26.04
    [ "$status" -eq 3 ]
    [[ "$output" == *"not on Ubuntu 26.04"* ]]
    [ "$(jfield phase)" = stage_complete ]
    run grep -q 'admission-reopen' "$CALL_LOG"
    [ "$status" -ne 0 ]
    os_release 26.04 resolute
    journal set op-1 stage 26.04
    journal set op-1 phase validating
    step finish op-1 26.04
    [ "$status" -eq 3 ]
    step finish op-1 "26.04; reboot"
    [ "$status" -ne 0 ]
}

@test "refusing after services were stopped starts them again as the operation and restores paused units" {
    step quiesce op-1
    : > "$CALL_LOG"
    step refuse op-1 bundle_unverified
    [ "$status" -eq 0 ]
    grep -qx 'start op=op-1' "$CALL_LOG"
    grep -q '^systemctl start apt-daily.timer apt-daily-upgrade.timer bioaf-update-agent' "$CALL_LOG"
    [ ! -e "$CHECKOUT/host-state/os-upgrade.json" ]
}

@test "refusing before services were stopped does not start anything" {
    : > "$CALL_LOG"
    step refuse op-1 drain_timeout
    [ "$status" -eq 0 ]
    run grep -q '^start' "$CALL_LOG"
    [ "$status" -ne 0 ]
}

@test "apply-pending installs the deferred runtime updates and other pending updates, then asks for a reboot if needed" {
    journal discard op-1
    journal begin op-2 pending_maintenance 22.04 22.04
    step quiesce op-2
    : > "$CALL_LOG"
    : > "$ROOT/run/reboot-required"
    step apply-pending op-2
    [ "$status" -eq 10 ]
    grep -q 'apt-get -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold install --only-upgrade docker-ce' "$CALL_LOG"
    grep -q 'apt-get -y -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold dist-upgrade' "$CALL_LOG"
    [ "$(jfield phase)" = rebooting ]
}

@test "apply-pending failure keeps maintenance for attention" {
    journal discard op-1
    journal begin op-2 pending_maintenance 22.04 22.04
    FAKE_APT_STATUS=100 step apply-pending op-2
    [ "$status" -eq 3 ]
    [ "$(jfield phase)" = failed_after_mutation ]
}

# -- Second hop: holds, restore completion, finish continuation -----------------------------------------------

first_hop_done() {
    # The first hop (22.04 -> 24.04) changed the host and held docker-ce; the second hop has started.
    printf 'docker-ce\n' > "$FAKE_STATE/held"
    journal record op-1 held_packages '["docker-ce"]'
    journal set op-1 phase stage_complete
    journal set op-1 stage 26.04
    os_release 24.04 noble
}

@test "the second hop keeps the holds the first hop made, so finish releases them" {
    first_hop_done
    step quiesce op-1
    step prereq op-1
    [ "$status" -eq 0 ]
    # docker-ce was already held (by the first hop), so this hop did not take a new hold on it before updating,
    # yet the operation still owns it
    local install
    install="$(grep -n 'install --only-upgrade' "$CALL_LOG" | head -1 | cut -d: -f1)"
    run sh -c "head -n $((install - 1)) '$CALL_LOG' | grep -q 'apt-mark hold.* docker-ce '"
    [ "$status" -ne 0 ]
    [[ "$(jfield held_packages)" == '["docker-ce", '* ]]
    # The first hop's held runtime is still brought up to date for the release this hop starts from.
    grep -q 'install --only-upgrade --allow-change-held-packages docker-ce' "$CALL_LOG"
}

@test "restoring the second hop's recovery point finishes as restored even though the first hop changed the host" {
    first_hop_done
    step quiesce op-1
    journal set op-1 phase snapshotting
    : > "$CALL_LOG"
    step restored op-1
    [ "$status" -eq 0 ]
    grep -qx 'start op=op-1' "$CALL_LOG"
    grep -q 'admission-reopen' "$CALL_LOG"
    grep -q '^apt-mark unhold docker-ce' "$CALL_LOG"
    [ "$(jfield phase)" = completed ]
    [ "$(jfield reason)" = restored ]
    step restored op-1
    [ "$status" -eq 0 ]
}

@test "restore completion refuses a host that is not on the recovery point's release" {
    first_hop_done
    step quiesce op-1
    os_release 26.04 resolute
    : > "$CALL_LOG"
    step restored op-1
    [ "$status" -eq 3 ]
    run grep -q '^start' "$CALL_LOG"
    [ "$status" -ne 0 ]
    [ "$(jfield phase)" != completed ]
}

@test "finish continues after a transient failure and is safe to repeat" {
    step quiesce op-1
    os_release 26.04 resolute
    journal set op-1 stage 26.04
    journal set op-1 phase stage_complete
    FAKE_ADMISSION=fail step finish op-1 26.04
    [ "$status" -eq 3 ]
    [ "$(jfield phase)" = finishing ]
    step finish op-1 26.04
    [ "$status" -eq 0 ]
    [ "$(jfield phase)" = completed ]
    step finish op-1 26.04
    [ "$status" -eq 0 ]
}

@test "restore completion runs the same data checks as upgrade validation before starting anything" {
    first_hop_done
    step quiesce op-1
    : > "$CALL_LOG"
    printf '%s\n' '{"ServerVersion":"29.1.2","Driver":"overlay2","DriverStatus":[],"DockerRootDir":"/var/lib/docker"}' > "$FAKE_STATE/docker-info"
    step restored op-1
    [ "$status" -eq 3 ]
    [ "$(jfield reason)" = image_store_changed ]
    printf '%s\n' '{"ServerVersion":"29.1.2","Driver":"overlayfs","DriverStatus":[["driver-type","io.containerd.snapshotter.v1"]],"DockerRootDir":"/data/docker"}' > "$FAKE_STATE/docker-info"
    step restored op-1
    [ "$(jfield reason)" = data_root_changed ]
    printf '%s\n' '{"ServerVersion":"29.1.2","Driver":"overlayfs","DriverStatus":[["driver-type","io.containerd.snapshotter.v1"]],"DockerRootDir":"/var/lib/docker"}' > "$FAKE_STATE/docker-info"
    FAKE_IMAGES=no step restored op-1
    [ "$(jfield reason)" = pinned_images_missing ]
    run grep -qE '^start|admission-reopen' "$CALL_LOG"
    [ "$status" -ne 0 ]
    [ "$(jfield phase)" != completed ]
    step restored op-1
    [ "$status" -eq 0 ]
    [ "$(jfield phase)" = completed ]
}

@test "validation and restore never replace a Docker source bioAF does not manage, and never add one" {
    quiesced
    os_release 24.04 noble
    printf 'deb [signed-by=/etc/apt/keyrings/corp.gpg] https://mirror.corp.example/docker noble stable\n' \
        > "$ROOT/etc/apt/sources.list.d/docker.list"
    step validate op-1
    [ "$status" -eq 0 ]
    grep -qx 'deb \[signed-by=/etc/apt/keyrings/corp.gpg\] https://mirror.corp.example/docker noble stable' \
        "$ROOT/etc/apt/sources.list.d/docker.list"
    rm "$ROOT/etc/apt/sources.list.d/docker.list"
    journal set op-1 phase rebooting
    step validate op-1
    [ "$status" -eq 0 ]
    [ ! -e "$ROOT/etc/apt/sources.list.d/docker.list" ]
}

@test "restore leaves an organization's Docker source as the recovery point had it" {
    first_hop_done
    step quiesce op-1
    printf 'deb [signed-by=/etc/apt/keyrings/corp.gpg] https://mirror.corp.example/docker noble stable\n' \
        > "$ROOT/etc/apt/sources.list.d/docker.list"
    step restored op-1
    [ "$status" -eq 0 ]
    grep -q 'mirror.corp.example' "$ROOT/etc/apt/sources.list.d/docker.list"
}

# -- Evidence: bioAF serves what it served before maintenance --------------------------------------------------

@test "quiesce records bioAF's data evidence and the host's identity before stopping anything" {
    step quiesce op-1
    [ "$status" -eq 0 ]
    [[ "$(jfield evidence)" == *'"samples"'* ]]
    [[ "$(jfield host_evidence)" == *'"ssh_host_keys": "'[0-9a-f]* ]]
    [[ "$(jfield host_evidence)" == *'"certificate": "'[0-9a-f]* ]]
}

@test "quiesce refuses when the evidence cannot be recorded, before the recovery point, so refuse restarts bioAF" {
    : > "$CALL_LOG"
    FAKE_EVIDENCE_CAPTURE=fail step quiesce op-1
    [ "$status" -eq 3 ]
    run grep -q 'compose .* stop db' "$CALL_LOG"
    [ "$status" -ne 0 ]
    [ "$(jfield phase)" = quiescing ]
    : > "$CALL_LOG"
    step refuse op-1 evidence_unavailable
    [ "$status" -eq 0 ]
    grep -qx 'start op=op-1' "$CALL_LOG"
}

@test "validation stops bioAF again when its data differs from before the upgrade" {
    quiesced
    os_release 24.04 noble
    FAKE_EVIDENCE=differs step validate op-1
    [ "$status" -eq 3 ]
    [ "$(jfield reason)" = evidence_mismatch ]
    [[ "$output" == *"tables:samples"* ]]
    grep -q 'compose .* stop nginx' "$CALL_LOG"
    [ "$(jfield phase)" = failed_after_mutation ]
    run grep -q 'admission-reopen' "$CALL_LOG"
    [ "$status" -ne 0 ]
}

@test "validation stops bioAF again when the SSH host keys or the served certificate changed" {
    quiesced
    os_release 24.04 noble
    printf 'ssh-ed25519 AAAAother\n' > "$ROOT/etc/ssh/ssh_host_ed25519_key.pub"
    step validate op-1
    [ "$status" -eq 3 ]
    [ "$(jfield reason)" = evidence_mismatch ]
    [[ "$output" == *"ssh_host_keys"* ]]
    printf 'ssh-ed25519 AAAAhostkey\n' > "$ROOT/etc/ssh/ssh_host_ed25519_key.pub"
    journal set op-1 phase rebooting
    FAKE_TLS=wrong step validate op-1
    [ "$status" -eq 3 ]
    [[ "$output" == *"certificate"* ]]
    journal set op-1 phase rebooting
    step validate op-1
    [ "$status" -eq 0 ]
}

@test "restore completion compares the same evidence before reopening admission" {
    first_hop_done
    step quiesce op-1
    : > "$CALL_LOG"
    FAKE_EVIDENCE=differs step restored op-1
    [ "$status" -eq 3 ]
    [ "$(jfield reason)" = evidence_mismatch ]
    run grep -q 'admission-reopen' "$CALL_LOG"
    [ "$status" -ne 0 ]
}

@test "evidence is captured with only the database running, after the backup, before the recovery point" {
    : > "$CALL_LOG"
    step quiesce op-1
    [ "$status" -eq 0 ]
    local stop_backend capture backup stop_db
    stop_backend="$(grep -n 'compose .* stop backend' "$CALL_LOG" | head -n 1 | cut -d: -f1)"
    capture="$(grep -n 'run --rm --no-deps -T backend python -m app.cli.host_maintenance evidence ' "$CALL_LOG" | head -n 1 | cut -d: -f1)"
    stop_db="$(grep -n 'compose .* stop db' "$CALL_LOG" | head -n 1 | cut -d: -f1)"
    [ -n "$stop_backend" ] && [ -n "$capture" ] && [ -n "$stop_db" ]
    [ "$stop_backend" -lt "$capture" ] && [ "$capture" -lt "$stop_db" ]
    run grep -q 'exec -T backend python -m app.cli.host_maintenance evidence ' "$CALL_LOG"
    [ "$status" -ne 0 ]
}

@test "validation compares the evidence before bioAF serves anyone" {
    quiesced
    os_release 24.04 noble
    step validate op-1
    [ "$status" -eq 0 ]
    local compare start
    compare="$(grep -n 'run --rm --no-deps -T backend python -m app.cli.host_maintenance evidence-compare' "$CALL_LOG" | head -n 1 | cut -d: -f1)"
    start="$(grep -n '^start op=op-1' "$CALL_LOG" | head -n 1 | cut -d: -f1)"
    [ -n "$compare" ] && [ -n "$start" ] && [ "$compare" -lt "$start" ]
    grep -q 'compose .* up -d db' "$CALL_LOG"
}

@test "a data mismatch found before serving never starts bioAF" {
    quiesced
    os_release 24.04 noble
    FAKE_EVIDENCE=differs step validate op-1
    [ "$status" -eq 3 ]
    run grep -q '^start op=' "$CALL_LOG"
    [ "$status" -ne 0 ]
}

@test "the certificate checked is the one the installer and nginx use" {
    quiesced
    os_release 24.04 noble
    printf 'other\n' > "$CHECKOUT/docker/certs/server.crt"
    step validate op-1
    [ "$status" -eq 0 ]
    journal set op-1 phase rebooting
    printf 'renewed\n' > "$CHECKOUT/docker/certs/tls.crt"
    step validate op-1
    [ "$status" -eq 3 ]
    [[ "$output" == *"certificate"* ]]
}

# -- Verified shutdown and refusal after a completed stage ----------------------------------------------------

@test "quiesce refuses when a service did not stop, before the backup or the evidence" {
    : > "$CALL_LOG"
    FAKE_STILL_RUNNING=backend step quiesce op-1
    [ "$status" -eq 3 ]
    [[ "$output" == *"did not stop"* ]]
    run grep -qE 'evidence |pg_dump' "$CALL_LOG"
    [ "$status" -ne 0 ]
    [ ! -e "$CHECKOUT/backups/bioaf_pre_maintenance_op-1_24.04.sql.gz" ]
}

@test "refusing the second hop before it changes anything keeps the first hop and closes the operation" {
    first_hop_done
    os_release 24.04 noble
    FAKE_BACKUP=fail step quiesce op-1
    [ "$status" -eq 3 ]
    : > "$CALL_LOG"
    step refuse op-1 backup_failed
    [ "$status" -eq 0 ]
    grep -qx 'start op=op-1' "$CALL_LOG"
    grep -q 'admission-reopen' "$CALL_LOG"
    grep -q '^apt-mark unhold docker-ce' "$CALL_LOG"
    [ "$(jfield phase)" = completed ]
    [ "$(jfield reason)" = backup_failed ]
    step refuse op-1 backup_failed
    [ "$status" -eq 0 ]
}

@test "refusing while the host may be part-way through a change keeps maintenance and admission closed" {
    step quiesce op-1
    journal set op-1 phase upgrading
    : > "$CALL_LOG"
    step refuse op-1 bundle_unverified
    [ "$status" -eq 3 ]
    run grep -qE '^start|admission-reopen' "$CALL_LOG"
    [ "$status" -ne 0 ]
    [ "$(jfield phase)" = upgrading ]
}

@test "quiesce refuses when it cannot tell whether a service stopped" {
    : > "$CALL_LOG"
    FAKE_PS_FAIL=1 step quiesce op-1
    [ "$status" -eq 3 ]
    run grep -qE 'evidence |pg_dump' "$CALL_LOG"
    [ "$status" -ne 0 ]
}

@test "refusal reopens work only once bioAF is ready, on every path" {
    # After services were stopped for the recovery point.
    step quiesce op-1
    : > "$CALL_LOG"
    FAKE_READY=fail step refuse op-1 bundle_unverified
    [ "$status" -eq 3 ]
    run grep -q 'admission-reopen' "$CALL_LOG"
    [ "$status" -ne 0 ]
    [ -e "$CHECKOUT/host-state/os-upgrade.json" ]
    step refuse op-1 bundle_unverified
    [ "$status" -eq 0 ]
    # Before anything stopped (a drain that did not settle).
    journal begin op-2 os_upgrade 26.04 24.04,26.04
    journal set op-2 phase draining
    : > "$CALL_LOG"
    FAKE_READY=fail step refuse op-2 work_still_running
    [ "$status" -eq 3 ]
    run grep -q 'admission-reopen' "$CALL_LOG"
    [ "$status" -ne 0 ]
}

@test "validation restores bioAF's Docker source after the upgrader disabled it as docker.list.disabled" {
    # Exactly what do-release-upgrade 24.04 -> 26.04 left on a live host.
    quiesced
    os_release 26.04 resolute
    journal set op-1 stage 26.04
    journal set op-1 phase rebooting
    rm -f "$ROOT/etc/apt/sources.list.d/docker.list"
    cat > "$ROOT/etc/apt/sources.list.d/docker.list.disabled" <<'SRC'
# This file could not be automatically migrated to a .sources file during the upgrade.
# Please see sources.list(5) (or https://manpages.ubuntu.com/manpages/man5/sources.list.5.html)
# for details on how to migrate manually.

# deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu noble stable
SRC
    step validate op-1
    [ "$status" -eq 0 ]
    grep -qx 'deb \[arch=amd64 signed-by=/etc/apt/keyrings/docker.gpg\] https://download.docker.com/linux/ubuntu resolute stable' \
        "$ROOT/etc/apt/sources.list.d/docker.list"
    [ ! -e "$ROOT/etc/apt/sources.list.d/docker.list.disabled" ]
}

@test "validation restores bioAF's Docker source after the upgrader removed it, keeping only docker.list.distUpgrade" {
    # Exactly what do-release-upgrade 22.04 -> 24.04 left on a live host: no docker.list, no .sources for
    # Docker, only the upgrader's backup of the original line.
    quiesced
    os_release 24.04 noble
    journal set op-1 stage 24.04
    journal set op-1 phase rebooting
    rm -f "$ROOT/etc/apt/sources.list.d/docker.list"
    printf 'deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu jammy stable\n' \
        > "$ROOT/etc/apt/sources.list.d/docker.list.distUpgrade"
    step validate op-1
    [ "$status" -eq 0 ]
    grep -qx 'deb \[arch=amd64 signed-by=/etc/apt/keyrings/docker.gpg\] https://download.docker.com/linux/ubuntu noble stable' \
        "$ROOT/etc/apt/sources.list.d/docker.list"
}

@test "an organization's Docker source the upgrader removed, kept only as docker.list.distUpgrade, is not replaced" {
    quiesced
    os_release 24.04 noble
    journal set op-1 stage 24.04
    journal set op-1 phase rebooting
    rm -f "$ROOT/etc/apt/sources.list.d/docker.list"
    printf 'deb https://mirror.corp.example/docker jammy stable\n' \
        > "$ROOT/etc/apt/sources.list.d/docker.list.distUpgrade"
    step validate op-1
    [ "$status" -eq 0 ]
    [ ! -e "$ROOT/etc/apt/sources.list.d/docker.list" ]
    grep -q mirror.corp.example "$ROOT/etc/apt/sources.list.d/docker.list.distUpgrade"
}

@test "an organization's Docker source disabled by the upgrader, or in deb822 form, is left alone" {
    quiesced
    os_release 26.04 resolute
    journal set op-1 stage 26.04
    journal set op-1 phase rebooting
    rm -f "$ROOT/etc/apt/sources.list.d/docker.list"
    printf '# This file could not be automatically migrated to a .sources file during the upgrade.\n\n# deb https://mirror.corp.example/docker noble stable\n' \
        > "$ROOT/etc/apt/sources.list.d/docker.list.disabled"
    step validate op-1
    [ "$status" -eq 0 ]
    [ ! -e "$ROOT/etc/apt/sources.list.d/docker.list" ]
    grep -q mirror.corp.example "$ROOT/etc/apt/sources.list.d/docker.list.disabled"
}

@test "the status published at the end shows the operation's final state, not a step in progress" {
    step quiesce op-1
    os_release 26.04 resolute
    journal set op-1 stage 26.04
    journal set op-1 phase stage_complete
    step finish op-1 26.04
    [ "$status" -eq 0 ]
    python3 -c 'import json,sys; m=json.load(open(sys.argv[1]))["maintenance"]["operation"]; assert m["phase"] == "completed", m' \
        "$CHECKOUT/update-status/host-os.json"
}

@test "quiesce refuses when the package lock check cannot run" {
    # Unknown is not idle: without the privileged probe, nothing shows apt or dpkg is not changing packages.
    stub sudo 'if [ "$1" = -n ]; then shift; fi; [ "$1" = python3 ] && exit 1; "$@"'
    HM_APT_WAIT_SECONDS=2 step quiesce op-1
    [ "$status" -eq 3 ]
    [[ "$output" == *"could not be checked"* ]]
    run grep -E 'compose .* stop' "$CALL_LOG"
    [ "$status" -ne 0 ]
}

@test "quiesce refuses when a package lock cannot be opened" {
    [ "$(id -u)" -ne 0 ] || skip "file permissions do not bind root"
    mkdir -p "$ROOT/var/lib/dpkg"
    : > "$ROOT/var/lib/dpkg/lock-frontend"
    chmod 000 "$ROOT/var/lib/dpkg/lock-frontend"
    HM_APT_WAIT_SECONDS=2 step quiesce op-1
    chmod 644 "$ROOT/var/lib/dpkg/lock-frontend"
    [ "$status" -eq 3 ]
    [[ "$output" == *"could not be checked"* ]]
}

@test "a stale bioAF backup does not outrank an organization's active Docker source" {
    quiesced
    os_release 24.04 noble
    journal set op-1 stage 24.04
    journal set op-1 phase rebooting
    rm -f "$ROOT/etc/apt/sources.list.d/docker.list"
    printf 'deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu jammy stable\n' \
        > "$ROOT/etc/apt/sources.list.d/docker.list.distUpgrade"
    printf 'Types: deb\nURIs: https://mirror.corp.example/docker\nSuites: noble\nComponents: stable\n' \
        > "$ROOT/etc/apt/sources.list.d/corp-docker.sources"
    step validate op-1
    [ "$status" -eq 0 ]
    [ ! -e "$ROOT/etc/apt/sources.list.d/docker.list" ]
}

@test "an organization's Docker line in another .list file also makes the source the organization's" {
    quiesced
    os_release 24.04 noble
    journal set op-1 stage 24.04
    journal set op-1 phase rebooting
    rm -f "$ROOT/etc/apt/sources.list.d/docker.list"
    printf 'deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu jammy stable\n' \
        > "$ROOT/etc/apt/sources.list.d/docker.list.distUpgrade"
    printf 'deb https://mirror.corp.example/docker noble stable\n' > "$ROOT/etc/apt/sources.list.d/corp.list"
    step validate op-1
    [ "$status" -eq 0 ]
    [ ! -e "$ROOT/etc/apt/sources.list.d/docker.list" ]
}

@test "a disabled deb822 file naming Docker is not an active source" {
    # The 22.04 -> 24.04 upgrader leaves disabled .sources files behind for other repositories.
    quiesced
    os_release 24.04 noble
    journal set op-1 stage 24.04
    journal set op-1 phase rebooting
    rm -f "$ROOT/etc/apt/sources.list.d/docker.list"
    printf 'deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu jammy stable\n' \
        > "$ROOT/etc/apt/sources.list.d/docker.list.distUpgrade"
    printf 'Enabled: no\nTypes: deb\nURIs: https://mirror.corp.example/docker\nSuites: jammy\nComponents: stable\n' \
        > "$ROOT/etc/apt/sources.list.d/old-docker.sources"
    step validate op-1
    [ "$status" -eq 0 ]
    grep -q 'download.docker.com/linux/ubuntu noble stable' "$ROOT/etc/apt/sources.list.d/docker.list"
}

@test "an enabled Docker entry in a deb822 file that also has a disabled entry is the organization's" {
    # Each Deb822 entry is enabled or disabled on its own; one disabled entry does not disable the file.
    quiesced
    os_release 24.04 noble
    journal set op-1 stage 24.04
    journal set op-1 phase rebooting
    rm -f "$ROOT/etc/apt/sources.list.d/docker.list"
    printf 'deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu jammy stable\n' \
        > "$ROOT/etc/apt/sources.list.d/docker.list.distUpgrade"
    printf 'Enabled: no\nTypes: deb\nURIs: https://mirror.corp.example/other\nSuites: jammy\nComponents: main\n\nTypes: deb\nURIs: https://mirror.corp.example/docker\nSuites: noble\nComponents: stable\n' \
        > "$ROOT/etc/apt/sources.list.d/corp.sources"
    step validate op-1
    [ "$status" -eq 0 ]
    [ ! -e "$ROOT/etc/apt/sources.list.d/docker.list" ]
}

@test "a disabled Docker entry beside an enabled unrelated entry is not an active Docker source" {
    quiesced
    os_release 24.04 noble
    journal set op-1 stage 24.04
    journal set op-1 phase rebooting
    rm -f "$ROOT/etc/apt/sources.list.d/docker.list"
    printf 'deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu jammy stable\n' \
        > "$ROOT/etc/apt/sources.list.d/docker.list.distUpgrade"
    printf 'Types: deb\nURIs: https://mirror.corp.example/other\nSuites: noble\nComponents: main\n\nenabled: No\nTypes: deb\nURIs: https://mirror.corp.example/docker\nSuites: jammy\nComponents: stable\n' \
        > "$ROOT/etc/apt/sources.list.d/corp.sources"
    step validate op-1
    [ "$status" -eq 0 ]
    grep -q 'download.docker.com/linux/ubuntu noble stable' "$ROOT/etc/apt/sources.list.d/docker.list"
}

@test "a commented-out Docker mention in an enabled deb822 entry is not an active Docker source" {
    quiesced
    os_release 24.04 noble
    journal set op-1 stage 24.04
    journal set op-1 phase rebooting
    rm -f "$ROOT/etc/apt/sources.list.d/docker.list"
    printf 'deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu jammy stable\n' \
        > "$ROOT/etc/apt/sources.list.d/docker.list.distUpgrade"
    printf '# formerly https://mirror.corp.example/docker\nTypes: deb\nURIs: https://mirror.corp.example/other\nSuites: noble\nComponents: main\n' \
        > "$ROOT/etc/apt/sources.list.d/corp.sources"
    step validate op-1
    [ "$status" -eq 0 ]
    grep -q 'download.docker.com/linux/ubuntu noble stable' "$ROOT/etc/apt/sources.list.d/docker.list"
}

# -- image store that cannot be established (dec-sec step 01: one strict shared classifier) -----------------

@test "quiesce refuses an unrecognized Docker image store before stopping anything" {
    # Unknown is not classic: validation could not prove the store was preserved, so nothing may change.
    printf '%s\n' '{"ServerVersion":"29.1.2","Driver":"overlayfs","DriverStatus":[],"DockerRootDir":"/var/lib/docker"}' > "$FAKE_STATE/docker-info"
    : > "$CALL_LOG"
    step quiesce op-1
    [ "$status" -eq 3 ]
    [[ "$output" == *"image store"* ]]
    run grep -E 'compose .* stop|systemctl stop' "$CALL_LOG"
    [ "$status" -ne 0 ]
    [ ! -e "$CHECKOUT/backups/bioaf_pre_maintenance_op-1_24.04.sql.gz" ]
    [ "$(jfield image_store)" = None ]
}

@test "quiesce refuses when Docker does not answer, before stopping anything" {
    printf 'not json\n' > "$FAKE_STATE/docker-info"
    : > "$CALL_LOG"
    step quiesce op-1
    [ "$status" -eq 3 ]
    [[ "$output" == *"Docker"* ]]
    run grep -E 'compose .* stop|systemctl stop' "$CALL_LOG"
    [ "$status" -ne 0 ]
}

@test "validation does not start bioAF when the image store after the change is unrecognized" {
    quiesced
    os_release 24.04 noble
    printf '%s\n' '{"ServerVersion":"29.1.2","Driver":"overlayfs","DriverStatus":[],"DockerRootDir":"/var/lib/docker"}' > "$FAKE_STATE/docker-info"
    step validate op-1
    [ "$status" -eq 3 ]
    [ "$(jfield reason)" = image_store_unknown ]
    [ "$(jfield image_store)" = containerd ]
    run grep -q '^start ' "$CALL_LOG"
    [ "$status" -ne 0 ]
}

@test "validation does not treat two unknown image stores as preserved" {
    quiesced
    os_release 24.04 noble
    journal set op-1 image_store unknown
    printf '%s\n' '{"ServerVersion":"29.1.2","Driver":"overlayfs","DriverStatus":[],"DockerRootDir":"/var/lib/docker"}' > "$FAKE_STATE/docker-info"
    step validate op-1
    [ "$status" -eq 3 ]
    [ "$(jfield reason)" = image_store_unknown ]
    run grep -q '^start ' "$CALL_LOG"
    [ "$status" -ne 0 ]
}

@test "validation does not start bioAF when no image store was recorded before the change" {
    # A journal from before quiesce refused an unreadable Docker has no store to compare against.
    quiesced
    os_release 24.04 noble
    python3 -c 'import json,sys; p=sys.argv[1]; d=json.load(open(p)); d.pop("image_store", None); json.dump(d, open(p, "w"))' \
        "$CHECKOUT/host-state/os-upgrade.json"
    step validate op-1
    [ "$status" -eq 3 ]
    [ "$(jfield reason)" = image_store_unknown ]
}

@test "a store recorded as classic by an older release still validates against a recognized classic store" {
    printf '%s\n' '{"ServerVersion":"27.5.1","Driver":"overlay2","DriverStatus":[["Backing Filesystem","extfs"]],"DockerRootDir":"/var/lib/docker"}' > "$FAKE_STATE/docker-info"
    quiesced
    [ "$(jfield image_store)" = classic ]
    os_release 24.04 noble
    step validate op-1
    [ "$status" -eq 0 ]
    grep -qx 'start op=op-1' "$CALL_LOG"
    [ "$(jfield phase)" = stage_complete ]
}

@test "restore completion does not start bioAF on an unrecognized image store" {
    first_hop_done
    step quiesce op-1
    : > "$CALL_LOG"
    printf '%s\n' '{"ServerVersion":"29.1.2","Driver":"overlayfs","DriverStatus":[],"DockerRootDir":"/var/lib/docker"}' > "$FAKE_STATE/docker-info"
    step restored op-1
    [ "$status" -eq 3 ]
    [ "$(jfield reason)" = image_store_unknown ]
}
