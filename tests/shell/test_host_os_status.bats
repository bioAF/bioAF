#!/usr/bin/env bats
# shellcheck disable=SC2016  # stub bodies are single-quoted on purpose: they expand when the stub runs
# Host OS status (dec-sec step 00): scripts/host_os_status.py, run by `./bioaf host-os status --json`.
# Read-only and bounded: it reports the release, support window, upgrade eligibility, pending security
# and deferred runtime updates, reboot and restart needs, the Docker runtime and image store, update
# ownership and maintenance state. Anything it cannot observe is reported as unknown, never as healthy.
# The host is a fake root directory plus stub commands; nothing here reads the real machine.

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"

setup() {
    TEST_DIR="$(mktemp -d)"
    ROOT="$TEST_DIR/root"
    STATE="$TEST_DIR/host-state"
    STUBS="$TEST_DIR/bin"
    export CALL_LOG="$TEST_DIR/calls.log"
    mkdir -p "$ROOT/etc" "$ROOT/run" "$STATE" "$STUBS"
    # A supported python3 (3.10+) ahead of the system one, which ./bioaf's host check requires.
    ln -s "$(command -v python3)" "$STUBS/python3"
    : > "$CALL_LOG"
    os_release ubuntu 22.04 jammy

    # Each stub logs its arguments. FAKE_<TOOL>_STATUS makes it fail; FAKE_<TOOL>_SLEEP makes it hang.
    stub uname 'echo 6.8.0-1015-gcp'
    stub dpkg 'echo "${FAKE_ARCH:-amd64}"'
    stub apt-get 'cat "$FAKE_APT_SIM" 2>/dev/null'
    stub sudo '[ "$1" = "-n" ] || exit 99; shift; [ "${FAKE_SUDO:-ok}" = ok ] || exit 1; "$@"'
    stub needrestart 'printf "%s\n" ${FAKE_NEEDRESTART:-}'
    stub systemctl 'echo "Result=success"; echo "ExecMainExitTimestamp=${FAKE_UU_AT:-Fri 2026-12-04 06:12:01 UTC}"'
    stub docker 'case "$*" in
        "info --format {{json .}}") cat "$FAKE_DOCKER_INFO_FILE" ;;
        "version --format {{.Server.APIVersion}}") echo 1.52 ;;
        "compose version --short") echo 2.40.3 ;;
    esac'
    export FAKE_DOCKER_INFO_FILE="$TEST_DIR/docker-info.json"
    printf '%s\n' '{"ServerVersion":"29.1.2","Driver":"overlayfs","DriverStatus":[["driver-type","io.containerd.snapshotter.v1"]],"DockerRootDir":"/var/lib/docker"}' > "$FAKE_DOCKER_INFO_FILE"
    FAKE_APT_SIM="$TEST_DIR/apt-sim"
    export FAKE_APT_SIM
    : > "$FAKE_APT_SIM"
}

teardown() {
    rm -rf "$TEST_DIR"
}

stub() {
    printf '#!/usr/bin/env bash\necho "%s $*" >> "$CALL_LOG"\n[ "${FAKE_%s_SLEEP:-0}" = 0 ] || sleep "${FAKE_%s_SLEEP}"\n[ "${FAKE_%s_STATUS:-0}" = 0 ] || exit "${FAKE_%s_STATUS}"\n%s\n' \
        "$1" "$(upper "$1")" "$(upper "$1")" "$(upper "$1")" "$(upper "$1")" "$2" > "$STUBS/$1"
    chmod +x "$STUBS/$1"
}

upper() { printf '%s' "$1" | tr 'a-z-' 'A-Z_'; }

os_release() {
    printf 'ID=%s\nVERSION_ID="%s"\nVERSION_CODENAME=%s\n' "$1" "$2" "$3" > "$ROOT/etc/os-release"
}

# status: run the report against the fake host; TODAY pins the date used for support windows.
status() {
    run env PATH="$STUBS:/usr/bin:/bin" BIOAF_HOST_ROOT="$ROOT" BIOAF_HOST_TODAY="${TODAY:-2026-12-06}" \
        python3 -I "$REPO/scripts/host_os_status.py" --state-dir "$STATE" \
        --policy "$(policy_json)"
}

policy_json() {
    bash -c "source '$REPO/installer/host_os_policy.sh'; host_os_policy_json"
}

field() { printf '%s' "$output" | python3 -c "import json,sys; d=json.load(sys.stdin); v=d
for k in sys.argv[1].split('.'):
    v=v[k] if not isinstance(v,list) else v[int(k)]
print(json.dumps(v) if isinstance(v,(dict,list)) else v)" "$1"; }

@test "a 22.04 host reports its release, kernel, support end, and the adjacent upgrade" {
    TODAY=2026-06-01 status
    [ "$status" -eq 0 ]
    [ "$(field schema)" = 1 ]
    [ "$(field os.id)" = ubuntu ]
    [ "$(field os.version)" = 22.04 ]
    [ "$(field os.codename)" = jammy ]
    [ "$(field os.kernel)" = 6.8.0-1015-gcp ]
    [ "$(field os.architecture)" = amd64 ]
    [ "$(field os.support_end)" = 2027-05-31 ]
    [ "$(field os.support_state)" = supported ]
    [ "$(field eligibility.state)" = upgrade_available ]
    [ "$(field eligibility.next_target)" = 24.04 ]
}

@test "24.04 upgrades to 26.04, and 26.04 is current" {
    os_release ubuntu 24.04 noble
    status
    [ "$(field eligibility.state)" = upgrade_available ]
    [ "$(field eligibility.next_target)" = 26.04 ]
    os_release ubuntu 26.04 resolute
    status
    [ "$(field eligibility.state)" = current ]
    [ "$(field eligibility.next_target)" = None ]
}

@test "support is ending within 180 days, and ended after the published date" {
    TODAY=2026-12-03 status
    [ "$(field os.support_state)" = ending_soon ]
    TODAY=2027-06-01 status
    [ "$(field os.support_state)" = ended ]
    TODAY=2026-06-01 status
    [ "$(field os.support_state)" = supported ]
}

@test "unsupported releases, other distributions and other architectures are named, not offered an upgrade" {
    os_release ubuntu 20.04 focal
    status
    [ "$(field eligibility.state)" = unsupported_release ]
    [ "$(field os.support_state)" = unknown ]
    os_release debian 12 bookworm
    status
    [ "$(field eligibility.state)" = not_ubuntu ]
    os_release ubuntu 24.04 noble
    FAKE_ARCH=arm64 status
    [ "$(field eligibility.state)" = unsupported_architecture ]
    [ "$(field eligibility.next_target)" = None ]
}

@test "a missing or unreadable os-release is unknown, not healthy" {
    rm "$ROOT/etc/os-release"
    status
    [ "$status" -eq 0 ]
    [ "$(field eligibility.state)" = unknown ]
    [ "$(field os.support_state)" = unknown ]
    [[ "$(field errors)" == *os_release_unreadable* ]]
}

@test "pending security updates and deferred runtime updates come from an APT simulation" {
    cat > "$FAKE_APT_SIM" <<'SIM'
Inst libssl3 [3.0.2-0ubuntu1.18] (3.0.2-0ubuntu1.19 Ubuntu:22.04/jammy-security [amd64])
Inst openssh-server [1:8.9p1-3ubuntu0.10] (1:8.9p1-3ubuntu0.11 Ubuntu:22.04/jammy-updates [amd64])
Inst docker-ce [5:29.1.2-1~ubuntu.22.04~jammy] (5:29.1.3-1~ubuntu.22.04~jammy Docker CE:jammy [amd64])
Inst containerd.io [2.2.0-1] (2.2.1-1 Docker CE:jammy [amd64])
Conf libssl3 (3.0.2-0ubuntu1.19 Ubuntu:22.04/jammy-security [amd64])
SIM
    status
    [ "$(field updates.security_pending)" = 1 ]
    [ "$(field updates.other_pending)" = 1 ]
    [ "$(field updates.deferred_pending)" = '["containerd.io", "docker-ce"]' ]
    grep -q '^apt-get -s ' "$CALL_LOG"
    run grep -E '^apt-get (install|upgrade|dist-upgrade|update)' "$CALL_LOG"
    [ "$status" -ne 0 ]
}

@test "a failed APT simulation leaves update counts unknown" {
    FAKE_APT_GET_STATUS=100 status
    [ "$status" -eq 0 ]
    [ "$(field updates.security_pending)" = None ]
    [[ "$(field errors)" == *apt_simulation_failed* ]]
}

@test "a required reboot names the packages that need it" {
    : > "$ROOT/run/reboot-required"
    printf 'linux-image-6.8.0-1016-gcp\nlibc6\n' > "$ROOT/run/reboot-required.pkgs"
    status
    [ "$(field updates.reboot_required)" = True ]
    [ "$(field updates.reboot_packages)" = '["libc6", "linux-image-6.8.0-1016-gcp"]' ]
    rm "$ROOT/run/reboot-required" "$ROOT/run/reboot-required.pkgs"
    status
    [ "$(field updates.reboot_required)" = False ]
}

@test "services needing a restart come from needrestart in list-only batch mode, through non-interactive sudo" {
    FAKE_NEEDRESTART="NEEDRESTART-VER:3.6 NEEDRESTART-SVC:docker.service NEEDRESTART-SVC:ssh.service" status
    [ "$(field updates.restart_services)" = '["docker.service", "ssh.service"]' ]
    grep -q '^sudo -n needrestart -b -r l' "$CALL_LOG"
}

@test "without non-interactive sudo, root-only fields are unknown and nothing prompts" {
    FAKE_SUDO=denied status
    [ "$status" -eq 0 ]
    [ "$(field updates.restart_services)" = None ]
    [[ "$(field errors)" == *needrestart_unavailable* ]]
    run grep -E '^sudo [^-]|^sudo -[^n]' "$CALL_LOG"
    [ "$status" -ne 0 ]
}

@test "the Docker runtime reports Engine, API, Compose, data-root and the containerd image store" {
    status
    [ "$(field runtime.engine)" = 29.1.2 ]
    [ "$(field runtime.api)" = 1.52 ]
    [ "$(field runtime.compose)" = 2.40.3 ]
    [ "$(field runtime.data_root)" = /var/lib/docker ]
    [ "$(field runtime.image_store)" = containerd ]
}

@test "a classic overlay2 store is reported as classic" {
    printf '%s\n' '{"ServerVersion":"27.5.1","Driver":"overlay2","DriverStatus":[["Backing Filesystem","extfs"]],"DockerRootDir":"/var/lib/docker"}' > "$FAKE_DOCKER_INFO_FILE"
    status
    [ "$(field runtime.image_store)" = classic ]
    [ "$(field runtime.storage_driver)" = overlay2 ]
}

@test "a readable but unrecognized Docker store is unknown, not classic" {
    printf '%s\n' '{"ServerVersion":"29.1.2","Driver":"overlayfs","DriverStatus":[],"DockerRootDir":"/var/lib/docker"}' > "$FAKE_DOCKER_INFO_FILE"
    status
    [ "$status" -eq 0 ]
    [ "$(field runtime.engine)" = 29.1.2 ]
    [ "$(field runtime.storage_driver)" = overlayfs ]
    [ "$(field runtime.image_store)" = unknown ]
    [[ "$(field errors)" == *image_store_unrecognized* ]]
    [[ "$(field errors)" != *docker_unavailable* ]]
    printf '%s\n' '{"ServerVersion":"29.1.2","Driver":"overlay2","DriverStatus":[["driver-type","io.containerd.snapshotter.v1"]],"DockerRootDir":"/var/lib/docker"}' > "$FAKE_DOCKER_INFO_FILE"
    status
    [ "$(field runtime.image_store)" = unknown ]
}

@test "an unreachable Docker daemon leaves the runtime unknown" {
    FAKE_DOCKER_STATUS=1 status
    [ "$status" -eq 0 ]
    [ "$(field runtime.engine)" = None ]
    [ "$(field runtime.image_store)" = unknown ]
    [[ "$(field errors)" == *docker_unavailable* ]]
}

@test "a hung probe is cut off and reported unknown within the overall bound" {
    FAKE_APT_GET_SLEEP=30 BIOAF_HOST_PROBE_TIMEOUT=1 run_timed
    [ "$status" -eq 0 ]
    [ "$elapsed" -lt 10 ]
    [[ "$(field errors)" == *apt_simulation_failed* ]]
}

run_timed() {
    local start end
    start=$(date +%s)
    run env PATH="$STUBS:/usr/bin:/bin" BIOAF_HOST_ROOT="$ROOT" BIOAF_HOST_TODAY=2026-12-06 \
        BIOAF_HOST_PROBE_TIMEOUT="${BIOAF_HOST_PROBE_TIMEOUT:-5}" \
        python3 -I "$REPO/scripts/host_os_status.py" --state-dir "$STATE" --policy "$(policy_json)"
    end=$(date +%s)
    elapsed=$((end - start))
}

@test "update ownership and maintenance state come from host-state" {
    status
    [ "$(field updates.owner)" = unknown ]
    [ "$(field maintenance.enrollment)" = not_enrolled ]
    [ "$(field maintenance.operation)" = None ]
    printf '{"updates_owner": "organization"}\n' > "$STATE/host-maintenance.json"
    status
    [ "$(field updates.owner)" = organization ]
}

@test "the report carries only allowlisted keys and no raw command output" {
    printf 'Inst evil [1] (2 SECRET=hunter2-security [amd64])\n' > "$FAKE_APT_SIM"
    status
    [ "$(field 'schema')" = 1 ]
    [ "$(printf '%s' "$output" | python3 -c 'import json,sys; print(" ".join(sorted(json.load(sys.stdin))))')" = \
        "checked_at eligibility errors maintenance os runtime schema updates" ]
    [[ "$output" != *hunter2* ]]
}

# A copy of this checkout's host tooling, so ./bioaf's own SCRIPT_DIR, host-state/ and update-status/
# are test directories.
checkout() {
    CHECKOUT="$TEST_DIR/checkout"
    mkdir -p "$CHECKOUT/scripts" "$CHECKOUT/docker"
    cp "$REPO/bioaf" "$CHECKOUT/"
    cp -R "$REPO/installer" "$CHECKOUT/"
    cp "$REPO/scripts/host_os_status.py" "$REPO/scripts/docker_runtime.py" "$REPO/scripts/update_host_io.py" \
        "$CHECKOUT/scripts/"
}

bioaf() {
    run env PATH="$STUBS:/usr/bin:/bin" BIOAF_HOST_ROOT="$ROOT" BIOAF_HOST_TODAY="${TODAY:-2026-06-01}" \
        bash "$CHECKOUT/bioaf" "$@"
}

@test "./bioaf host-os status --json prints the report for this checkout's host-state" {
    checkout
    mkdir -m 700 "$CHECKOUT/host-state"
    printf '{"updates_owner": "bioaf"}\n' > "$CHECKOUT/host-state/host-maintenance.json"
    bioaf host-os status --json
    [ "$status" -eq 0 ]
    [ "$(field eligibility.next_target)" = 24.04 ]
    [ "$(field updates.owner)" = bioaf ]
}

@test "./bioaf host-os status says the release, support end and next step in plain words" {
    checkout
    bioaf host-os status
    [ "$status" -eq 0 ]
    [[ "$output" == *"Ubuntu 22.04 LTS"* ]]
    [[ "$output" == *"2027-05-31"* ]]
    [[ "$output" == *"Ubuntu 24.04 LTS"* ]]
}

@test "./bioaf host-os publish-status replaces update-status/host-os.json atomically and readably" {
    checkout
    mkdir -p "$CHECKOUT/update-status"
    printf 'stale' > "$CHECKOUT/update-status/host-os.json"
    bioaf host-os publish-status
    [ "$status" -eq 0 ]
    output="$(cat "$CHECKOUT/update-status/host-os.json")"
    [ "$(field schema)" = 1 ]
    [ "$(stat -c %a "$CHECKOUT/update-status/host-os.json" 2>/dev/null || stat -f %Lp "$CHECKOUT/update-status/host-os.json")" = 644 ]
    [ -z "$(find "$CHECKOUT/update-status" -name '*.tmp*')" ]
}

@test "an unknown host-os subcommand is refused" {
    checkout
    bioaf host-os reboot-now
    [ "$status" -ne 0 ]
    [[ "$output" == *"Unknown"* ]]
}

@test "the policy state says whether bioAF's update settings are in place" {
    status
    [ "$(field updates.policy_state)" = unknown ]
    printf '{"updates_owner": "bioaf", "policy": {"apt-auto-upgrades": "unchanged", "apt-unattended-upgrades": "installed"}}\n' > "$STATE/host-maintenance.json"
    status
    [ "$(field updates.policy_state)" = applied ]
    printf '{"updates_owner": "bioaf", "policy": {"apt-auto-upgrades": "unchanged", "apt-unattended-upgrades": "custom"}}\n' > "$STATE/host-maintenance.json"
    status
    [ "$(field updates.policy_state)" = drift ]
    printf '{"updates_owner": "organization", "policy": {"apt-auto-upgrades": "custom"}}\n' > "$STATE/host-maintenance.json"
    status
    [ "$(field updates.policy_state)" = not_managed ]
}
