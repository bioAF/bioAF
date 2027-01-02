#!/usr/bin/env bats
# Tests for the ./bioaf management script

BIOAF_SCRIPT="$BATS_TEST_DIRNAME/../../bioaf"

load network

# No test reaches the host's Docker: retention (installer/deployments.sh) would list, remove and prune real
# images and build cache. This stand-in answers every docker call with a failure, and the space check gets a
# floor of zero so it never depends on the host's free disk.
setup() {
    # Owner-approved change (review round 1, finding 4): every container start resolves the host's log route, so no
    # test may reach a real metadata service; this address refuses at once and the host reads as local.
    export CLOUD_IDENTITY_METADATA=http://127.0.0.1:9
    printf '#!/bin/sh\nexit 1\n' > "$BATS_TEST_TMPDIR/no-docker"
    chmod +x "$BATS_TEST_TMPDIR/no-docker"
    export DEPLOY_DOCKER="$BATS_TEST_TMPDIR/no-docker"
    export BIOAF_NEW_IMAGES_BYTES=0 BIOAF_DISK_FLOOR_MIN_BYTES=0 BIOAF_DISK_FLOOR_PERCENT=0
}

# Stand-in update agents (AGENT_PID) are background processes a test may stop; a failed assertion
# must never leave one stopped, or Bats waits on it forever.
teardown() {
    if [ -n "${AGENT_PID:-}" ]; then
        kill -CONT "$AGENT_PID" 2>/dev/null || true
        pkill -P "$AGENT_PID" 2>/dev/null || true
        kill "$AGENT_PID" 2>/dev/null || true
    fi
}

# ---------------------------------------------------------------------------
# Help / dispatch
# ---------------------------------------------------------------------------

@test "bioaf with no args shows help" {
    run bash "$BIOAF_SCRIPT" help
    [ "$status" -eq 0 ]
    [[ "$output" == *"Usage:"* ]]
}

@test "bioaf help lists all management commands" {
    run bash "$BIOAF_SCRIPT" help
    [ "$status" -eq 0 ]
    [[ "$output" == *"setup"* ]]
    [[ "$output" == *"start"* ]]
    [[ "$output" == *"stop"* ]]
    [[ "$output" == *"restart"* ]]
    [[ "$output" == *"status"* ]]
    [[ "$output" == *"logs"* ]]
    [[ "$output" == *"migrate"* ]]
    [[ "$output" == *"migrate-down"* ]]
    [[ "$output" == *"backup"* ]]
    [[ "$output" == *"update"* ]]
    [[ "$output" == *"reset-db"* ]]
    [[ "$output" == *"build"* ]]
    [[ "$output" == *"shell"* ]]
    [[ "$output" == *"dbshell"* ]]
    [[ "$output" == *"seed"* ]]
    [[ "$output" == *"register-outputs"* ]]
}

@test "bioaf unknown command exits nonzero" {
    run bash "$BIOAF_SCRIPT" notarealcommand
    [ "$status" -eq 1 ]
    [[ "$output" == *"Unknown command"* ]]
}

@test "bioaf --help shows help" {
    run bash "$BIOAF_SCRIPT" --help
    [ "$status" -eq 0 ]
    [[ "$output" == *"Usage:"* ]]
}

@test "bioaf -h shows help" {
    run bash "$BIOAF_SCRIPT" -h
    [ "$status" -eq 0 ]
    [[ "$output" == *"Usage:"* ]]
}

# ---------------------------------------------------------------------------
# slugify helper
# ---------------------------------------------------------------------------

@test "slugify converts uppercase to lowercase" {
    result=$(bash -c "
        slugify() {
            echo \"\$1\" | tr '[:upper:]' '[:lower:]' | sed 's/[^a-z0-9]/-/g' | sed 's/--*/-/g' | sed 's/^-//;s/-\$//'
        }
        slugify 'My Organization'
    ")
    [ "$result" = "my-organization" ]
}

@test "slugify strips special characters" {
    result=$(bash -c "
        slugify() {
            echo \"\$1\" | tr '[:upper:]' '[:lower:]' | sed 's/[^a-z0-9]/-/g' | sed 's/--*/-/g' | sed 's/^-//;s/-\$//'
        }
        slugify 'Acme Corp. #1!'
    ")
    [ "$result" = "acme-corp-1" ]
}

@test "slugify collapses multiple hyphens" {
    result=$(bash -c "
        slugify() {
            echo \"\$1\" | tr '[:upper:]' '[:lower:]' | sed 's/[^a-z0-9]/-/g' | sed 's/--*/-/g' | sed 's/^-//;s/-\$//'
        }
        slugify 'foo---bar'
    ")
    [ "$result" = "foo-bar" ]
}

# ---------------------------------------------------------------------------
# parse_version_from_image
# ---------------------------------------------------------------------------

@test "parse_version_from_image strips ghcr prefix and v" {
    result=$(bash -c "source '$BIOAF_SCRIPT' && parse_version_from_image 'ghcr.io/bioaf/bioaf-backend:v0.11.5'")
    [ "$result" = "0.11.5" ]
}

@test "parse_version_from_image accepts tag without v prefix" {
    result=$(bash -c "source '$BIOAF_SCRIPT' && parse_version_from_image 'ghcr.io/bioaf/bioaf-backend:0.11.5'")
    [ "$result" = "0.11.5" ]
}

@test "parse_version_from_image rejects 'latest' tag" {
    run bash -c "source '$BIOAF_SCRIPT' && parse_version_from_image 'ghcr.io/bioaf/bioaf-backend:latest'"
    [ "$status" -ne 0 ]
    [ -z "$output" ]
}

@test "parse_version_from_image rejects image with no tag" {
    run bash -c "source '$BIOAF_SCRIPT' && parse_version_from_image 'ghcr.io/bioaf/bioaf-backend'"
    [ "$status" -ne 0 ]
    [ -z "$output" ]
}

@test "parse_version_from_image rejects empty input" {
    run bash -c "source '$BIOAF_SCRIPT' && parse_version_from_image ''"
    [ "$status" -ne 0 ]
}

# ---------------------------------------------------------------------------
# ghcr_reachable  (the connectivity guard for the network tests below)
# ---------------------------------------------------------------------------

# Put a fake curl first on PATH that prints the given HTTP code, as curl's
# -w '%{http_code}' does, and exits with the given status.
fake_curl() {
    mkdir -p "$BATS_TEST_TMPDIR/bin"
    printf '#!/bin/sh\nprintf %%s %s\nexit %s\n' "$1" "$2" > "$BATS_TEST_TMPDIR/bin/curl"
    chmod +x "$BATS_TEST_TMPDIR/bin/curl"
    PATH="$BATS_TEST_TMPDIR/bin:$PATH"
}

@test "ghcr_reachable is false when curl gets no response (HTTP 000)" {
    fake_curl 000 28
    run ghcr_reachable
    [ "$status" -ne 0 ]
}

@test "ghcr_reachable is false when curl prints nothing" {
    fake_curl '' 6
    run ghcr_reachable
    [ "$status" -ne 0 ]
}

@test "ghcr_reachable is true when ghcr.io answers, even with an error status" {
    fake_curl 401 22
    run ghcr_reachable
    [ "$status" -eq 0 ]
}

# ---------------------------------------------------------------------------
# verify_image_available  (uses real ghcr.io; skipped if no network)
# ---------------------------------------------------------------------------

@test "verify_image_available returns 0 for known-published tag" {
    if ! ghcr_reachable; then
        skip "ghcr.io unreachable"
    fi
    run bash -c "source '$BIOAF_SCRIPT' && verify_image_available 'bioaf/bioaf-backend' 'v0.11.5'"
    [ "$status" -eq 0 ]
}

@test "verify_image_available returns 1 for missing tag" {
    if ! ghcr_reachable; then
        skip "ghcr.io unreachable"
    fi
    run bash -c "source '$BIOAF_SCRIPT' && verify_image_available 'bioaf/bioaf-backend' 'v9999.99.99'"
    [ "$status" -eq 1 ]
}

# ---------------------------------------------------------------------------
# verify_release_images
# ---------------------------------------------------------------------------

@test "verify_release_images reports friendly retry message when images missing" {
    if ! ghcr_reachable; then
        skip "ghcr.io unreachable"
    fi
    run bash -c "source '$BIOAF_SCRIPT' && verify_release_images '9999.99.99'"
    [ "$status" -eq 1 ]
    [[ "$output" == *"not yet published"* ]]
    [[ "$output" == *"try again in a few minutes"* ]]
}

# ---------------------------------------------------------------------------
# pin_image_tag / ensure_pinned_image_tag
# ---------------------------------------------------------------------------

@test "pin_image_tag appends BIOAF_IMAGE_TAG when missing" {
    local env_file
    env_file="$(mktemp)"
    printf 'POSTGRES_USER=bioaf\nSECRET_KEY=x\n' > "$env_file"
    BIOAF_ENV_FILE="$env_file" run bash -c "source '$BIOAF_SCRIPT' && pin_image_tag 'v1.2.3'"
    [ "$status" -eq 0 ]
    grep -q '^BIOAF_IMAGE_TAG=v1.2.3$' "$env_file"
    # Other lines preserved.
    grep -q '^POSTGRES_USER=bioaf$' "$env_file"
    grep -q '^SECRET_KEY=x$' "$env_file"
    rm -f "$env_file"
}

@test "pin_image_tag replaces existing BIOAF_IMAGE_TAG line in place" {
    local env_file
    env_file="$(mktemp)"
    printf 'POSTGRES_USER=bioaf\nBIOAF_IMAGE_TAG=v1.0.0\nSECRET_KEY=x\n' > "$env_file"
    BIOAF_ENV_FILE="$env_file" run bash -c "source '$BIOAF_SCRIPT' && pin_image_tag 'v9.9.9'"
    [ "$status" -eq 0 ]
    # Exactly one BIOAF_IMAGE_TAG line, with the new value.
    [ "$(grep -c '^BIOAF_IMAGE_TAG=' "$env_file")" -eq 1 ]
    grep -q '^BIOAF_IMAGE_TAG=v9.9.9$' "$env_file"
    # Sibling lines preserved.
    grep -q '^POSTGRES_USER=bioaf$' "$env_file"
    grep -q '^SECRET_KEY=x$' "$env_file"
    rm -f "$env_file"
}

@test "pin_image_tag is idempotent" {
    local env_file
    env_file="$(mktemp)"
    : > "$env_file"
    BIOAF_ENV_FILE="$env_file" bash -c "source '$BIOAF_SCRIPT' && pin_image_tag 'v0.11.9'"
    BIOAF_ENV_FILE="$env_file" bash -c "source '$BIOAF_SCRIPT' && pin_image_tag 'v0.11.9'"
    [ "$(grep -c '^BIOAF_IMAGE_TAG=' "$env_file")" -eq 1 ]
    grep -q '^BIOAF_IMAGE_TAG=v0.11.9$' "$env_file"
    rm -f "$env_file"
}

@test "pin_image_tag fails with empty tag argument" {
    local env_file
    env_file="$(mktemp)"
    BIOAF_ENV_FILE="$env_file" run bash -c "source '$BIOAF_SCRIPT' && pin_image_tag ''"
    [ "$status" -ne 0 ]
    rm -f "$env_file"
}

# Owner-approved change (review rounds 15 and 16, finding 3): the installed release is read by the one pin reader,
# deploy_read_pin (installer/deployments.sh), and the pin bootstrap runs through pin_image_tag in
# lifecycle_preconditions (ensure_pinned_image_tag and _intended_image_tag are removed).
@test "the intended image is the existing pin, read without touching docker" {
    local env_file
    env_file="$(mktemp)"
    printf 'BIOAF_IMAGE_TAG=v0.5.0\n' > "$env_file"
    # If this called get_running_version, it would invoke `docker compose ps`
    # against a non-existent compose file and fail. Use a missing compose file
    # to prove the pinned release is read without touching docker.
    BIOAF_ENV_FILE="$env_file" BIOAF_COMPOSE_FILE="/nonexistent/compose.yml" \
        run bash -c "source '$BIOAF_SCRIPT' && deploy_read_pin && echo \"\$DEPLOY_PIN_STATE \$DEPLOY_PIN\""
    [ "$status" -eq 0 ] && [ "$output" = "set v0.5.0" ]
    [ "$(grep -c '^BIOAF_IMAGE_TAG=' "$env_file")" -eq 1 ]
    grep -q '^BIOAF_IMAGE_TAG=v0.5.0$' "$env_file"
    rm -f "$env_file"
}

@test "an unpinned installation is pinned to the disk version when no container runs" {
    local env_file
    env_file="$(mktemp)"
    : > "$env_file"
    # No backend container exists in this test environment -- get_running_version
    # will fall back to get_current_version (reads backend/pyproject.toml).
    BIOAF_ENV_FILE="$env_file" run bash -c "source '$BIOAF_SCRIPT' && pin_image_tag \"v\$(get_running_version)\""
    [ "$status" -eq 0 ]
    grep -q '^BIOAF_IMAGE_TAG=v[0-9]' "$env_file"
    rm -f "$env_file"
}

# ---------------------------------------------------------------------------
# build_setup_reexec_cmd
#
# When setup re-execs under `sg docker` to activate docker-group membership,
# EVERY original flag must survive the hop. A previous version preserved only
# --version, silently dropping --prefill / --local-build / --verbose, so users
# whose shell lacked the docker group got a bare `./bioaf setup`.
# ---------------------------------------------------------------------------

@test "build_setup_reexec_cmd preserves --prefill and its path across re-exec" {
    result=$(bash -c "source '$BIOAF_SCRIPT' && build_setup_reexec_cmd '/opt/bioaf/bioaf' --prefill /home/u/.bioaf-prefill.yaml")
    eval "set -- $result"
    [ "$1" = "/opt/bioaf/bioaf" ]
    [ "$2" = "setup" ]
    [ "$3" = "--prefill" ]
    [ "$4" = "/home/u/.bioaf-prefill.yaml" ]
}

@test "build_setup_reexec_cmd preserves --local-build alongside --prefill" {
    result=$(bash -c "source '$BIOAF_SCRIPT' && build_setup_reexec_cmd '/opt/bioaf/bioaf' --local-build --prefill /tmp/p.yaml")
    eval "set -- $result"
    [ "$2" = "setup" ]
    [[ "$result" == *"--local-build"* ]]
    [[ "$result" == *"--prefill"* ]]
    [[ "$result" == *"/tmp/p.yaml"* ]]
}

@test "build_setup_reexec_cmd preserves --version (no regression)" {
    result=$(bash -c "source '$BIOAF_SCRIPT' && build_setup_reexec_cmd '/opt/bioaf/bioaf' --version 0.8.1")
    eval "set -- $result"
    [ "$3" = "--version" ]
    [ "$4" = "0.8.1" ]
}

@test "build_setup_reexec_cmd quotes paths with spaces so they round-trip as one arg" {
    result=$(bash -c "source '$BIOAF_SCRIPT' && build_setup_reexec_cmd '/opt/bioaf/bioaf' --prefill '/tmp/my dir/p.yaml'")
    eval "set -- $result"
    [ "$4" = "/tmp/my dir/p.yaml" ]
}

@test "build_setup_reexec_cmd with no extra args yields bare 'setup'" {
    result=$(bash -c "source '$BIOAF_SCRIPT' && build_setup_reexec_cmd '/opt/bioaf/bioaf'")
    eval "set -- $result"
    [ "$1" = "/opt/bioaf/bioaf" ]
    [ "$2" = "setup" ]
    [ "$#" -eq 2 ]
}

# ---------------------------------------------------------------------------
# discover_prefill_file
#
# --local-build pre-applies the prefill install-gcp.sh already dropped on the
# box, so `./bioaf setup --local-build` fills platform_config without an
# explicit --prefill.
# ---------------------------------------------------------------------------

@test "discover_prefill_file finds the install-gcp.sh handoff prefill in HOME" {
    local tmp
    tmp="$(mktemp -d)"
    : > "$tmp/.bioaf-prefill.yaml"
    result=$(HOME="$tmp" bash -c "source '$BIOAF_SCRIPT' && discover_prefill_file")
    [ "$result" = "$tmp/.bioaf-prefill.yaml" ]
    rm -rf "$tmp"
}

@test "discover_prefill_file falls back to ~/.bioaf/prefill.yaml" {
    local tmp
    tmp="$(mktemp -d)"
    mkdir -p "$tmp/.bioaf"
    : > "$tmp/.bioaf/prefill.yaml"
    result=$(HOME="$tmp" bash -c "source '$BIOAF_SCRIPT' && discover_prefill_file")
    [ "$result" = "$tmp/.bioaf/prefill.yaml" ]
    rm -rf "$tmp"
}

@test "discover_prefill_file prefers the handoff path when both exist" {
    local tmp
    tmp="$(mktemp -d)"
    : > "$tmp/.bioaf-prefill.yaml"
    mkdir -p "$tmp/.bioaf"
    : > "$tmp/.bioaf/prefill.yaml"
    result=$(HOME="$tmp" bash -c "source '$BIOAF_SCRIPT' && discover_prefill_file")
    [ "$result" = "$tmp/.bioaf-prefill.yaml" ]
    rm -rf "$tmp"
}

@test "discover_prefill_file outputs nothing when no prefill present" {
    local tmp
    tmp="$(mktemp -d)"
    result=$(HOME="$tmp" bash -c "source '$BIOAF_SCRIPT' && discover_prefill_file")
    [ -z "$result" ]
    rm -rf "$tmp"
}

# ---------------------------------------------------------------------------
# Database upgrade (plan 9): backups that stop on failure, settled-state checks
# ---------------------------------------------------------------------------

# A stand-in for `docker compose ...`: the test sets FAKE_DUMP / FAKE_DUMP_STATUS / FAKE_SCHEMA_STATUS /
# FAKE_READY and the stub answers the commands the script runs.
#
# Plan 21 additions (all optional; unset keeps the earlier behavior):
#   FAKE_CHECK_STATUS      exit of the one-off settings check (`run ... app.cli.check_settings`)
#   FAKE_PULL_STATUS       exit of `pull`;  FAKE_UP_STATUS  exit of `up -d`
#   FAKE_STATUS_EXEC_FAILS=1  `exec ... schema_upgrade status` fails (a restarting backend)
#   FAKE_STATE=<dir>       service state: `up` writes the effective tag to <dir>/backend and
#                          <dir>/frontend and marks the corrected env applied (<dir>/applied)
#   FAKE_UPGRADE_NEEDS_UP=1   the upgrade `exec` fails until an `up` has applied the env
# The check, pull and up record their arguments and the effective tag (shell over env file) in
# FAKE_LOG, and the check also records the persisted pin at the time it ran.
make_fake_dc() {
    local dir="$1"
    cat > "$dir/fake-dc" <<'STUB'
#!/usr/bin/env bash
args="$*"
log="${FAKE_LOG:-/dev/null}"
env_file=""
prev=""
for a in "$@"; do
    [ "$prev" = "--env-file" ] && env_file="$a"
    prev="$a"
done
pinned() { [ -n "$env_file" ] && grep '^BIOAF_IMAGE_TAG=' "$env_file" 2>/dev/null | tail -1 | cut -d= -f2-; }
effective_tag() { if [ -n "${BIOAF_IMAGE_TAG+x}" ]; then echo "$BIOAF_IMAGE_TAG"; else pinned; fi; }
case "$args" in
    # Plan 05C: FAKE_SERVICES (newline-separated) answers `config --services`; with backend-init listed the script
    # routes schema work through it. Its upgrade logs the same "schema_upgrade run" step as the serving-container
    # path, tagged [init], so call-order assertions read the same either way.
    *"config --services"*) printf '%s\n' "${FAKE_SERVICES-}"; exit 0 ;;
    # Owner-approved change (review round 16, finding 2): the effective configuration names the backend image, so the
    # lifecycle decision and the check before every start can read the release Compose would run.
    *"config --format json"*)
        printf '{"name": "docker", "services": {"backend": {"image": "ghcr.io/bioaf/bioaf-backend:%s", "environment": {"BIOAF_LOG_DELIVERY": "stdout"}}}}' \
            "$(t=$(effective_tag); echo "${t:-latest}")"
        exit 0 ;;
    *"backend-init prepare"*)
        echo "prepare tag=$(effective_tag)" >> "$log"; exit "${FAKE_PREPARE_STATUS:-0}" ;;
    *"backend-init schema-upgrade"*)
        echo "schema_upgrade run [init]" >> "$log"; exit "${FAKE_RUN_STATUS:-0}" ;;
    *"backend-init schema-downgrade"*)
        echo "schema_downgrade args=[$args]" >> "$log"; exit "${FAKE_DOWNGRADE_STATUS:-0}" ;;
    *"alembic"*"downgrade"*) echo "alembic downgrade args=[$args]" >> "$log"; exit 0 ;;
    *"app.cli.rotate_encryption_keys"*)
        echo "rotate args=[$args]" >> "$log"; exit "${FAKE_ROTATE_STATUS:-0}" ;;
    *"app.cli.export_geo_association_report"*)
        echo "export args=[$args]" >> "$log"; printf '%s' "${FAKE_REPORT-}"; exit "${FAKE_REPORT_STATUS:-0}" ;;
    *" stop "*) echo "stop args=[$args]" >> "$log"; exit 0 ;;
    *"pg_dump"*) printf '%s' "${FAKE_DUMP-}"; exit "${FAKE_DUMP_STATUS:-0}" ;;
    *"app.schema_upgrade status"*)
        [ "${FAKE_STATUS_EXEC_FAILS:-0}" = 1 ] && exit 1
        printf '%s' "${FAKE_SCHEMA_STATUS:-{\}}"; exit 0 ;;
    *"app.schema_upgrade run"*)
        if [ "${FAKE_UPGRADE_NEEDS_UP:-0}" = 1 ] && [ ! -e "${FAKE_STATE:-/nonexistent}/applied" ]; then
            echo "schema_upgrade exec refused (restarting)" >> "$log"; exit 1
        fi
        echo "schema_upgrade run" >> "$log"; exit "${FAKE_RUN_STATUS:-0}" ;;
    *"app.cli.check_work_node_readiness"*)
        # FAKE_READINESS: space-separated exit statuses, one per call (default 0); the marker state is logged.
        n=0; [ -f "${FAKE_STATE:-/nonexistent}/readiness-calls" ] && n=$(cat "$FAKE_STATE/readiness-calls")
        [ -n "${FAKE_STATE:-}" ] && echo $((n + 1)) > "$FAKE_STATE/readiness-calls"
        set -- ${FAKE_READINESS:-0}; shift "$n" 2>/dev/null || set --
        marker=no; [ -e "${FAKE_GATE_MARKER:-/nonexistent}" ] && marker=yes
        echo "readiness tag=$(effective_tag) pin=$(pinned) marker=$marker" >> "$log"
        exit "${1:-0}" ;;
    *"app.cli.check_settings"*)
        echo "check args=[$args] tag=$(effective_tag) pin=$(pinned)" >> "$log"
        exit "${FAKE_CHECK_STATUS:-0}" ;;
    *" pull "*|*" pull")
        echo "pull tag=$(effective_tag)" >> "$log"; exit "${FAKE_PULL_STATUS:-0}" ;;
    *" up "*|*" up")
        echo "up args=[$args] tag=$(effective_tag)" >> "$log"
        [ "${FAKE_UP_STATUS:-0}" = 0 ] || exit "$FAKE_UP_STATUS"
        if [ -n "${FAKE_STATE:-}" ]; then
            effective_tag > "$FAKE_STATE/backend"; effective_tag > "$FAKE_STATE/frontend"; : > "$FAKE_STATE/applied"
        fi
        exit 0 ;;
    *"health/ready"*) [ "${FAKE_READY:-yes}" = yes ] && exit 0 || exit 1 ;;
    *" ps -a --format {{.ID}} {{.State}} {{.Image}} "*)
        # Owner-approved change (review round 18, finding 2): recovery observes the backend once, as one row.
        [ -z "${FAKE_BACKEND_STATE-paused}" ] \
            || echo "0123456789ab ${FAKE_BACKEND_STATE-paused} ${FAKE_BACKEND_IMAGE-ghcr.io/example/bioaf-backend:v1.0.0}"
        exit 0 ;;
    *" ps -a --format {{.Image}} "*)
        # The backend container's image (review 4: the release a frozen backend runs).
        echo "${FAKE_BACKEND_IMAGE-ghcr.io/example/bioaf-backend:v1.0.0}"; exit 0 ;;
    *" ps -a --format "*)
        # The backend container's state for stale-update recovery (default: frozen by the gate).
        echo "${FAKE_BACKEND_STATE-paused}"; exit 0 ;;
    *" pause "*|*" unpause "*|*" kill "*)
        # The first-update gate freezes, resumes or stops the old backend (plan 03A review).
        for verb in unpause pause kill; do
            case " $args " in *" $verb "*) echo "$verb args=[$args]" >> "$log"; break ;; esac
        done
        [ "$verb" = pause ] && exit "${FAKE_PAUSE_STATUS:-0}"
        [ "$verb" = kill ] && exit "${FAKE_KILL_STATUS:-0}"
        exit 0 ;;
    *"app.cli.reset_install_metrics_identity"*)
        echo "reset_install_metrics_identity args=[$args]" >> "$log"; exit 0 ;;
    *"app.cli.record_upgrade_metric"*)
        echo "record_upgrade_metric args=[$args]" >> "$log"; exit "${FAKE_RECORD_STATUS:-0}" ;;
    *"app.cli.record_infrastructure_notice"*)
        echo "record_infrastructure_notice args=[$args]" >> "$log"; exit "${FAKE_NOTICE_STATUS:-0}" ;;
esac
exit 0
STUB
    chmod +x "$dir/fake-dc"
}

@test "backup_database keeps a verified gzipped dump" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_DUMP="-- dump" bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc'; backup_database '$tmp/out.sql.gz'"
    [ "$status" -eq 0 ]
    gzip -t "$tmp/out.sql.gz"
    [ "$(gunzip -c "$tmp/out.sql.gz")" = "-- dump" ]
}

@test "backup_database writes a dump only its owner can read, in a private directory" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_DUMP="-- dump" bash -c "umask 022; source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc'; backup_database '$tmp/backups/out.sql.gz'"
    [ "$status" -eq 0 ]
    [ "$(stat -c %a "$tmp/backups/out.sql.gz" 2>/dev/null || stat -f %Lp "$tmp/backups/out.sql.gz")" = "600" ]
    [ "$(stat -c %a "$tmp/backups" 2>/dev/null || stat -f %Lp "$tmp/backups")" = "700" ]
}

@test "ensure_backups_dir makes backups/ private and tightens earlier bioAF backups only" {
    tmp="$(mktemp -d)"; mkdir -p "$tmp/backups"; chmod 755 "$tmp/backups"
    touch "$tmp/backups/bioaf_pre_update_1_to_2.sql.gz" "$tmp/backups/bioaf_pre_upgrade_131_to_132_x.dump" "$tmp/backups/notes.txt"
    chmod 644 "$tmp/backups/"*
    run bash -c "source '$BIOAF_SCRIPT' >/dev/null; SCRIPT_DIR='$tmp'; ensure_backups_dir"
    [ "$status" -eq 0 ]
    mode() { stat -c %a "$1" 2>/dev/null || stat -f %Lp "$1"; }
    [ "$(mode "$tmp/backups")" = "700" ]
    [ "$(mode "$tmp/backups/bioaf_pre_update_1_to_2.sql.gz")" = "600" ]
    [ "$(mode "$tmp/backups/bioaf_pre_upgrade_131_to_132_x.dump")" = "600" ]
    [ "$(mode "$tmp/backups/notes.txt")" = "644" ]
}

@test "backup_database fails and removes the file when pg_dump fails" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_DUMP="partial" FAKE_DUMP_STATUS=1 bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc'; backup_database '$tmp/out.sql.gz'"
    [ "$status" -ne 0 ]
    [ ! -e "$tmp/out.sql.gz" ]
}

@test "backup_database fails on an empty dump even when pg_dump exits 0" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_DUMP="" bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc'; backup_database '$tmp/out.sql.gz'"
    [ "$status" -ne 0 ]
    [ ! -e "$tmp/out.sql.gz" ]
}

@test "db_upgrade_settled trusts only the running image's own verdict" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_SCHEMA_STATUS='{"settled": true, "code_head": "132", "record": {"status": "completed"}}' \
        bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc'; db_upgrade_settled"
    [ "$status" -eq 0 ]
    run env FAKE_SCHEMA_STATUS='{"settled": false, "code_head": "132", "record": {"status": "completed"}}' \
        bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc'; db_upgrade_settled"
    [ "$status" -ne 0 ]
    run env FAKE_SCHEMA_STATUS='{}' bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc'; db_upgrade_settled"
    [ "$status" -ne 0 ]
}

@test "update retries the database upgrade when the target image is already running" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_LOG="$tmp/log" FAKE_SCHEMA_STATUS='{"settled": false}' \
        BIOAF_AUTO_CONFIRM=1 bash -c "
        source '$BIOAF_SCRIPT' >/dev/null
        DC='$tmp/fake-dc'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'
        get_running_version() { echo 9.9.9; }
        wait_for_db() { :; }
        backup_database() { echo backup >> '$tmp/log'; }
        cmd_update 9.9.9 --yes"
    [ "$status" -eq 0 ]
    grep -q backup "$tmp/log"
    grep -q "schema_upgrade run" "$tmp/log"
    grep -q '"status": "completed"' "$tmp/update-status/current.json"
}

@test "update stops when the pre-update backup fails" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_LOG="$tmp/log" FAKE_SCHEMA_STATUS='{"settled": false}' BIOAF_AUTO_CONFIRM=1 bash -c "
        source '$BIOAF_SCRIPT' >/dev/null
        DC='$tmp/fake-dc'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'
        get_running_version() { echo 9.9.9; }
        wait_for_db() { :; }
        backup_database() { return 1; }
        cmd_update 9.9.9 --yes"
    [ "$status" -ne 0 ]
    ! grep -q "schema_upgrade run" "$tmp/log" 2>/dev/null
    grep -q '"status": "failed"' "$tmp/update-status/current.json"
    grep -q '"step": "backup"' "$tmp/update-status/current.json"
}

@test "update records failure when the database upgrade fails" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_LOG="$tmp/log" FAKE_RUN_STATUS=1 FAKE_SCHEMA_STATUS='{"settled": false}' BIOAF_AUTO_CONFIRM=1 bash -c "
        source '$BIOAF_SCRIPT' >/dev/null
        DC='$tmp/fake-dc'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'
        get_running_version() { echo 9.9.9; }
        wait_for_db() { :; }
        backup_database() { :; }
        cmd_update 9.9.9 --yes"
    [ "$status" -ne 0 ]
    grep -q '"status": "failed"' "$tmp/update-status/current.json"
    grep -q '"step": "migrate"' "$tmp/update-status/current.json"
}

@test "update is a no-op only when the running version's database upgrade is settled" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_LOG="$tmp/log" FAKE_SCHEMA_STATUS='{"settled": true}' bash -c "
        source '$BIOAF_SCRIPT' >/dev/null
        DC='$tmp/fake-dc'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'
        get_running_version() { echo 9.9.9; }
        cmd_update 9.9.9 --yes"
    [ "$status" -eq 0 ]
    [[ "$output" == *"Nothing to update"* ]]
    [ ! -e "$tmp/log" ]
}

@test "migrate runs the shared database upgrade lifecycle" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_LOG="$tmp/log" bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc'; wait_for_db() { :; }; cmd_migrate"
    [ "$status" -eq 0 ]
    grep -q "schema_upgrade run" "$tmp/log"
}

@test "recovery dumps in backups/ are never offered to git" {
    # A dump holds the whole database; the checkout on the host must not list it as a file to commit.
    run git -C "$BATS_TEST_DIRNAME/../.." check-ignore -q backups/bioaf_pre_upgrade_131_to_132_x.dump
    [ "$status" -eq 0 ]
}

# ---------------------------------------------------------------------------
# Settings preflight for update and migrate (plan 21)
#
# Shell-state tests: the stub proves host ordering, status and pinning. It does not prove Docker's
# exit-code propagation or Compose's recreation of changed containers.
# ---------------------------------------------------------------------------

# A sourced ./bioaf with every host side effect outside Compose stubbed. get_running_version reports
# the stub's backend image; FAKE_STATE starts with both services on $1 (e.g. v1.0.0).
update_env() {
    local tmp="$1" start_tag="$2"
    mkdir -p "$tmp/state"
    echo "$start_tag" > "$tmp/state/backend"; echo "$start_tag" > "$tmp/state/frontend"
    printf '#!/bin/sh\nexit 0\n' > "$tmp/install.sh"
    cat > "$tmp/harness.sh" <<HARNESS
source '$BIOAF_SCRIPT' >/dev/null
DC='$tmp/fake-dc --env-file $tmp/.env'; DC_PULL='$tmp/fake-dc --env-file $tmp/.env pull'
SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'
get_running_version() { local t; t=\$(cat '$tmp/state/backend'); echo "\${t#v}"; }
verify_release_images() { return 0; }
git() { echo "git \$*" >> '$tmp/log'; }
wait_for_db() { :; }
ensure_cloud_logging() { :; }
backup_database() { echo backup >> '$tmp/log'; }
# The gate's provider settle wait is real time; harness runs skip it unless a test sets it.
export BIOAF_LAUNCH_DRAIN_SECONDS="\${BIOAF_LAUNCH_DRAIN_SECONDS:-0}"
HARNESS
}

@test "update pulls and checks the target under a scoped tag, then pins and restarts both services" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'OTHER=x\nBIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" BIOAF_SKIP_RESTART_WARN=1 bash -c "
        source '$tmp/harness.sh'; cmd_update 2.0.0 --yes"
    [ "$status" -eq 0 ]
    grep -q '^pull tag=v2.0.0$' "$tmp/log"
    # The check ran on the target image while the env file still pinned the old release.
    grep -q '^check args=\[.*run --rm --no-deps -T backend python -m app.cli.check_settings\] tag=v2.0.0 pin=v1.0.0$' "$tmp/log"
    grep -q '^BIOAF_IMAGE_TAG=v2.0.0$' "$tmp/.env"
    grep -q '^OTHER=x$' "$tmp/.env"
    # Owner-approved change (2026-11-24, plan 03A): the Work Node readiness check runs on the target image,
    # nginx alone is recreated to close launch admission, and the check runs again before the pin.
    [ "$(grep -E '^(pull|check|readiness|up|schema_upgrade run|backup)' "$tmp/log" | cut -d' ' -f1)" = \
      "$(printf 'backup\npull\ncheck\nreadiness\nup\nreadiness\nup\nschema_upgrade')" ]
    grep -q '^up args=\[.*up -d --no-deps nginx\] tag=v1.0.0$' "$tmp/log"
    [ "$(grep -c '^readiness tag=v2.0.0 pin=v1.0.0' "$tmp/log")" -eq 2 ]
    [ "$(cat "$tmp/state/backend")" = v2.0.0 ] && [ "$(cat "$tmp/state/frontend")" = v2.0.0 ]
    grep -q '"status": "completed"' "$tmp/update-status/current.json"
}

# ---------------------------------------------------------------------------
# Work Node first-update gate (plan 03A). The readiness check runs from the target image before the pin;
# launch POSTs are closed at nginx (update-gate/work-node-launch.closed) while accepted launches drain,
# then the check runs again. The updater never stops a node to pass.
# ---------------------------------------------------------------------------

gate_run() {
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" FAKE_GATE_MARKER="$tmp/update-gate/work-node-launch.closed" \
        BIOAF_SKIP_RESTART_WARN=1 BIOAF_LAUNCH_DRAIN_SECONDS=0 "$@" bash -c "source '$tmp/harness.sh'; cmd_update 2.0.0 --yes"
}

@test "older work nodes defer the update with the old services, pin and open launches" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    gate_run FAKE_READINESS=3
    [ "$status" -ne 0 ]
    grep -q '"step": "work_node_readiness"' "$tmp/update-status/current.json"
    grep -qF 'Some older work nodes are still running. Finish saving your work and stop them when convenient, then retry the update. bioAF will leave them running.' "$tmp/update-status/current.json"
    grep -q '^BIOAF_IMAGE_TAG=v1.0.0$' "$tmp/.env"
    absent -E '^(up|schema_upgrade)' "$tmp/log"
    [ "$(cat "$tmp/state/backend")" = v1.0.0 ]
    [ ! -e "$tmp/update-gate/work-node-launch.closed" ]
}

@test "a readiness check that cannot run never lets the update proceed" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    gate_run FAKE_READINESS=1
    [ "$status" -ne 0 ]
    grep -qF 'bioAF could not check whether this update is safe. Your current installation is still running. Try again shortly.' "$tmp/update-status/current.json"
    absent -E '^(up|schema_upgrade)' "$tmp/log"
    grep -q '^BIOAF_IMAGE_TAG=v1.0.0$' "$tmp/.env"
}

@test "launches are closed during the final check and reopened when a late launch defers the update" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    gate_run FAKE_READINESS="0 3"
    [ "$status" -ne 0 ]
    [ "$(grep '^readiness' "$tmp/log" | sed 's/.*marker=//')" = "$(printf 'no\nyes')" ]
    [ ! -e "$tmp/update-gate/work-node-launch.closed" ]
    grep -q '^BIOAF_IMAGE_TAG=v1.0.0$' "$tmp/.env"
    # Only nginx was recreated; the backend that holds older nodes' keys kept running.
    [ "$(grep -c '^up ' "$tmp/log")" -eq 1 ]
    grep -q '^up args=\[.*--no-deps nginx\]' "$tmp/log"
    [ "$(cat "$tmp/state/backend")" = v1.0.0 ]
}

gate_steps() { grep -E '^(readiness|pause|unpause|kill|up )' "$tmp/log" | cut -d' ' -f1; }

@test "the final check runs with the old backend frozen, and a ready update stops it before replacing it" {
    # A launch the old backend accepted before launches closed cannot be tracked (its code predates the
    # gate), so the backend is paused (its memory, and older nodes' keys, kept), the provider gets time to
    # show any VM already requested, and the check runs again. A ready update never resumes it: an
    # accepted launch could otherwise reach the provider after the check.
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    gate_run
    [ "$status" -eq 0 ]
    [ "$(gate_steps)" = "$(printf 'readiness\nup\npause\nreadiness\nkill\nup')" ]
    grep -q '^pause args=\[.* pause backend\]' "$tmp/log"
    grep -q '^kill args=\[.* kill backend\]' "$tmp/log"
    [ "$(grep '^readiness' "$tmp/log" | tail -1 | sed 's/ tag=.* pin=/ pin=/; s/ marker=.*//')" = "readiness pin=v1.0.0" ]
}

@test "a late launch found by the frozen check resumes the old backend and defers" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    gate_run FAKE_READINESS="0 3"
    [ "$status" -ne 0 ]
    [ "$(gate_steps)" = "$(printf 'readiness\nup\npause\nreadiness\nunpause')" ]
    grep -qF 'Some older work nodes are still running.' "$tmp/update-status/current.json"
    [ ! -e "$tmp/update-gate/work-node-launch.closed" ]
    [ "$(cat "$tmp/state/backend")" = v1.0.0 ]
}

@test "a backend that cannot be frozen refuses the update with the running services unchanged" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    gate_run FAKE_PAUSE_STATUS=1
    [ "$status" -ne 0 ]
    grep -q '"step": "work_node_admission"' "$tmp/update-status/current.json"
    [ "$(grep -c '^readiness' "$tmp/log")" -eq 1 ]
    absent '^kill' "$tmp/log"
    grep -q '^unpause' "$tmp/log"
    grep -q '^BIOAF_IMAGE_TAG=v1.0.0$' "$tmp/.env"
    [ ! -e "$tmp/update-gate/work-node-launch.closed" ]
}

@test "a failure after the frozen check and before the restart resumes the old backend" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" BIOAF_SKIP_RESTART_WARN=1 BIOAF_LAUNCH_DRAIN_SECONDS=0 \
        bash -c "source '$tmp/harness.sh'; lifecycle_decide() { ! grep -q '^pause' '$tmp/log'; }; cmd_update 2.0.0 --yes"
    [ "$status" -ne 0 ]
    # Owner-approved change (plan step 12; review round 16, finding 2): collection is reconciled and the configuration
    # decided once, before the gate; this models the pin's own decision failing after the frozen check.
    [ "$(gate_steps)" = "$(printf 'readiness\nup\npause\nreadiness\nunpause')" ]
    [ "$(cat "$tmp/state/backend")" = v1.0.0 ]
}

@test "the restart warning is given before the backend is frozen, never while it cannot answer" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" BIOAF_RESTART_WARN_SECONDS=1 BIOAF_LAUNCH_DRAIN_SECONDS=0 \
        bash -c "source '$tmp/harness.sh'; write_update_status() { echo \"status \$*\" >> '$tmp/log'; }; cmd_update 2.0.0 --yes"
    [ "$status" -eq 0 ]
    [ "$(grep -E '^(status in_progress warn|pause)' "$tmp/log" | cut -d' ' -f1)" = "$(printf 'status\npause')" ]
}

stale_gate_env() {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; mkdir -p "$tmp/host-state" "$tmp/update-gate" "$tmp/update-status"
    # Owner-approved change (review round 18, finding 2): recovery acts only in a project it rendered, which reads the
    # delivery through the application's rule.
    mkdir -p "$tmp/backend/app"; cp "$REPO_ROOT/backend/app/log_delivery_rule.py" "$tmp/backend/app/"
    echo update > "$tmp/update-gate/work-node-launch.closed"
    printf '{"status": "in_progress", "step": "work_node_admission", "to_version": "2.0.0"}' > "$tmp/update-status/current.json"
}

@test "release-stale-update-gate resumes a frozen backend and reopens launches once no update holds the lock" {
    stale_gate_env
    run env FAKE_LOG="$tmp/log" bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc --env-file $tmp/.env'; SCRIPT_DIR='$tmp'
        cmd_release_stale_update_gate"
    [ "$status" -eq 0 ]
    grep -q '^unpause args=\[.* unpause backend\]' "$tmp/log"
    [ ! -e "$tmp/update-gate/work-node-launch.closed" ]
    grep -q '"status": "failed"' "$tmp/update-status/current.json"
    grep -qF 'The update stopped before it finished. bioAF is running again and nothing was changed. Retry the update.' "$tmp/update-status/current.json"
}

# absent <grep args>: fails the test when the pattern is found (a bare "! grep" mid-test never fails it).
absent() { if grep -q "$@"; then return 1; fi; }

stale_recover() {
    # stale_recover [env...]: one recovery round with the stubbed Compose; the env file pins the target.
    printf '{"status": "in_progress", "step": "restart", "from_version": "1.0.0", "to_version": "2.0.0"}' > "$tmp/update-status/current.json"
    printf 'BIOAF_IMAGE_TAG=v2.0.0\n' > "$tmp/.env"
    run env FAKE_LOG="$tmp/log" BIOAF_READY_TIMEOUT_SECONDS=5 "$@" bash -c "source '$BIOAF_SCRIPT' >/dev/null
        DC='$tmp/fake-dc --env-file $tmp/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'; sleep() { :; }
        cmd_release_stale_update_gate"
}

@test "a frozen backend is resumed on the release it was running, then confirmed ready" {
    stale_gate_env; stale_recover
    [ "$status" -eq 0 ]
    grep -q '^unpause' "$tmp/log"
    grep -q '^BIOAF_IMAGE_TAG=v1.0.0$' "$tmp/.env"
    [ ! -e "$tmp/update-gate/work-node-launch.closed" ]
}

@test "after the agent records the killed update as failed, the frozen backend's own image is pinned again" {
    # The agent replaces the status with a generic failure that has no from_version (review 4 item 2).
    stale_gate_env
    printf '{"status": "failed", "to_version": "2.0.0", "error": "Update process exited with code 137"}' > "$tmp/update-status/current.json"
    printf 'BIOAF_IMAGE_TAG=v2.0.0\n' > "$tmp/.env"
    run env FAKE_LOG="$tmp/log" BIOAF_READY_TIMEOUT_SECONDS=5 FAKE_BACKEND_IMAGE=ghcr.io/example/bioaf-backend:v1.4.2 bash -c "
        source '$BIOAF_SCRIPT' >/dev/null
        DC='$tmp/fake-dc --env-file $tmp/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'; sleep() { :; }
        cmd_release_stale_update_gate"
    [ "$status" -eq 0 ]
    grep -q '^unpause' "$tmp/log"
    grep -q '^BIOAF_IMAGE_TAG=v1.4.2$' "$tmp/.env"
    [ ! -e "$tmp/update-gate/work-node-launch.closed" ]
    grep -qF 'The update stopped before it finished. bioAF is running again and nothing was changed. Retry the update.' "$tmp/update-status/current.json"
    grep -q '"to_version": "2.0.0"' "$tmp/update-status/current.json"
}

@test "a frozen backend whose release cannot be read is resumed but launches stay paused" {
    # Without its release the target pin would stay, and a later start could replace the backend
    # holding older nodes' keys without the update gate; launches stay closed and the status says so.
    stale_gate_env
    printf '{"status": "failed", "to_version": "2.0.0"}' > "$tmp/update-status/current.json"
    printf 'BIOAF_IMAGE_TAG=v2.0.0\n' > "$tmp/.env"
    run env FAKE_LOG="$tmp/log" BIOAF_READY_TIMEOUT_SECONDS=5 FAKE_BACKEND_IMAGE=sha256:abc bash -c "
        source '$BIOAF_SCRIPT' >/dev/null
        DC='$tmp/fake-dc --env-file $tmp/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'; sleep() { :; }
        cmd_release_stale_update_gate"
    [ "$status" -eq 0 ]
    grep -q '^unpause' "$tmp/log"
    [ -e "$tmp/update-gate/work-node-launch.closed" ]
    grep -qF 'The update stopped before it finished. bioAF is running, but it could not tell which release to keep. Contact support before updating or restarting bioAF.' "$tmp/update-status/current.json"
}

@test "a backend stopped by a killed update is started again and confirmed ready before launches reopen" {
    for state in exited ""; do
        stale_gate_env; stale_recover FAKE_BACKEND_STATE="$state"
        [ "$status" -eq 0 ]
        absent '^unpause' "$tmp/log"
        grep -q '^up args=\[.* up -d backend\]' "$tmp/log"
        [ ! -e "$tmp/update-gate/work-node-launch.closed" ]
        grep -qF 'The update stopped before it finished. bioAF has been restarted. Retry the update.' "$tmp/update-status/current.json"
    done
}

@test "a replacement that is already running is only confirmed, never restarted" {
    stale_gate_env; stale_recover FAKE_BACKEND_STATE=running
    [ "$status" -eq 0 ]
    absent -E '^(unpause|up )' "$tmp/log"
    [ ! -e "$tmp/update-gate/work-node-launch.closed" ]
}

@test "recovery never says bioAF is running when it is not ready, and does not retry at once" {
    stale_gate_env; stale_recover FAKE_BACKEND_STATE=exited FAKE_READY=no
    [ "$status" -eq 0 ]
    [ -e "$tmp/update-gate/work-node-launch.closed" ]
    absent 'running again\|has been restarted' "$tmp/update-status/current.json"
    grep -qF 'The update stopped before it finished and bioAF did not start again. On the bioAF server run ./bioaf start, or contact support.' "$tmp/update-status/current.json"
    : > "$tmp/log"
    stale_recover FAKE_BACKEND_STATE=exited FAKE_READY=no
    absent '^up ' "$tmp/log"
}

@test "release-stale-update-gate leaves a running update alone" {
    stale_gate_env
    python3 -I -c '
import fcntl, sys, time
f = open(sys.argv[1], "a"); fcntl.flock(f, fcntl.LOCK_EX); open(sys.argv[2], "w").close(); time.sleep(8)
' "$tmp/host-state/deployment.lock" "$tmp/held" 9>&- &
    holder=$!
    until [ -e "$tmp/held" ]; do sleep 0.1; done
    run env FAKE_LOG="$tmp/log" bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc --env-file $tmp/.env'; SCRIPT_DIR='$tmp'
        cmd_release_stale_update_gate"
    kill "$holder" 2>/dev/null || true
    [ "$status" -eq 0 ]
    absent '^unpause' "$tmp/log" 2>/dev/null
    [ -e "$tmp/update-gate/work-node-launch.closed" ]
    grep -q '"status": "in_progress"' "$tmp/update-status/current.json"
}

@test "release-stale-update-gate does nothing without a launch pause" {
    stale_gate_env; rm "$tmp/update-gate/work-node-launch.closed"
    run env FAKE_LOG="$tmp/log" bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc --env-file $tmp/.env'; SCRIPT_DIR='$tmp'
        cmd_release_stale_update_gate"
    [ "$status" -eq 0 ]
    [ ! -e "$tmp/log" ]
}

@test "a successful update reopens launches once the new backend is ready" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    gate_run
    [ "$status" -eq 0 ]
    [ ! -e "$tmp/update-gate/work-node-launch.closed" ]
    grep -q '"status": "completed"' "$tmp/update-status/current.json"
}

@test "a marker left by an interrupted update is cleared by the next update" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    mkdir -p "$tmp/update-gate"; echo stale > "$tmp/update-gate/work-node-launch.closed"
    gate_run
    [ "$status" -eq 0 ]
    [ "$(grep -m1 '^readiness' "$tmp/log" | sed 's/.*marker=//')" = no ]
}

@test "a retry with the target already running does not rerun the Work Node gate" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v2.0.0
    printf 'BIOAF_IMAGE_TAG=v2.0.0\n' > "$tmp/.env"
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" FAKE_STATUS_EXEC_FAILS=1 bash -c "
        source '$tmp/harness.sh'; cmd_update 2.0.0 --yes"
    [ "$status" -eq 0 ]
    absent '^readiness' "$tmp/log"
}

@test "nginx refuses Work Node launch POSTs while the update gate marker exists" {
    conf="$BATS_TEST_DIRNAME/../../docker/nginx.conf"
    compose="$BATS_TEST_DIRNAME/../../docker/docker-compose.yml"
    grep -q 'location = /api/v1/work-nodes/sessions' "$conf"
    grep -q -- '-f /etc/nginx/update-gate/work-node-launch.closed' "$conf"
    grep -q 'request_method = POST' "$conf"
    grep -q '\.\./update-gate:/etc/nginx/update-gate:ro' "$compose"
}

@test "update stops at a rejected settings check with the old pin, both old services and the caller's tag" {
    for start in pinned absent exported; do
        tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
        case "$start" in
            pinned)   printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"; caller="env -u BIOAF_IMAGE_TAG" ;;
            absent)   printf 'OTHER=x\n' > "$tmp/.env"; caller="env -u BIOAF_IMAGE_TAG" ;;
            exported) printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"; caller="env BIOAF_IMAGE_TAG=v0.9.9" ;;
        esac
        cp "$tmp/.env" "$tmp/env.before"
        run $caller FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" FAKE_CHECK_STATUS=78 BIOAF_SKIP_RESTART_WARN=1 bash -c "
            source '$tmp/harness.sh'; rc=0; ( cmd_update 2.0.0 --yes ) || rc=\$?; echo \"rc=\$rc caller=\${BIOAF_IMAGE_TAG-unset}\""
        [[ "$output" == *"rc=1"* ]]
        if [ "$start" = exported ]; then [[ "$output" == *"caller=v0.9.9"* ]]; else [[ "$output" == *"caller=unset"* ]]; fi
        # The target was what got checked, whatever the shell exported.
        grep -q '^check .* tag=v2.0.0 ' "$tmp/log"
        cmp -s "$tmp/.env" "$tmp/env.before"
        [ "$(cat "$tmp/state/backend")" = v1.0.0 ] && [ "$(cat "$tmp/state/frontend")" = v1.0.0 ]
        ! grep -qE '^(up|schema_upgrade)' "$tmp/log"
        grep -q '"status": "failed"' "$tmp/update-status/current.json"
        grep -q '"step": "settings_preflight"' "$tmp/update-status/current.json"
        grep -q 'BIOAF_COMPUTE_MODE' "$tmp/update-status/current.json"
        grep -q './bioaf update 2.0.0' "$tmp/update-status/current.json"
        ! grep -qi 'migrat\|database upgrade' "$tmp/update-status/current.json"
    done
}

@test "update reports a settings check that could not run without claiming the settings are invalid" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" FAKE_CHECK_STATUS=1 BIOAF_SKIP_RESTART_WARN=1 bash -c "
        source '$tmp/harness.sh'; cmd_update 2.0.0 --yes"
    [ "$status" -ne 0 ]
    grep -q '"step": "settings_preflight"' "$tmp/update-status/current.json"
    grep -q 'could not be checked' "$tmp/update-status/current.json"
    ! grep -q 'rejected' "$tmp/update-status/current.json"
    grep -q '^BIOAF_IMAGE_TAG=v1.0.0$' "$tmp/.env"
    ! grep -qE '^(up|schema_upgrade)' "$tmp/log"
}

@test "a rejected update, corrected and rerun, brings both services and the pin to the target" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" FAKE_CHECK_STATUS=78 BIOAF_SKIP_RESTART_WARN=1 bash -c "
        source '$tmp/harness.sh'; cmd_update 2.0.0 --yes"
    [ "$status" -ne 0 ]
    [ "$(cat "$tmp/state/backend")" = v1.0.0 ] && [ "$(cat "$tmp/state/frontend")" = v1.0.0 ]
    # The operator corrects the mode and reruns the full update.
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" BIOAF_SKIP_RESTART_WARN=1 bash -c "
        source '$tmp/harness.sh'; cmd_update 2.0.0 --yes"
    [ "$status" -eq 0 ]
    [ "$(cat "$tmp/state/backend")" = v2.0.0 ] && [ "$(cat "$tmp/state/frontend")" = v2.0.0 ]
    grep -q '^BIOAF_IMAGE_TAG=v2.0.0$' "$tmp/.env"
    grep -q '"status": "completed"' "$tmp/update-status/current.json"
}

@test "update recovers a target backend an older updater left restarting with a bad mode" {
    # The older updater pinned v2.0.0 and started it; the backend rejects its mode and restarts, so
    # its status exec fails. After the operator corrects docker/.env, the new updater must apply
    # the env with up before the upgrade exec, which the restarting container cannot serve.
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v2.0.0
    printf 'BIOAF_IMAGE_TAG=v2.0.0\n' > "$tmp/.env"
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" FAKE_STATUS_EXEC_FAILS=1 \
        FAKE_UPGRADE_NEEDS_UP=1 bash -c "source '$tmp/harness.sh'; cmd_update 2.0.0 --yes"
    [ "$status" -eq 0 ]
    [ "$(grep -E '^(check|backup|up|schema_upgrade)' "$tmp/log" | cut -d' ' -f1)" = "$(printf 'check\nbackup\nup\nschema_upgrade')" ]
    ! grep -q 'exec refused' "$tmp/log"
    ! grep -q -- '--force-recreate' "$tmp/log"
    ! grep -q '^pull\|^git ' "$tmp/log"
    [ "$(cat "$tmp/state/backend")" = v2.0.0 ] && [ "$(cat "$tmp/state/frontend")" = v2.0.0 ]
    grep -q '"status": "completed"' "$tmp/update-status/current.json"
    [[ "$output" != *"database upgrade did not complete"* ]]
}

@test "the unsettled retry does not reconcile services when its backup fails" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v2.0.0
    printf 'BIOAF_IMAGE_TAG=v2.0.0\n' > "$tmp/.env"
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" FAKE_STATUS_EXEC_FAILS=1 bash -c "
        source '$tmp/harness.sh'; backup_database() { return 1; }; cmd_update 2.0.0 --yes"
    [ "$status" -ne 0 ]
    grep -q '"step": "backup"' "$tmp/update-status/current.json"
    ! grep -qE '^(up|schema_upgrade)' "$tmp/log"
}

@test "the unsettled retry records a failed restart and does not migrate when up fails" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v2.0.0
    printf 'BIOAF_IMAGE_TAG=v2.0.0\n' > "$tmp/.env"
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" FAKE_STATUS_EXEC_FAILS=1 FAKE_UP_STATUS=1 bash -c "
        source '$tmp/harness.sh'; cmd_update 2.0.0 --yes"
    [ "$status" -ne 0 ]
    grep -q '"status": "failed"' "$tmp/update-status/current.json"
    grep -q '"step": "restart"' "$tmp/update-status/current.json"
    ! grep -q '^schema_upgrade' "$tmp/log"
}

@test "the unsettled retry stops at a rejected check before the backup" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v2.0.0
    printf 'BIOAF_IMAGE_TAG=v2.0.0\n' > "$tmp/.env"
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" FAKE_STATUS_EXEC_FAILS=1 FAKE_CHECK_STATUS=78 bash -c "
        source '$tmp/harness.sh'; cmd_update 2.0.0 --yes"
    [ "$status" -ne 0 ]
    grep -q '"step": "settings_preflight"' "$tmp/update-status/current.json"
    ! grep -qE '^(backup|up|schema_upgrade)' "$tmp/log"
}

@test "migrate stops at rejected settings before waiting for the database or upgrading" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_LOG="$tmp/log" FAKE_CHECK_STATUS=78 bash -c "
        source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc'; SCRIPT_DIR='$tmp'
        wait_for_db() { echo wait_for_db >> '$tmp/log'; }; cmd_migrate"
    [ "$status" -ne 0 ]
    grep -q '^check ' "$tmp/log"
    ! grep -qE '^(wait_for_db|schema_upgrade)' "$tmp/log"
    [[ "$output" == *"BIOAF_COMPUTE_MODE"* ]]
    # Owner-approved change (review round 12, finding 6): the backend is recreated through ./bioaf (managed logging).
    [[ "$output" == *"./bioaf recreate backend"* ]]
    [[ "$output" != *"Database upgrade failed"* ]]
    [ ! -e "$tmp/update-status/current.json" ]
}

@test "migrate reports a settings check that could not run, without claiming invalid settings" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_LOG="$tmp/log" FAKE_CHECK_STATUS=1 bash -c "
        source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc'; wait_for_db() { :; }; cmd_migrate"
    [ "$status" -ne 0 ]
    [[ "$output" == *"could not be checked"* ]]
    [[ "$output" != *"rejected"* ]]
    ! grep -q '^schema_upgrade' "$tmp/log"
}

@test "migrate with valid settings still reports a genuine upgrade failure as one" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_LOG="$tmp/log" FAKE_RUN_STATUS=1 bash -c "
        source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc'; wait_for_db() { :; }; cmd_migrate"
    [ "$status" -ne 0 ]
    [ "$(cut -d' ' -f1 "$tmp/log")" = "$(printf 'check\nschema_upgrade')" ]
    [[ "$output" == *"Database upgrade failed"* ]]
}

@test "update with valid settings still records a genuine upgrade failure at migrate" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" FAKE_RUN_STATUS=1 BIOAF_SKIP_RESTART_WARN=1 bash -c "
        source '$tmp/harness.sh'; cmd_update 2.0.0 --yes"
    [ "$status" -ne 0 ]
    grep -q '"step": "migrate"' "$tmp/update-status/current.json"
}

# ---------------------------------------------------------------------------
# Ops Agent config reconciliation (plan 22). Shell stubs only: the engine, systemctl and sudo are
# fakes, so these prove outcomes and ordering, not that the real agent accepts the parser.
# ---------------------------------------------------------------------------

LEGACY_OPS_CONFIG="$BATS_TEST_DIRNAME/fixtures/ops-agent-config.v0.6.3.yaml"

# cloud_env <tmp>: fake sudo/systemctl/engine on PATH; the agent config lives under <tmp>/etc.
cloud_env() {
    local tmp="$1"
    mkdir -p "$tmp/bin" "$tmp/etc"
    # FAKE_SUDO_FAIL names one privileged command that fails (e.g. cat: an unreadable config).
    # Owner-approved change (review round 8, finding 3): FAKE_SUDO_FAIL_STATUS is the failing status (sudo's own
    # failures can be 1, like grep's "no match"); 2 by default.
    printf '#!/bin/sh\n[ -n "$FAKE_SUDO_FAIL" ] && [ "$1" = "$FAKE_SUDO_FAIL" ] && exit "${FAKE_SUDO_FAIL_STATUS:-2}"\n"$@"\n' > "$tmp/bin/sudo"
    # docker info reports Docker's root directory, where container logs live.
    # docker inspect answers FAKE_INSPECT (name, log driver, installation label, project per running container).
    printf '#!/bin/sh\n[ "$1" = inspect ] && { printf "%%s\\n" "$FAKE_INSPECT"; exit 0; }\n[ "$1" = info ] || exit 1\n[ "${FAKE_DOCKER_STATUS:-0}" = 0 ] || exit "$FAKE_DOCKER_STATUS"\necho "${FAKE_DOCKER_ROOT:-/var/lib/docker}"\n' > "$tmp/bin/docker"
    # Never fetch or run the real agent installer from a test.
    printf '#!/bin/sh\necho "curl $*" >> "$FAKE_LOG"\nexit 1\n' > "$tmp/bin/curl"
    cat > "$tmp/bin/systemctl" <<'STUB'
#!/bin/sh
echo "systemctl $*" >> "$FAKE_LOG"
case "$1" in
    restart) exit "${FAKE_RESTART_STATUS:-0}" ;;
    is-active) exit "${FAKE_ACTIVE_STATUS:-0}" ;;
esac
STUB
    cat > "$tmp/engine" <<'STUB'
#!/bin/sh
echo "engine $*" >> "$FAKE_LOG"
echo "ENGINE-DETAIL-MARKER"
exit "${FAKE_ENGINE_STATUS:-0}"
STUB
    # The effective Compose configuration: FAKE_DELIVERY is what Compose resolves for the backend.
    # Owner-approved change (review round 1, finding 4): it also names the Compose project (FAKE_PROJECT), lists the
    # running containers (FAKE_PS_IDS) and logs each up, so the project binding and compose_up can be checked.
    cat > "$tmp/fake-config" <<'STUB'
#!/bin/sh
[ "${FAKE_CONFIG_STATUS:-0}" = 0 ] || exit "$FAKE_CONFIG_STATUS"
case "$*" in
    *"config --format json"*)
        # Owner-approved change (review round 16, finding 2): it also names the backend image.
        printf '{"name": "%s", "services": {"backend": {"image": "ghcr.io/bioaf/bioaf-backend:%s", "environment": {"BIOAF_LOG_DELIVERY": "%s"}}}}' \
            "${FAKE_PROJECT-docker}" "${FAKE_IMAGE_TAG-${BIOAF_IMAGE_TAG:-latest}}" "${FAKE_DELIVERY-stdout}" ;;
    *" ps -q"*) [ -n "${FAKE_PS_IDS-}" ] && printf '%s\n' $FAKE_PS_IDS; exit 0 ;;
    "up "*|*" up "*) echo "up $0 $*" >> "$FAKE_LOG"; exit "${FAKE_UP_STATUS:-0}" ;;
    *) exit 1 ;;
esac
STUB
    chmod +x "$tmp/bin/sudo" "$tmp/bin/docker" "$tmp/bin/curl" "$tmp/bin/systemctl" "$tmp/engine" "$tmp/fake-config"
    cat > "$tmp/cloud.sh" <<HARNESS
source '$BIOAF_SCRIPT' >/dev/null
export PATH='$tmp/bin':"\$PATH"
# Owner-approved change (plan step 12): the host is verified by cloud_identity_host, and the Compose logging
# override is selected through compose_commands; FAKE_HOST is the verified host ("none" off the cloud).
cloud_identity_host() { echo "\${FAKE_HOST-gce gcp-fixture-project}"; }
compose_commands() { DC="$tmp/fake-config\${COMPOSE_LOGGING_FILE:+ -f \$COMPOSE_LOGGING_FILE}"; }
OPS_AGENT_CONFIG='$tmp/etc/config.yaml'
OPS_AGENT_ENGINE='$tmp/engine'
OPS_AGENT_DETAIL_DIR='$tmp/host-only'
OPS_AGENT_ACTIVE_WAIT=0
DC='$tmp/fake-config'
HARNESS
}

@test "the legacy fixture is the config v0.6.3 shipped, by the hash ./bioaf recognizes" {
    run bash -c "source '$BIOAF_SCRIPT' >/dev/null; echo \"\$OPS_AGENT_LEGACY_SHA256\""
    [ "$output" = "$(shasum -a 256 < "$LEGACY_OPS_CONFIG" | cut -d' ' -f1)" ]
}

@test "a fresh GCE host gets the parser config validated, installed and the agent restarted" {
    tmp="$(mktemp -d)"; cloud_env "$tmp"
    run env FAKE_LOG="$tmp/log" bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -eq 0 ]
    # Owner-approved change (plan step 12): schema v3 of the config, rendered for this installation, is validated
    # for both of the agent's log subagents and both must run after the restart.
    head -1 "$tmp/etc/config.yaml" | grep -q '^# bioaf-managed: ops-agent-config/v3 sha256='
    grep -q 'bioaf_admit' "$tmp/etc/config.yaml"
    grep -q '\^gcp-fixture-project\$' "$tmp/etc/config.yaml"
    ! grep -q '@BIOAF_LOG_INSTALLATION@' "$tmp/etc/config.yaml"
    grep -q '^engine -service=fluentbit -in .*config.yaml.bioaf-staged' "$tmp/log"
    grep -q '^engine -service=otel -in .*config.yaml.bioaf-staged' "$tmp/log"
    grep -q '^systemctl restart google-cloud-ops-agent$' "$tmp/log"
    grep -q '^systemctl is-active --quiet google-cloud-ops-agent-fluent-bit$' "$tmp/log"
    grep -q '^systemctl is-active --quiet google-cloud-ops-agent-opentelemetry-collector$' "$tmp/log"
}

@test "a fresh GCE host where setup installs the agent replaces the package's default config" {
    # The agent package writes its own default config.yaml. bioAF installed the agent in this run, so
    # that file is the package's, not the operator's: it is kept aside and the parser config installed.
    tmp="$(mktemp -d)"; cloud_env "$tmp"
    # Owner-approved change (review round 12, finding 4): the download honors -o (bioAF downloads into a private
    # directory), and the package writes the default google-cloud-ops-agent 2.76.0 ships: comments only.
    cat > "$tmp/bin/curl" <<STUB
#!/bin/sh
echo "curl \$*" >> "\$FAKE_LOG"
out=add-google-cloud-ops-agent-repo.sh
while [ "\$#" -gt 0 ]; do [ "\$1" = -o ] && out="\$2"; shift; done
cat > "\$out" <<'INSTALL'
cp '$tmp/engine' '$tmp/installed-engine'
printf '# Copyright 2020 Google LLC\\n\\n# <== Enter custom agent configurations in this file.\\n# See https://cloud.google.com/stackdriver/docs/solutions/agents/ops-agent/configuration\\n# for more details.\\n' > '$tmp/etc/config.yaml'
INSTALL
STUB
    chmod +x "$tmp/bin/curl"
    run env FAKE_LOG="$tmp/log" bash -c "cd '$tmp' && source '$tmp/cloud.sh'; OPS_AGENT_ENGINE='$tmp/installed-engine'; ensure_cloud_logging" </dev/null
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    head -1 "$tmp/etc/config.yaml" | grep -q '^# bioaf-managed: ops-agent-config/v3 sha256='
    grep -q 'Enter custom agent configurations' "$tmp/etc/config.yaml.package-default"
    [ ! -e "$tmp/add-google-cloud-ops-agent-repo.sh" ]
    grep -q '^systemctl restart google-cloud-ops-agent$' "$tmp/log"
}

@test "an operator's config that existed before setup installed the agent is still kept" {
    tmp="$(mktemp -d)"; cloud_env "$tmp"
    printf 'logging:\n  receivers:\n    mine: {type: files, include_paths: [/x/CUSTOM-MARKER]}\n' > "$tmp/etc/config.yaml"
    cp "$tmp/etc/config.yaml" "$tmp/before"
    cat > "$tmp/bin/curl" <<STUB
#!/bin/sh
echo "cp '$tmp/engine' '$tmp/installed-engine'" > add-google-cloud-ops-agent-repo.sh
STUB
    chmod +x "$tmp/bin/curl"
    run env FAKE_LOG="$tmp/log" bash -c "cd '$tmp' && source '$tmp/cloud.sh'; OPS_AGENT_ENGINE='$tmp/installed-engine'; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ]
    cmp -s "$tmp/etc/config.yaml" "$tmp/before"
    [ ! -e "$tmp/etc/config.yaml.package-default" ]
}

@test "an existing install's legacy config is migrated to the parser config" {
    tmp="$(mktemp -d)"; cloud_env "$tmp"
    cp "$LEGACY_OPS_CONFIG" "$tmp/etc/config.yaml"
    run env FAKE_LOG="$tmp/log" bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -eq 0 ]
    grep -q 'bioaf_admit' "$tmp/etc/config.yaml"
    [[ "$output" == *"migrated"* ]]
}

@test "a current config is not rewritten and the agent is not restarted" {
    tmp="$(mktemp -d)"; cloud_env "$tmp"
    run env FAKE_LOG="$tmp/log" bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    : > "$tmp/log"
    run env FAKE_LOG="$tmp/log" bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -eq 0 ]
    ! grep -q 'systemctl restart' "$tmp/log"
}

@test "a custom agent config is kept, fails the step, and its content is not printed" {
    tmp="$(mktemp -d)"; cloud_env "$tmp"
    printf 'logging:\n  receivers:\n    mine: {type: files, include_paths: [/x/CUSTOM-MARKER]}\n' > "$tmp/etc/config.yaml"
    cp "$tmp/etc/config.yaml" "$tmp/before"
    run env FAKE_LOG="$tmp/log" bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ]
    cmp -s "$tmp/etc/config.yaml" "$tmp/before"
    [[ "$output" != *"CUSTOM-MARKER"* ]] && [[ "$output" != *"field: log"* ]]
    [ -f "$tmp/host-only/ops-agent-config-v3.candidate" ]
    ! grep -q 'systemctl restart' "$tmp/log"
}

@test "a parser config the engine rejects is not installed and the agent keeps running" {
    tmp="$(mktemp -d)"; cloud_env "$tmp"
    cp "$LEGACY_OPS_CONFIG" "$tmp/etc/config.yaml"
    run env FAKE_LOG="$tmp/log" FAKE_ENGINE_STATUS=1 bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ]
    cmp -s "$tmp/etc/config.yaml" "$LEGACY_OPS_CONFIG"
    ! grep -q 'systemctl restart' "$tmp/log"
    [[ "$output" != *"ENGINE-DETAIL-MARKER"* ]]
    grep -q ENGINE-DETAIL-MARKER "$tmp/host-only/ops-agent-config-v3.log"
}

@test "an agent that does not come back on the parser config is restored to a safe config, never the wildcard one" {
    # Owner-approved change (plan step 12 review round 1, finding 2): the legacy config forwards every container's
    # raw output, so it is kept aside (config.yaml.bioaf-unsafe) and the safe fallback is reactivated instead.
    tmp="$(mktemp -d)"; cloud_env "$tmp"
    cp "$LEGACY_OPS_CONFIG" "$tmp/etc/config.yaml"
    run env FAKE_LOG="$tmp/log" FAKE_ACTIVE_STATUS=1 bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ]
    cmp -s "$tmp/etc/config.yaml.bioaf-unsafe" "$LEGACY_OPS_CONFIG"
    ! grep -q '/var/lib/docker/containers' "$tmp/etc/config.yaml"
    [ "$(grep -c '^systemctl restart' "$tmp/log")" -eq 2 ]
}

@test "off GCE nothing is installed or configured" {
    tmp="$(mktemp -d)"; cloud_env "$tmp"
    run env FAKE_LOG="$tmp/log" FAKE_HOST=none bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -eq 0 ]
    [ ! -e "$tmp/etc/config.yaml" ] && [ ! -s "$tmp/log" ]
}

@test "update reconciles the agent config after checkout and before the services restart" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" BIOAF_SKIP_RESTART_WARN=1 bash -c "
        source '$tmp/harness.sh'; ensure_cloud_logging() { [ -n \"\$HOST_LOG_COLLECTION\" ] && return 0; echo cloud_logging >> '$tmp/log'; HOST_LOG_COLLECTION=done; }; cmd_update 2.0.0 --yes"
    [ "$status" -eq 0 ]
    # Owner-approved change (plan step 12): collection is reconciled once, right after the checkout and before
    # the Work Node gate recreates nginx (before 2026-12-31 it ran after the gate).
    [ "$(grep -E '^(git .* checkout |cloud_logging|up )' "$tmp/log" | cut -d' ' -f1)" = "$(printf 'git\ncloud_logging\nup\nup')" ]
    [ "$(grep -n '^cloud_logging' "$tmp/log" | cut -d: -f1)" -lt "$(grep -n -- '--no-deps nginx' "$tmp/log" | cut -d: -f1)" ]
}

@test "an unsettled retry reconciles the agent config before the services restart" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v2.0.0
    printf 'BIOAF_IMAGE_TAG=v2.0.0\n' > "$tmp/.env"
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" FAKE_STATUS_EXEC_FAILS=1 bash -c "
        source '$tmp/harness.sh'; ensure_cloud_logging() { [ -n \"\$HOST_LOG_COLLECTION\" ] && return 0; echo cloud_logging >> '$tmp/log'; HOST_LOG_COLLECTION=none; }; cmd_update 2.0.0 --yes"
    [ "$status" -eq 0 ]
    # Owner-approved change (review round 1, finding 4): the stub reconciles once per process like the real one,
    # since compose_up resolves the route again before each start.
    [ "$(grep -E '^(cloud_logging|up)' "$tmp/log" | cut -d' ' -f1)" = "$(printf 'cloud_logging\nup')" ]
}

@test "a failed agent reconciliation stops the update before the services restart" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" BIOAF_SKIP_RESTART_WARN=1 bash -c "
        source '$tmp/harness.sh'; ensure_cloud_logging() { echo 'RAW-AGENT-DETAIL'; return 1; }; cmd_update 2.0.0 --yes"
    [ "$status" -ne 0 ]
    ! grep -qE '^(up|schema_upgrade)' "$tmp/log"
    [ "$(cat "$tmp/state/backend")" = v1.0.0 ]
    grep -q '"step": "cloud_logging"' "$tmp/update-status/current.json"
    ! grep -q 'RAW-AGENT-DETAIL' "$tmp/update-status/current.json"
}

@test "start reconciles the agent config before starting services and stops if that fails" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    # Owner-approved change (review round 18): the pin is read and written in this test's own docker/.env.
    stubs="DC='$tmp/fake-dc --env-file $tmp/.env'; ENV_FILE='$tmp/.env'; ensure_backups_dir() { :; }; wait_for_db() { :; }; cmd_status() { :; }; sleep() { :; }"
    run env FAKE_LOG="$tmp/log" bash -c "source '$BIOAF_SCRIPT' >/dev/null; $stubs
        ensure_cloud_logging() { [ -n \"\$HOST_LOG_COLLECTION\" ] && return 0; echo cloud_logging >> '$tmp/log'; HOST_LOG_COLLECTION=none; }; cmd_start"
    [ "$status" -eq 0 ]
    # Owner-approved change (review round 1, finding 4): the stub reconciles once per process like the real one.
    [ "$(grep -E '^(cloud_logging|up)' "$tmp/log" | head -2 | cut -d' ' -f1)" = "$(printf 'cloud_logging\nup')" ]
    : > "$tmp/log"
    run env FAKE_LOG="$tmp/log" bash -c "source '$BIOAF_SCRIPT' >/dev/null; $stubs
        ensure_cloud_logging() { return 1; }; cmd_start"
    [ "$status" -ne 0 ]
    ! grep -q '^up' "$tmp/log"
    [[ "$output" != *"All services started"* ]]
}

@test "start brings host maintenance up to date best-effort, and starts services even if that fails" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; mkdir -p "$tmp/host-state"
    stubs="DC='$tmp/fake-dc --env-file $tmp/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'; ensure_pinned_image_tag() { :; }; ensure_backups_dir() { :; }; wait_for_db() { :; }; cmd_status() { :; }; sleep() { :; }; ensure_cloud_logging() { :; }; ensure_update_agent() { :; }"
    run env FAKE_LOG="$tmp/log" bash -c "source '$BIOAF_SCRIPT' >/dev/null; $stubs
        ensure_host_maintenance() { echo \"host_maintenance \$*\" >> '$tmp/log'; return 1; }; cmd_start"
    [ "$status" -eq 0 ]
    grep -qx 'host_maintenance --best-effort' "$tmp/log"
    [ "$(grep -E '^(host_maintenance|up)' "$tmp/log" | head -1 | cut -d' ' -f1)" = host_maintenance ]
    grep -q '^up' "$tmp/log"
}

@test "host maintenance does nothing on a host without systemd" {
    tmp="$(mktemp -d)"
    run env PATH="/usr/bin:/bin" bash -c "source '$BIOAF_SCRIPT' >/dev/null; SCRIPT_DIR='$tmp'
        command() { [ \"\$2\" = systemctl ] && return 1; builtin command \"\$@\"; }
        host_os_policy_reconcile() { echo reconcile; }; host_os_publish_status() { echo publish; }
        ensure_host_maintenance --best-effort"
    [ "$status" -eq 0 ]
    [[ "$output" != *reconcile* ]]
    [[ "$output" != *publish* ]]
}

@test "start resumes a backend left frozen by an update that was killed, before starting services" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; mkdir -p "$tmp/host-state"
    stubs="DC='$tmp/fake-dc --env-file $tmp/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'; ensure_pinned_image_tag() { :; }; ensure_backups_dir() { :; }; wait_for_db() { :; }; cmd_status() { :; }; sleep() { :; }; ensure_cloud_logging() { :; }; ensure_update_agent() { :; }"
    run env FAKE_LOG="$tmp/log" bash -c "source '$BIOAF_SCRIPT' >/dev/null; $stubs; cmd_start"
    [ "$status" -eq 0 ]
    [ "$(grep -E '^(unpause|up)' "$tmp/log" | head -1 | cut -d' ' -f1)" = unpause ]
    grep -q '^unpause args=\[.* unpause backend\]' "$tmp/log"
}

@test "start refuses while a resumed backend's release is unknown, so it cannot replace it without the gate" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; mkdir -p "$tmp/host-state" "$tmp/update-gate"; : > "$tmp/update-gate/release-unknown"
    stubs="DC='$tmp/fake-dc --env-file $tmp/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'; ensure_pinned_image_tag() { :; }; ensure_backups_dir() { :; }; wait_for_db() { :; }; cmd_status() { :; }; sleep() { :; }; ensure_cloud_logging() { :; }; ensure_update_agent() { :; }"
    run env FAKE_LOG="$tmp/log" bash -c "source '$BIOAF_SCRIPT' >/dev/null; $stubs; cmd_start"
    [ "$status" -ne 0 ]
    [[ "$output" == *"could not tell which release to keep"* ]]
    absent '^up ' "$tmp/log"
}

@test "direct delivery on a GCE host without an agent installs and configures nothing" {
    tmp="$(mktemp -d)"; cloud_env "$tmp"
    run env FAKE_LOG="$tmp/log" FAKE_DELIVERY=direct bash -c "source '$tmp/cloud.sh'; OPS_AGENT_ENGINE='$tmp/absent'; ensure_cloud_logging" </dev/null
    [ "$status" -eq 0 ]
    [ ! -e "$tmp/etc/config.yaml" ]
    ! grep -qE '^(curl|engine|systemctl)' "$tmp/log" 2>/dev/null
}

@test "direct delivery is rejected while the agent collects container logs" {
    for existing in legacy managed; do
        tmp="$(mktemp -d)"; cloud_env "$tmp"
        if [ "$existing" = legacy ]; then
            cp "$LEGACY_OPS_CONFIG" "$tmp/etc/config.yaml"
        else
            run env FAKE_LOG="$tmp/log" bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
            [ "$status" -eq 0 ]
        fi
        cp "$tmp/etc/config.yaml" "$tmp/before"; : > "$tmp/log"
        run env FAKE_LOG="$tmp/log" FAKE_DELIVERY=" Direct " bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
        [ "$status" -ne 0 ]
        [[ "$output" == *"BIOAF_LOG_DELIVERY=direct"* ]]
        [[ "$output" == *"ingested twice"* ]]
        cmp -s "$tmp/etc/config.yaml" "$tmp/before"
        ! grep -qE '^(engine|systemctl restart)' "$tmp/log"
    done
}

@test "an unknown delivery value or an unreadable Compose configuration stops before touching the agent" {
    tmp="$(mktemp -d)"; cloud_env "$tmp"
    run env FAKE_LOG="$tmp/log" FAKE_DELIVERY=agent bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ]
    [[ "$output" == *"BIOAF_LOG_DELIVERY"* ]]
    run env FAKE_LOG="$tmp/log" FAKE_CONFIG_STATUS=1 bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ]
    [ ! -e "$tmp/etc/config.yaml" ]
    ! grep -qE '^(curl|engine|systemctl)' "$tmp/log" 2>/dev/null
}

@test "the delivery comes from the effective Compose configuration, env file and shell override included" {
    tmp="$(mktemp -d)"
    mkdir -p "$tmp/docker"
    cp "$BATS_TEST_DIRNAME/../../docker/docker-compose.yml" "$tmp/docker/"
    if ! docker compose version >/dev/null 2>&1; then skip "docker compose is not available"; fi
    printf 'BIOAF_LOG_DELIVERY=direct\n' > "$tmp/.env"
    run bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='docker compose -f $tmp/docker/docker-compose.yml --env-file $tmp/.env'; effective_log_delivery"
    [ "$output" = direct ]
    run env BIOAF_LOG_DELIVERY=stdout bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='docker compose -f $tmp/docker/docker-compose.yml --env-file $tmp/.env'; effective_log_delivery"
    [ "$output" = stdout ]
    : > "$tmp/.env"
    run env -u BIOAF_LOG_DELIVERY bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='docker compose -f $tmp/docker/docker-compose.yml --env-file $tmp/.env'; effective_log_delivery"
    [ "$output" = stdout ]
}

# ---------------------------------------------------------------------------
# The first update from the previous release (plan 22). That release's own cmd_update runs from
# memory; the only new code it executes before restarting the services is the target's
# `install.sh ensure-encryption-key` (every updater since v0.13.1 runs it after checkout). The
# fixture is v2026.11.21's ./bioaf, verbatim.
# ---------------------------------------------------------------------------

OLD_BIOAF="$BATS_TEST_DIRNAME/fixtures/bioaf.v2026.11.21"

# old_update_env <tmp>: update_env, but driven by the previous release's updater, with the target's
# real install.sh and a target ./bioaf whose ensure-cloud-logging records the call.
old_update_env() {
    local tmp="$1" fixture="${2:-$OLD_BIOAF}"
    update_env "$tmp" v1.0.0
    sed -i.bak "s|source '$BIOAF_SCRIPT'|source '$fixture'|" "$tmp/harness.sh"
    cp "$BATS_TEST_DIRNAME/../../install.sh" "$tmp/install.sh"
    mkdir -p "$tmp/scripts"; cp "$BATS_TEST_DIRNAME/../../scripts/update_host_io.py" "$tmp/scripts/"
    mkdir -p "$tmp/installer"; cp "$BATS_TEST_DIRNAME/../../installer/host_prereqs.sh" "$tmp/installer/"
    cat > "$tmp/bioaf" <<'STUB'
#!/usr/bin/env bash
echo "target-bioaf $*" >> "$FAKE_LOG"
[ "$1" = ensure-update-agent ] && exit "${FAKE_AGENT_HOOK_STATUS:-${FAKE_HOOK_STATUS:-0}}"
exit "${FAKE_HOOK_STATUS:-0}"
STUB
    chmod +x "$tmp/bioaf"
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
}

# Owner-approved change (2026-11-24, plan 03A): an older updater no longer restarts the services.
# The target's hook prepares only the host update agent and refuses, so the backend that may hold
# older Work Nodes' sync keys keeps running; the retry runs the new updater and its safety check.
@test "every supported older updater only prepares the update helper and leaves the services running" {
    for fixture in v0.13.0 v0.13.1 v2026.11.20 v2026.11.21; do
        tmp="$(mktemp -d)"; make_fake_dc "$tmp"; old_update_env "$tmp" "$BATS_TEST_DIRNAME/fixtures/bioaf.$fixture"
        cp "$tmp/.env" "$tmp/env.before"
        run env -u BIOAF_IMAGE_TAG -u BIOAF_UPDATE_GATE FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" BIOAF_SKIP_RESTART_WARN=1 bash -c "
            source '$tmp/harness.sh'; cmd_update 2.0.0 --yes"
        [ "$status" -ne 0 ] || { echo "$fixture proceeded"; false; }
        # Host-only preparation: the agent, nothing else.
        grep -q '^target-bioaf ensure-update-agent' "$tmp/log"
        absent '^target-bioaf ensure-cloud-logging' "$tmp/log"
        ! grep -qE '^(pull|up |schema_upgrade)' "$tmp/log" || { echo "$fixture restarted"; false; }
        cmp -s "$tmp/.env" "$tmp/env.before" || { echo "$fixture changed docker/.env"; false; }
        [ "$(cat "$tmp/state/backend")" = v1.0.0 ] && [ "$(cat "$tmp/state/frontend")" = v1.0.0 ]
        [[ "$output" == *"The update helper is ready. bioAF and your work nodes are still running. Retry the update to continue."* ]]
        # The older updater records its own fixed error; the prepared agent turns it into the instruction.
        grep -q '"status": "failed"' "$tmp/update-status/current.json"
        grep -q '"outcome": "prepared"' "$tmp/host-state/update-preparation.json"
        python3 -I "$tmp/scripts/update_host_io.py" normalize-prepared-failure "$tmp"
        grep -q 'Retry the update to continue.' "$tmp/update-status/current.json" || { echo "$fixture not normalized"; cat "$tmp/update-status/current.json"; false; }
    done
}

@test "an older updater whose helper preparation fails reports it and is never normalized" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; old_update_env "$tmp"
    run env -u BIOAF_IMAGE_TAG -u BIOAF_UPDATE_GATE FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" FAKE_AGENT_HOOK_STATUS=1 BIOAF_SKIP_RESTART_WARN=1 bash -c "
        source '$tmp/harness.sh'; cmd_update 2.0.0 --yes"
    [ "$status" -ne 0 ]
    absent -E '^(pull|up |schema_upgrade)' "$tmp/log"
    [[ "$output" != *"The update helper is ready"* ]]
    grep -q '"outcome": "failed"' "$tmp/host-state/update-preparation.json"
    python3 -I "$tmp/scripts/update_host_io.py" normalize-prepared-failure "$tmp"
    absent 'Retry the update to continue.' "$tmp/update-status/current.json"
}

@test "a failed reconciliation stops the previous release's update before the services restart" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; old_update_env "$tmp"
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" FAKE_HOOK_STATUS=1 BIOAF_SKIP_RESTART_WARN=1 bash -c "
        source '$tmp/harness.sh'; cmd_update 2.0.0 --yes"
    [ "$status" -ne 0 ]
    ! grep -qE '^(up|schema_upgrade)' "$tmp/log"
    [ "$(cat "$tmp/state/backend")" = v1.0.0 ]
    grep -q '"status": "failed"' "$tmp/update-status/current.json"
}

@test "the current updater reconciles once, under its own cloud_logging step" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; old_update_env "$tmp"
    sed -i.bak "s|source '$OLD_BIOAF'|source '$BIOAF_SCRIPT'|" "$tmp/harness.sh"
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" BIOAF_SKIP_RESTART_WARN=1 bash -c "
        source '$tmp/harness.sh'; ensure_cloud_logging() { [ -n \"\$HOST_LOG_COLLECTION\" ] && return 0; echo cloud_logging >> '$tmp/log'; HOST_LOG_COLLECTION=done; }; cmd_update 2.0.0 --yes"
    [ "$status" -eq 0 ]
    ! grep -q '^target-bioaf ensure-cloud-logging' "$tmp/log"
    [ "$(grep -c '^cloud_logging' "$tmp/log")" -eq 1 ]
}

@test "ensure-cloud-logging is a host command of ./bioaf" {
    tmp="$(mktemp -d)"; mkdir -p "$tmp/bin"
    printf '#!/bin/sh\nexit 7\n' > "$tmp/bin/curl"; chmod +x "$tmp/bin/curl"
    run env PATH="$tmp/bin:$PATH" bash "$BIOAF_SCRIPT" ensure-cloud-logging
    [ "$status" -eq 0 ]
    [[ "$output" != *"Unknown command"* ]]
}

# direct_run <tmp> [env...]: ensure_cloud_logging in direct delivery.
direct_run() {
    local tmp="$1"; shift
    run env FAKE_LOG="$tmp/log" FAKE_DELIVERY=direct "$@" bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
}

@test "direct delivery accepts only an absent, comment-only or operator-marked agent config" {
    tmp="$(mktemp -d)"; cloud_env "$tmp"
    direct_run "$tmp"
    [ "$status" -eq 0 ]
    printf '# The agent package default: everything commented out.\n\n#logging:\n#  receivers: {}\n' > "$tmp/etc/config.yaml"
    direct_run "$tmp"
    [ "$status" -eq 0 ]
    printf '# bioaf-log-delivery: no-container-logs\nlogging:\n  receivers:\n    app: {type: files, include_paths: [/var/log/myapp/*.log]}\n' > "$tmp/etc/config.yaml"
    cp "$tmp/etc/config.yaml" "$tmp/before"
    direct_run "$tmp"
    [ "$status" -eq 0 ]
    cmp -s "$tmp/etc/config.yaml" "$tmp/before"
    ! grep -qE '^(curl|engine|systemctl)' "$tmp/log" 2>/dev/null
}

@test "direct delivery rejects any other agent config as unrecognized, whatever it collects" {
    for config in \
        'logging:\n  receivers:\n    c: {type: files, include_paths: [/var/lib/docker/containers/ab*/*.log]}\n' \
        'logging:\n  receivers:\n    app: {type: files, include_paths: [/var/log/myapp/*.log]}\n' \
        'metrics:\n  receivers: {}\n'; do
        tmp="$(mktemp -d)"; cloud_env "$tmp"
        printf "$config" > "$tmp/etc/config.yaml"
        cp "$tmp/etc/config.yaml" "$tmp/before"
        direct_run "$tmp"
        [ "$status" -ne 0 ]
        [[ "$output" == *"not recognized"* ]]
        [[ "$output" == *"bioaf-log-delivery: no-container-logs"* ]]
        cmp -s "$tmp/etc/config.yaml" "$tmp/before"
    done
}

@test "direct delivery rejects an agent config that cannot be inspected" {
    tmp="$(mktemp -d)"; cloud_env "$tmp"
    cp "$LEGACY_OPS_CONFIG" "$tmp/etc/config.yaml"
    direct_run "$tmp" FAKE_SUDO_FAIL=cat
    [ "$status" -ne 0 ]
    [[ "$output" == *"could not be inspected"* ]]
    # A directory that cannot be searched cannot show that the config is absent.
    rm "$tmp/etc/config.yaml"; chmod 000 "$tmp/etc"
    direct_run "$tmp" FAKE_SUDO_FAIL=test
    chmod 755 "$tmp/etc"
    [ "$status" -ne 0 ]
    [[ "$output" == *"could not be inspected"* ]]
}

# ---------------------------------------------------------------------------
# Update-agent unit reconciliation and activation (plan 23). sudo, systemctl, systemd-analyze and
# systemd-run are stubs, so these prove outcomes and ordering on this machine, not systemd itself.
# ---------------------------------------------------------------------------

REPO_ROOT="$BATS_TEST_DIRNAME/../.."

# agent_env <tmp>: a checkout at <tmp>/repo (the files the reconciliation reads), stub privileged
# tools on PATH, and <tmp>/agent.sh, a harness that sources ./bioaf and points it at them.
#   FAKE_MAINPID            what `systemctl show -p MainPID` reports (default 0: not running)
#   FAKE_SHOW_STATUS        exit of `systemctl show` (default 0: it reports FAKE_MAINPID)
#   FAKE_ACTIVE_STATUS      exit of `systemctl is-active` (default 0)
#   FAKE_<OP>_STATUS        exit of systemctl daemon-reload/enable/start/restart (OP upper-cased,
#                           RELOAD for daemon-reload); FAKE_RESTART_FAILS_ONCE=1 fails only the first
#   FAKE_VERIFY_STATUS      exit of systemd-analyze verify;  FAKE_RUN_STATUS  exit of systemd-run
#   FAKE_DIES_AFTER_START=1  the agent is active on the first check after a start, then not
#   FAKE_RESTART_HOOK=<file>  restart first runs <file> with bash (to interleave events)
#   FAKE_RESTART_MARK=<file>  restart also logs whether <file> existed at that moment
#   FAKE_WAITER_ACTIVE_STATUS  exit of `systemctl is-active` for the waiter unit (default 3: none)
agent_env() {
    local tmp="$1"
    mkdir -p "$tmp/bin" "$tmp/etc" "$tmp/repo/docker" "$tmp/repo/scripts" "$tmp/repo/installer"
    cp "$REPO_ROOT/docker/bioaf-update-agent.service" "$tmp/repo/docker/"
    cp "$REPO_ROOT/scripts/update-agent.sh" "$REPO_ROOT/scripts/update_host_io.py" "$tmp/repo/scripts/"
    cp -R "$REPO_ROOT/installer/update-agent-legacy" "$tmp/repo/installer/"
    cp "$REPO_ROOT/installer/host_prereqs.sh" "$tmp/repo/installer/"
    printf '#!/bin/sh\n"$@"\n' > "$tmp/bin/sudo"
    cat > "$tmp/bin/systemctl" <<'STUB'
#!/usr/bin/env bash
echo "systemctl $*" >> "$FAKE_LOG"
case "$1" in
    show) [ "${FAKE_SHOW_STATUS:-0}" = 0 ] || exit "$FAKE_SHOW_STATUS"; echo "${FAKE_MAINPID:-0}" ;;
    is-active)
        [ "$3" = bioaf-update-agent-activation ] && exit "${FAKE_WAITER_ACTIVE_STATUS:-3}"
        if [ -e "$FAKE_LOG.started" ]; then
            # FAKE_DIES_AFTER_START=1: active on the first check after a start, then gone.
            if [ "${FAKE_DIES_AFTER_START:-0}" = 1 ]; then
                [ -e "$FAKE_LOG.checked" ] && exit 3
                : > "$FAKE_LOG.checked"
            fi
            exit 0
        fi
        exit "${FAKE_ACTIVE_STATUS:-0}" ;;
    daemon-reload) exit "${FAKE_RELOAD_STATUS:-0}" ;;
    enable) exit "${FAKE_ENABLE_STATUS:-0}" ;;
    start) [ "${FAKE_START_STATUS:-0}" = 0 ] && : > "$FAKE_LOG.started"; exit "${FAKE_START_STATUS:-0}" ;;
    restart)
        if [ -n "${FAKE_RESTART_HOOK:-}" ]; then bash "$FAKE_RESTART_HOOK"; fi
        if [ -n "${FAKE_RESTART_MARK:-}" ]; then
            if [ -e "$FAKE_RESTART_MARK" ]; then echo restart-after-updater; else echo restart-during-updater; fi >> "$FAKE_LOG"
        fi
        if [ "${FAKE_RESTART_FAILS_ONCE:-0}" = 1 ] && [ ! -e "$FAKE_LOG.restarted" ]; then : > "$FAKE_LOG.restarted"; exit 1; fi
        [ "${FAKE_RESTART_STATUS:-0}" = 0 ] && : > "$FAKE_LOG.started"
        exit "${FAKE_RESTART_STATUS:-0}" ;;
esac
STUB
    cat > "$tmp/bin/systemd-analyze" <<'STUB'
#!/usr/bin/env bash
echo "systemd-analyze $* name=${2##*/} first=$(head -1 "$2")" >> "$FAKE_LOG"
echo "VERIFY-DETAIL-MARKER"
exit "${FAKE_VERIFY_STATUS:-0}"
STUB
    cat > "$tmp/bin/systemd-run" <<'STUB'
#!/usr/bin/env bash
echo "systemd-run $*" >> "$FAKE_LOG"
exit "${FAKE_RUN_STATUS:-0}"
STUB
    chmod +x "$tmp/bin"/*
    cat > "$tmp/agent.sh" <<HARNESS
source '$BIOAF_SCRIPT' >/dev/null
export PATH='$tmp/bin':"\$PATH"
SCRIPT_DIR='$tmp/repo'
UPDATE_AGENT_UNIT='$tmp/etc/bioaf-update-agent.service'
UPDATE_AGENT_ACTIVE_WAIT=0
UPDATE_AGENT_SETTLE=0
HARNESS
}

# legacy_unit <tmp> <version>: the unit an earlier release's setup wrote for this checkout.
legacy_unit() {
    sed -e "s|__BIOAF_DIR__|$1/repo|g" -e "s|__BIOAF_USER__|$(whoami)|g" -e "s|__BIOAF_GROUP__|$(id -gn)|g" \
        "$REPO_ROOT/installer/update-agent-legacy/$2.service"
}

ensure_agent() {
    rm -f "$tmp/log.started" "$tmp/log.checked"
    run env FAKE_LOG="$tmp/log" "$@" bash -c "source '$tmp/agent.sh'; ensure_update_agent" </dev/null
}

record_agent_code() {
    python3 -I "$tmp/repo/scripts/update_host_io.py" record-agent-code "$tmp/repo"
}

@test "a fresh host gets the rendered unit verified, installed, enabled and started" {
    tmp="$(mktemp -d)"; agent_env "$tmp"
    ensure_agent
    [ "$status" -eq 0 ]
    unit="$tmp/etc/bioaf-update-agent.service"
    head -1 "$unit" | grep -q '^# bioaf-managed: update-agent-unit/v1 sha256='
    grep -qx "ExecStart=$tmp/repo/scripts/update-agent.sh" "$unit"
    grep -qx "WorkingDirectory=$tmp/repo" "$unit"
    grep -qx "User=$(whoami)" "$unit" && grep -qx "Group=$(id -gn)" "$unit"
    ! grep -q '__BIOAF_' "$unit"
    grep -q '^systemd-analyze verify .* name=bioaf-update-agent.service first=# bioaf-managed: update-agent-unit/v1' "$tmp/log"
    [ "$(grep -E '^systemctl (daemon-reload|enable|restart)' "$tmp/log")" = \
      "$(printf 'systemctl daemon-reload\nsystemctl enable bioaf-update-agent\nsystemctl restart bioaf-update-agent')" ]
}

@test "a unit an earlier release wrote for this checkout is migrated, not accepted for its paths" {
    local v
    for v in v0.6.5 v0.11.5; do
        tmp="$(mktemp -d)"; agent_env "$tmp"
        legacy_unit "$tmp" "$v" > "$tmp/etc/bioaf-update-agent.service"
        ensure_agent
        [ "$status" -eq 0 ]
        [[ "$output" == *"migrated"* ]]
        head -1 "$tmp/etc/bioaf-update-agent.service" | grep -q '^# bioaf-managed: update-agent-unit/v1'
        grep -q '^systemctl restart bioaf-update-agent' "$tmp/log"
    done
}

@test "a current unit with a current running agent is neither rewritten nor restarted" {
    tmp="$(mktemp -d)"; agent_env "$tmp"
    ensure_agent
    record_agent_code
    cp -p "$tmp/etc/bioaf-update-agent.service" "$tmp/before"
    : > "$tmp/log"
    ensure_agent
    [ "$status" -eq 0 ]
    cmp -s "$tmp/etc/bioaf-update-agent.service" "$tmp/before"
    ! grep -qE '^(systemd-analyze|systemctl (daemon-reload|enable|start|restart))' "$tmp/log"
}

@test "a stopped agent with a current unit is started without rewriting the unit" {
    tmp="$(mktemp -d)"; agent_env "$tmp"
    ensure_agent; record_agent_code
    : > "$tmp/log"
    ensure_agent FAKE_ACTIVE_STATUS=3
    grep -q '^systemctl start bioaf-update-agent' "$tmp/log"
    ! grep -qE '^(systemd-analyze|systemctl daemon-reload)' "$tmp/log"
}

@test "a stopped agent that cannot be started fails the step" {
    tmp="$(mktemp -d)"; agent_env "$tmp"
    ensure_agent; record_agent_code
    ensure_agent FAKE_ACTIVE_STATUS=3 FAKE_START_STATUS=1
    [ "$status" -ne 0 ]
}

@test "a running agent older than the code on disk is restarted even when the unit is unchanged" {
    tmp="$(mktemp -d)"; agent_env "$tmp"
    ensure_agent; record_agent_code
    echo '# newer agent code' >> "$tmp/repo/scripts/update-agent.sh"
    : > "$tmp/log"
    ensure_agent
    [ "$status" -eq 0 ]
    grep -q '^systemctl restart bioaf-update-agent' "$tmp/log"
    ! grep -q '^systemctl daemon-reload' "$tmp/log"
}

@test "a custom unit is kept, fails the step, and its content is not printed" {
    tmp="$(mktemp -d)"; agent_env "$tmp"
    legacy_unit "$tmp" v0.11.5 | sed 's|^RestartSec=5|RestartSec=30 # CUSTOM-MARKER|' > "$tmp/etc/bioaf-update-agent.service"
    cp "$tmp/etc/bioaf-update-agent.service" "$tmp/before"
    ensure_agent
    [ "$status" -ne 0 ]
    cmp -s "$tmp/etc/bioaf-update-agent.service" "$tmp/before"
    [[ "$output" != *"CUSTOM-MARKER"* ]] && [[ "$output" != *"ExecStart"* ]]
    [ -f "$tmp/repo/host-only/update-agent-unit-v1.candidate" ]
    ! grep -qE '^systemctl (daemon-reload|restart|start)' "$tmp/log"
}

@test "a unit rendered for another checkout or user is custom, not recognized" {
    tmp="$(mktemp -d)"; agent_env "$tmp"
    legacy_unit "$tmp" v0.11.5 | sed "s|$tmp/repo|/opt/other-bioaf|g" > "$tmp/etc/bioaf-update-agent.service"
    cp "$tmp/etc/bioaf-update-agent.service" "$tmp/before"
    ensure_agent
    [ "$status" -ne 0 ]
    cmp -s "$tmp/etc/bioaf-update-agent.service" "$tmp/before"
}

@test "an operator-managed unit is kept, and a stopped agent is still started" {
    tmp="$(mktemp -d)"; agent_env "$tmp"
    { echo '# bioaf-managed: operator'; legacy_unit "$tmp" v0.11.5; } > "$tmp/etc/bioaf-update-agent.service"
    cp "$tmp/etc/bioaf-update-agent.service" "$tmp/before"
    record_agent_code
    ensure_agent FAKE_ACTIVE_STATUS=3
    [ "$status" -eq 0 ]
    cmp -s "$tmp/etc/bioaf-update-agent.service" "$tmp/before"
    grep -q '^systemctl start bioaf-update-agent' "$tmp/log"
}

@test "a checkout path or account name the unit cannot carry safely is refused before anything is written" {
    tmp="$(mktemp -d)"; agent_env "$tmp"
    mv "$tmp/repo" "$tmp/my repo"
    sed -i.bak "s|$tmp/repo|$tmp/my repo|" "$tmp/agent.sh"
    ensure_agent
    [ "$status" -ne 0 ]
    [ ! -e "$tmp/etc/bioaf-update-agent.service" ]
    ! grep -q '^systemctl' "$tmp/log" 2>/dev/null
    tmp="$(mktemp -d)"; agent_env "$tmp"
    printf '#!/bin/sh\nprintf "evil\\nUser=root\\n"\n' > "$tmp/bin/whoami"; chmod +x "$tmp/bin/whoami"
    ensure_agent
    [ "$status" -ne 0 ]
    [ ! -e "$tmp/etc/bioaf-update-agent.service" ]
}

@test "a unit systemd-analyze rejects is not installed and the agent is not restarted" {
    tmp="$(mktemp -d)"; agent_env "$tmp"
    legacy_unit "$tmp" v0.11.5 > "$tmp/etc/bioaf-update-agent.service"
    cp "$tmp/etc/bioaf-update-agent.service" "$tmp/before"
    ensure_agent FAKE_VERIFY_STATUS=1
    [ "$status" -ne 0 ]
    cmp -s "$tmp/etc/bioaf-update-agent.service" "$tmp/before"
    ! grep -qE '^systemctl (daemon-reload|restart)' "$tmp/log"
    [[ "$output" != *"VERIFY-DETAIL-MARKER"* ]]
    grep -q VERIFY-DETAIL-MARKER "$tmp/repo/host-only/update-agent-unit-v1.log"
}

@test "a failed reload, enable or restart restores the previous unit and reactivates it" {
    local fail
    for fail in FAKE_RELOAD_STATUS=1 FAKE_ENABLE_STATUS=1 FAKE_RESTART_FAILS_ONCE=1; do
        tmp="$(mktemp -d)"; agent_env "$tmp"
        legacy_unit "$tmp" v0.11.5 > "$tmp/etc/bioaf-update-agent.service"
        cp "$tmp/etc/bioaf-update-agent.service" "$tmp/before"
        ensure_agent "$fail"
        [ "$status" -ne 0 ]
        [[ "$output" == *"activation_failed"* ]] || [[ "$output" == *"rollback_failed"* ]]
        cmp -s "$tmp/etc/bioaf-update-agent.service" "$tmp/before"
    done
    # Only the restart failed once: the previous unit came back.
    [[ "$output" == *"activation_failed"* ]]
}

@test "when reactivating the previous unit also fails, the step reports a failed rollback" {
    tmp="$(mktemp -d)"; agent_env "$tmp"
    legacy_unit "$tmp" v0.11.5 > "$tmp/etc/bioaf-update-agent.service"
    ensure_agent FAKE_RESTART_STATUS=1
    [ "$status" -ne 0 ]
    [[ "$output" == *"rollback_failed"* ]]
}

# Review round 4, finding 2: a unit an operator takes over while a failed restart is being rolled back is never
# overwritten by the restore; the recovery record and backup are kept for them.
@test "a unit taken over during a failed activation is not overwritten by the rollback" {
    tmp="$(mktemp -d)"; agent_env "$tmp"
    legacy_unit "$tmp" v0.11.5 > "$tmp/etc/bioaf-update-agent.service"
    printf '#!/usr/bin/env bash\nprintf "# bioaf-managed: operator\\nOPERATOR-UNIT\\n" > %q\n' "$tmp/etc/bioaf-update-agent.service" > "$tmp/takeover"
    ensure_agent FAKE_RESTART_STATUS=1 FAKE_RESTART_HOOK="$tmp/takeover"
    [ "$status" -ne 0 ]
    [[ "$output" == *"rollback_failed"* ]] || { echo "$output"; false; }
    grep -q OPERATOR-UNIT "$tmp/etc/bioaf-update-agent.service"
    [ -e "$tmp/etc/bioaf-update-agent.service.bioaf-activating" ] && [ -e "$tmp/etc/bioaf-update-agent.service.bioaf-previous" ]
}

@test "the step's failure reaches callers that use it in a condition" {
    tmp="$(mktemp -d)"; agent_env "$tmp"
    run env FAKE_LOG="$tmp/log" FAKE_VERIFY_STATUS=1 bash -c "source '$tmp/agent.sh'
        if ensure_update_agent >/dev/null; then echo IF-SAW-SUCCESS; fi
        ensure_update_agent >/dev/null || echo OR-SAW-FAILURE" </dev/null
    [[ "$output" != *"IF-SAW-SUCCESS"* ]]
    [[ "$output" == *"OR-SAW-FAILURE"* ]]
}

@test "off systemd nothing is installed" {
    tmp="$(mktemp -d)"; agent_env "$tmp"
    run env FAKE_LOG="$tmp/log" bash -c "source '$tmp/agent.sh'; command() { [ \"\$2\" = systemctl ] && return 1; builtin command \"\$@\"; }; ensure_update_agent" </dev/null
    [ "$status" -eq 0 ]
    [ ! -e "$tmp/etc/bioaf-update-agent.service" ]
}

# busy_agent <tmp> <seconds>: a stand-in agent process whose only child is an updater for <seconds>,
# then its poll sleep; touches <tmp>/updater-done when the updater ends. Sets AGENT_PID.
busy_agent() {
    bash -c "perl -e 'sleep $2'; : > '$1/updater-done'; while :; do sleep 1; done" </dev/null >/dev/null 2>&1 &
    AGENT_PID=$!
    sleep 0.3
}

# polling_agent <tmp>: a stand-in agent that polls every second and starts an updater (perl, 5 s) as
# soon as <tmp>/trigger appears, the way the real agent picks up a trigger. Sets AGENT_PID. (macOS
# pgrep does not list an exited, unreaped child, so a short poll sleep could vanish while held.)
polling_agent() {
    bash -c "while :; do if [ -e '$1/trigger' ]; then rm -f '$1/trigger'; perl -e 'sleep 5'; fi; sleep 1; done" </dev/null >/dev/null 2>&1 &
    AGENT_PID=$!
    sleep 0.3
}

# A restart hook that delivers a trigger at the worst moment (after any idle check, before the
# restart) and records whether the agent got to start an updater before being restarted.
race_hook() {
    cat > "$tmp/race-hook" <<HOOK
: > '$tmp/trigger'
sleep 1.5
if pgrep -P $AGENT_PID -x perl >/dev/null; then echo updater-started-before-restart; else echo no-updater-before-restart; fi >> '$tmp/log'
case "\$(ps -o stat= -p $AGENT_PID)" in *T*) echo restart-while-held ;; *) echo restart-while-running ;; esac >> '$tmp/log'
# A real restart replaces the agent, leaving the trigger to the new one; the stand-in is not replaced.
rm -f '$tmp/trigger'
HOOK
}

not_stopped() { case "$(ps -o stat= -p "$1")" in *T*) return 1 ;; esac; }

waiter_env() {
    # The checkout's own ./bioaf, with the unit path and wait times pointed at the test.
    sed -e "s|^UPDATE_AGENT_UNIT=.*|UPDATE_AGENT_UNIT='$tmp/etc/bioaf-update-agent.service'|" \
        -e "s|^UPDATE_AGENT_ACTIVE_WAIT=.*|UPDATE_AGENT_ACTIVE_WAIT=0|" -e "s|^UPDATE_AGENT_SETTLE=.*|UPDATE_AGENT_SETTLE=0|" \
        "$BIOAF_SCRIPT" > "$tmp/repo/bioaf"
    cp "$REPO_ROOT/scripts/update-agent-activate.sh" "$tmp/repo/scripts/"
    mkdir -p "$tmp/repo/installer"; cp "$REPO_ROOT/installer/managed_file.sh" "$REPO_ROOT/installer/output.sh" "$tmp/repo/installer/"
}

# run_waiter [env...]: the transient unit's command, as systemd runs it, against the stubs.
run_waiter() {
    rm -f "$tmp/log.started" "$tmp/log.checked"
    run env FAKE_LOG="$tmp/log" PATH="$tmp/bin:$PATH" "$@" \
        perl -e 'alarm 40; exec @ARGV' /bin/bash "$tmp/repo/scripts/update-agent-activate.sh" </dev/null
}

@test "an agent with an update in flight is left alone: nothing changes now and a waiter is scheduled" {
    tmp="$(mktemp -d)"; agent_env "$tmp"
    busy_agent "$tmp" 30
    legacy_unit "$tmp" v0.11.5 > "$tmp/etc/bioaf-update-agent.service"
    cp "$tmp/etc/bioaf-update-agent.service" "$tmp/before"
    ensure_agent FAKE_MAINPID="$AGENT_PID"
    not_stopped "$AGENT_PID"; kill "$AGENT_PID" 2>/dev/null || true
    [ "$status" -eq 0 ]
    cmp -s "$tmp/etc/bioaf-update-agent.service" "$tmp/before"
    ! grep -qE '^(systemd-analyze|systemctl (daemon-reload|restart|start))' "$tmp/log"
    grep -q "^systemd-run --unit=bioaf-update-agent-activation .*--uid=$(whoami) --gid=$(id -gn) .*/scripts/update-agent-activate.sh\$" "$tmp/log"
    [[ "$output" == *"when that update finishes"* ]]
}

@test "a trigger arriving after the idle check cannot start an update before the restart" {
    tmp="$(mktemp -d)"; agent_env "$tmp"
    polling_agent "$tmp"; race_hook
    legacy_unit "$tmp" v0.11.5 > "$tmp/etc/bioaf-update-agent.service"
    ensure_agent FAKE_MAINPID="$AGENT_PID" FAKE_RESTART_HOOK="$tmp/race-hook"
    not_stopped "$AGENT_PID"; kill "$AGENT_PID" 2>/dev/null || true
    [ "$status" -eq 0 ]
    grep -qx no-updater-before-restart "$tmp/log"
    grep -qx restart-while-held "$tmp/log"
    ! grep -q updater-started-before-restart "$tmp/log"
}

@test "an agent whose state cannot be read is not treated as stopped: nothing changes" {
    tmp="$(mktemp -d)"; agent_env "$tmp"
    legacy_unit "$tmp" v0.11.5 > "$tmp/etc/bioaf-update-agent.service"
    cp "$tmp/etc/bioaf-update-agent.service" "$tmp/before"
    ensure_agent FAKE_SHOW_STATUS=1
    [ "$status" -ne 0 ]
    cmp -s "$tmp/etc/bioaf-update-agent.service" "$tmp/before"
    ! grep -qE '^(systemd-analyze|systemctl (daemon-reload|restart|start))|^systemd-run' "$tmp/log"
    [[ "$output" == *"state"* ]]
}

@test "concurrent reconciliations are serialized: neither can resume the agent during the other's hold" {
    tmp="$(mktemp -d)"; agent_env "$tmp"
    polling_agent "$tmp"; race_hook
    legacy_unit "$tmp" v0.11.5 > "$tmp/etc/bioaf-update-agent.service"
    rm -f "$tmp/log.started" "$tmp/log.checked"
    env FAKE_LOG="$tmp/log" FAKE_MAINPID="$AGENT_PID" FAKE_RESTART_HOOK="$tmp/race-hook" \
        bash -c "source '$tmp/agent.sh'; ensure_update_agent" </dev/null > "$tmp/first.out" 2>&1 &
    first=$!
    sleep 0.5
    env FAKE_LOG="$tmp/log" FAKE_MAINPID="$AGENT_PID" FAKE_RESTART_HOOK="$tmp/race-hook" \
        bash -c "source '$tmp/agent.sh'; ensure_update_agent" </dev/null > "$tmp/second.out" 2>&1
    second_status=$?
    wait "$first"; first_status=$?
    not_stopped "$AGENT_PID"; kill "$AGENT_PID" 2>/dev/null || true
    [ "$first_status" -eq 0 ] && [ "$second_status" -eq 0 ]
    [ "$(grep -c '^restart-while-held$' "$tmp/log")" -eq 2 ]
    ! grep -q 'updater-started-before-restart\|restart-while-running' "$tmp/log"
}

@test "a reconciliation interrupted while acquiring its hold leaves the agent running" {
    tmp="$(mktemp -d)"; agent_env "$tmp"
    polling_agent "$tmp"
    legacy_unit "$tmp" v0.11.5 > "$tmp/etc/bioaf-update-agent.service"
    # A slow pgrep: the interruption lands after the agent is stopped, before the hold is decided.
    real_pgrep="$(command -v pgrep)"
    printf '#!/usr/bin/env bash\n: > "%s/in-pgrep"\nsleep 2\nexec %q "$@"\n' "$tmp" "$real_pgrep" > "$tmp/bin/pgrep"
    chmod +x "$tmp/bin/pgrep"
    env FAKE_LOG="$tmp/log" FAKE_MAINPID="$AGENT_PID" bash -c "source '$tmp/agent.sh'; ensure_update_agent" </dev/null >/dev/null 2>&1 &
    caller=$!
    for _ in $(seq 1 50); do [ -e "$tmp/in-pgrep" ] && break; sleep 0.1; done
    [ -e "$tmp/in-pgrep" ]
    ! not_stopped "$AGENT_PID"
    # Interrupt everything the caller started, as a terminal or systemd would.
    pkill -TERM -P "$caller" 2>/dev/null || true
    kill -TERM "$caller" 2>/dev/null || true
    sleep 3
    not_stopped "$AGENT_PID"
    ! grep -q '^systemctl restart' "$tmp/log"
}

@test "the agent is never left stopped, whether reconciliation succeeds or fails" {
    local fail
    for fail in "" FAKE_VERIFY_STATUS=1 FAKE_RESTART_STATUS=1; do
        tmp="$(mktemp -d)"; agent_env "$tmp"
        polling_agent "$tmp"
        legacy_unit "$tmp" v0.11.5 > "$tmp/etc/bioaf-update-agent.service"
        ensure_agent FAKE_MAINPID="$AGENT_PID" $fail
        not_stopped "$AGENT_PID"; kill "$AGENT_PID" 2>/dev/null || true
    done
}

@test "the waiter reconciles once the update has ended, holding the agent through the restart" {
    tmp="$(mktemp -d)"; agent_env "$tmp"; waiter_env
    busy_agent "$tmp" 3
    legacy_unit "$tmp" v0.11.5 > "$tmp/etc/bioaf-update-agent.service"
    run_waiter FAKE_MAINPID="$AGENT_PID" FAKE_RESTART_MARK="$tmp/updater-done"
    not_stopped "$AGENT_PID"; kill "$AGENT_PID" 2>/dev/null || true
    [ "$status" -eq 0 ]
    head -1 "$tmp/etc/bioaf-update-agent.service" | grep -q '^# bioaf-managed: update-agent-unit/v1'
    grep -q '^systemd-analyze verify' "$tmp/log"
    grep -qx restart-after-updater "$tmp/log"
    ! grep -q restart-during-updater "$tmp/log"
}

@test "the waiter's restart is health-checked and a unit that does not stay up is rolled back" {
    tmp="$(mktemp -d)"; agent_env "$tmp"; waiter_env
    busy_agent "$tmp" 1
    legacy_unit "$tmp" v0.11.5 > "$tmp/etc/bioaf-update-agent.service"
    cp "$tmp/etc/bioaf-update-agent.service" "$tmp/before"
    run_waiter FAKE_MAINPID="$AGENT_PID" FAKE_DIES_AFTER_START=1
    kill "$AGENT_PID" 2>/dev/null || true
    [ "$status" -ne 0 ]
    [[ "$output" == *"activation_failed"* ]] || [[ "$output" == *"rollback_failed"* ]]
    cmp -s "$tmp/etc/bioaf-update-agent.service" "$tmp/before"
}

@test "the waiter's restart cannot race a trigger either" {
    tmp="$(mktemp -d)"; agent_env "$tmp"; waiter_env
    polling_agent "$tmp"; race_hook
    legacy_unit "$tmp" v0.11.5 > "$tmp/etc/bioaf-update-agent.service"
    run_waiter FAKE_MAINPID="$AGENT_PID" FAKE_RESTART_HOOK="$tmp/race-hook"
    not_stopped "$AGENT_PID"; kill "$AGENT_PID" 2>/dev/null || true
    [ "$status" -eq 0 ]
    grep -qx no-updater-before-restart "$tmp/log"
}

@test "the scheduled waiter is a fixed script that systemd can store: one line per argument, no \$ or %" {
    tmp="$(mktemp -d)"; agent_env "$tmp"
    busy_agent "$tmp" 30
    printf '#!/usr/bin/env bash\nprintf "%%s\\n" "$@" > "%s/run-args"\n' "$tmp" > "$tmp/bin/systemd-run"
    legacy_unit "$tmp" v0.11.5 > "$tmp/etc/bioaf-update-agent.service"
    ensure_agent FAKE_MAINPID="$AGENT_PID"
    kill "$AGENT_PID" 2>/dev/null || true
    [ "$status" -eq 0 ]
    # systemd stores a transient unit's command in a unit file and re-reads it on daemon-reload: a
    # newline in an argument breaks it, and $ or % would be expanded.
    [ "$(tail -1 "$tmp/run-args")" = "$tmp/repo/scripts/update-agent-activate.sh" ]
    [ "$(sed -n '$=' "$tmp/run-args")" -eq "$(grep -c . "$tmp/run-args")" ]
    ! grep -q '[$%]' "$tmp/run-args"
}

@test "an agent that exits right after it starts is a failed activation, and the previous unit is restored" {
    tmp="$(mktemp -d)"; agent_env "$tmp"
    legacy_unit "$tmp" v0.11.5 > "$tmp/etc/bioaf-update-agent.service"
    cp "$tmp/etc/bioaf-update-agent.service" "$tmp/before"
    ensure_agent FAKE_DIES_AFTER_START=1
    [ "$status" -ne 0 ]
    cmp -s "$tmp/etc/bioaf-update-agent.service" "$tmp/before"
}

# ---------------------------------------------------------------------------
# Where the update-agent unit is reconciled (plan 23): setup after any checkout, start, and every
# updater through the target's install.sh hook. The unit is the agent's, not the services': its
# failure is reported but stops neither start nor an update.
# ---------------------------------------------------------------------------

@test "every updater runs the target's update-agent reconciliation, and its failure does not stop the update" {
    local updater
    for updater in "$OLD_BIOAF" "$BIOAF_SCRIPT"; do
        tmp="$(mktemp -d)"; make_fake_dc "$tmp"; old_update_env "$tmp"
        sed -i.bak "s|source '$OLD_BIOAF'|source '$updater'|" "$tmp/harness.sh"
        run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" FAKE_AGENT_HOOK_STATUS=1 BIOAF_SKIP_RESTART_WARN=1 bash -c "
            source '$tmp/harness.sh'; ensure_cloud_logging() { :; }; cmd_update 2.0.0 --yes"
        if [ "$updater" = "$OLD_BIOAF" ]; then
            # Owner-approved change (2026-11-24, plan 03A): the older updater runs the reconciliation as its
            # one-time preparation and then stops before restarting anything.
            [ "$status" -ne 0 ]
            [ "$(grep -E '^(git .* checkout |target-bioaf ensure-update-agent|up )' "$tmp/log" | cut -d' ' -f1,2)" = \
              "$(printf 'git -C\ntarget-bioaf ensure-update-agent')" ]
            [ "$(cat "$tmp/state/backend")" = v1.0.0 ]
            [[ "$output" == *"update helper could not be prepared"* ]]
            continue
        fi
        [ "$status" -eq 0 ]
        # Owner-approved (2026-11-24, plan 03A): the nginx-only recreate is not the services restart.
        [ "$(grep -E '^(git .* checkout |target-bioaf ensure-update-agent|up )' "$tmp/log" | grep -v -- '--no-deps nginx' | cut -d' ' -f1,2)" = \
          "$(printf 'git -C\ntarget-bioaf ensure-update-agent\nup args=[--env-file')" ]
        [ "$(cat "$tmp/state/backend")" = v2.0.0 ]
        [[ "$output" == *"update agent"* ]]
    done
}

@test "ensure-update-agent is a host command of ./bioaf" {
    tmp="$(mktemp -d)"; agent_env "$tmp"
    cp "$BIOAF_SCRIPT" "$tmp/repo/bioaf"
    mkdir -p "$tmp/repo/installer"; cp "$REPO_ROOT/installer/managed_file.sh" "$REPO_ROOT/installer/output.sh" "$tmp/repo/installer/"
    # The real unit path is not writable here, so the reconciliation runs and reports its failure.
    run env FAKE_LOG="$tmp/log" PATH="$tmp/bin:$PATH" FAKE_VERIFY_STATUS=1 bash "$tmp/repo/bioaf" ensure-update-agent </dev/null
    [ "$status" -ne 0 ]
    [[ "$output" == *"Update agent unit not updated"* ]]
    [[ "$output" != *"Unknown command"* ]]
    run bash "$BIOAF_SCRIPT" help
    [[ "$output" != *"ensure-update-agent"* ]]
}

@test "start reconciles the update agent and still starts the services when that fails" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    # Owner-approved change (review round 18): the pin is read and written in this test's own docker/.env.
    stubs="DC='$tmp/fake-dc --env-file $tmp/.env'; ENV_FILE='$tmp/.env'; ensure_backups_dir() { :; }; wait_for_db() { :; }; cmd_status() { :; }; sleep() { :; }; ensure_cloud_logging() { :; }"
    run env FAKE_LOG="$tmp/log" bash -c "source '$BIOAF_SCRIPT' >/dev/null; $stubs
        ensure_update_agent() { echo update_agent >> '$tmp/log'; return 1; }; cmd_start"
    [ "$status" -eq 0 ]
    grep -q '^update_agent' "$tmp/log"
    grep -q '^up' "$tmp/log"
    [[ "$output" == *"update agent"* ]]
}

@test "setup reconciles the update agent after checking out the requested version" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    mkdir -p "$tmp/docker/certs"; : > "$tmp/.env"; : > "$tmp/docker/certs/tls.crt"
    printf '#!/bin/sh\nexit 0\n' > "$tmp/install.sh"; chmod +x "$tmp/install.sh"
    printf '#!/bin/sh\necho Linux\n' > "$tmp/uname"; chmod +x "$tmp/uname"
    run env FAKE_LOG="$tmp/log" PATH="$tmp:$PATH" HOME="$tmp" bash -c "source '$BIOAF_SCRIPT' >/dev/null
        DC='$tmp/fake-dc --env-file $tmp/.env'; ENV_FILE='$tmp/.env'; SCRIPT_DIR='$tmp'
        io_init() { :; }; section() { :; }; io_finish() { :; }; fail_line() { echo \"\$*\"; }
        step() { echo \"step \$1\" >> '$tmp/log'; shift; [ \"\$1\" = -- ] && shift; \"\$@\"; }
        maybe_step() { step \"\$@\"; }
        docker() { return 0; }
        git() { [ \"\$3\" = checkout ] && echo checkout >> '$tmp/log'; return 0; }
        ensure_cloud_logging() { :; }; ensure_update_agent() { echo update_agent >> '$tmp/log'; }
        resolve_and_pull_images() { :; }; pin_image_tag() { :; }; ensure_backups_dir() { :; }; wait_for_db() { :; }
        get_access_url() { echo https://x; }
        cmd_setup --version 9.9.9" </dev/null
    [ "$(grep -E '^(checkout|update_agent)' "$tmp/log")" = "$(printf 'checkout\nupdate_agent')" ]
}

# ---------------------------------------------------------------------------
# Deployment generations and the install-wide lock (installer/deployments.sh, issue #110)
# ---------------------------------------------------------------------------

@test "update refuses while another update, build or setup holds the deployment lock" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    SCRIPT_DIR="$tmp" bash -c "source '$BATS_TEST_DIRNAME/../../installer/deployments.sh'; deploy_lock && sleep 30" &
    holder=$!
    for _ in $(seq 1 50); do [ -e "$tmp/host-state/deployment.lock" ] && break; sleep 0.1; done
    sleep 0.5
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" BIOAF_SKIP_RESTART_WARN=1 bash -c "
        source '$tmp/harness.sh'; cmd_update 2.0.0 --yes"
    pkill -P "$holder" 2>/dev/null || true; kill "$holder" 2>/dev/null || true
    [ "$status" -eq 75 ]
    [[ "$output" == *"Another bioAF update, build or setup is running"* ]]
    ! grep -qE '^(pull|up|backup)' "$tmp/log" 2>/dev/null
    # The running operation's status is not overwritten by the refused one.
    [ ! -e "$tmp/update-status/current.json" ]
    grep -q '^BIOAF_IMAGE_TAG=v1.0.0$' "$tmp/.env"
}

@test "a failed update leaves its candidate recorded for the next run to report" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" FAKE_CHECK_STATUS=78 BIOAF_SKIP_RESTART_WARN=1 bash -c "
        source '$tmp/harness.sh'; cmd_update 2.0.0 --yes"
    [ "$status" -eq 1 ]
    python3 -c "import json; c=json.load(open('$tmp/host-state/deployments.json'))['candidate']; assert c['operation']=='update' and c['tag']=='v2.0.0', c"
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" FAKE_CHECK_STATUS=78 BIOAF_SKIP_RESTART_WARN=1 bash -c "
        source '$tmp/harness.sh'; cmd_update 2.0.0 --yes"
    [[ "$output" == *"An earlier update to v2.0.0"* ]]
}

@test "build pins its tag only after the build succeeded" {
    tmp="$(mktemp -d)"
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run bash -c "source '$BIOAF_SCRIPT' >/dev/null; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'
        get_current_version() { echo 2.0.0; }; DC_BUILD=false; cmd_build"
    [ "$status" -ne 0 ]
    grep -q '^BIOAF_IMAGE_TAG=v1.0.0$' "$tmp/.env"
    run bash -c "source '$BIOAF_SCRIPT' >/dev/null; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'
        get_current_version() { echo 2.0.0; }; DC_BUILD=true; cmd_build"
    [ "$status" -eq 0 ]
    grep -q '^BIOAF_IMAGE_TAG=v2.0.0$' "$tmp/.env"
    python3 -c "import json; c=json.load(open('$tmp/host-state/deployments.json'))['candidate']; assert c['operation']=='build' and c['tag']=='v2.0.0', c"
}

@test "each build passes a fresh security refresh value to the image builds" {
    # The service images' apt/apk upgrade layers consume SECURITY_REFRESH (docker-compose.yml passes
    # BIOAF_SECURITY_REFRESH), so a cached layer cannot ship stale distribution packages.
    tmp="$(mktemp -d)"
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    printf '#!/bin/sh\necho "${BIOAF_SECURITY_REFRESH}" >> "%s/refresh"\n' "$tmp" > "$tmp/fake-build"
    chmod +x "$tmp/fake-build"
    for _ in 1 2; do
        run bash -c "source '$BIOAF_SCRIPT' >/dev/null; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'
            get_current_version() { echo 2.0.0; }; DC_BUILD='$tmp/fake-build'; cmd_build"
        [ "$status" -eq 0 ]
    done
    [ "$(wc -l < "$tmp/refresh")" -eq 2 ]
    [ -n "$(sed -n 1p "$tmp/refresh")" ]
    [ "$(sed -n 1p "$tmp/refresh")" != "$(sed -n 2p "$tmp/refresh")" ]
}

# Setup falls back to building from source when no release image can be pulled. Each fallback build must also
# carry a fresh security refresh value, or a cached upgrade layer could ship stale distribution packages.
fallback_build_refresh() {
    # fallback_build_refresh <tmp> <curl body...>: run resolve_and_pull_images twice with every pull failing.
    local tmp="$1" curl_fn="$2" version="${3:-}"
    printf '#!/bin/sh\necho "${BIOAF_SECURITY_REFRESH}" >> "%s/refresh"\n' "$tmp" > "$tmp/fake-build"
    chmod +x "$tmp/fake-build"
    for _ in 1 2; do
        run bash -c "source '$BIOAF_SCRIPT' >/dev/null; unset BIOAF_SECURITY_REFRESH
            $curl_fn
            DC_PULL=false; DC_BUILD='$tmp/fake-build'; resolve_and_pull_images $version"
        [ "$status" -eq 0 ]
    done
    [ "$(wc -l < "$tmp/refresh")" -eq 2 ]
    [ -n "$(sed -n 1p "$tmp/refresh")" ]
    [ "$(sed -n 1p "$tmp/refresh")" != "$(sed -n 2p "$tmp/refresh")" ]
}

@test "a setup fallback build for an explicit version without images passes a fresh security refresh" {
    fallback_build_refresh "$(mktemp -d)" ":" "2026.11.21"
}

@test "a setup fallback build when GitHub is unreachable passes a fresh security refresh" {
    fallback_build_refresh "$(mktemp -d)" "curl() { return 7; }"
}

@test "a setup fallback build when no releases exist passes a fresh security refresh" {
    fallback_build_refresh "$(mktemp -d)" "curl() { echo '[]'; }"
}

@test "a setup fallback build when no release has images passes a fresh security refresh" {
    fallback_build_refresh "$(mktemp -d)" "curl() { echo '[{\"tag_name\": \"v2026.11.21\"}, {\"tag_name\": \"v2026.11.20\"}]'; }"
}

# ---------------------------------------------------------------------------
# Update operation identity and the installation metrics hook (ADR-075)
#
# Each update has an operation in host-state/deployments.json: a UUID, its original start and source
# version, its target, status and completion time. A retry of the same unfinished target keeps them.
# After readiness and final host completion the updater asks the backend to reserve the metrics report.
# ---------------------------------------------------------------------------

operation() {
    # operation <tmp> <field>: one field of the recorded update operation.
    python3 -c 'import json, sys; print((json.load(open(sys.argv[1])).get("update_operation") or {}).get(sys.argv[2]) or "")' \
        "$1/host-state/deployments.json" "$2"
}

status_field() {
    python3 -c 'import json, sys; print(json.load(open(sys.argv[1])).get(sys.argv[2], ""))' "$1/update-status/current.json" "$2"
}

run_update() {
    # run_update <tmp> <target> [env...]: one update through the stubbed harness.
    local tmp="$1" target="$2"; shift 2
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" BIOAF_SKIP_RESTART_WARN=1 "$@" bash -c "
        source '$tmp/harness.sh'; cmd_update $target --yes"
}

@test "a successful update records its operation and then asks the backend to record the upgrade" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run_update "$tmp" 2.0.0
    [ "$status" -eq 0 ]

    id="$(operation "$tmp" id)"
    [[ "$id" =~ ^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$ ]]
    [ "$(operation "$tmp" status)" = completed ]
    [ "$(operation "$tmp" target)" = v2.0.0 ]
    [ "$(operation "$tmp" from_version)" = 1.0.0 ]
    [ -n "$(operation "$tmp" completed_at)" ]
    # Shared status publishes the operation and its completion evidence.
    [ "$(status_field "$tmp" operation_id)" = "$id" ]
    [ "$(status_field "$tmp" operation_started_at)" = "$(operation "$tmp" started_at)" ]
    [ "$(status_field "$tmp" operation_completed_at)" = "$(operation "$tmp" completed_at)" ]
    # The backend is asked once, after the database upgrade, with the operation's own facts.
    grep -q "^record_upgrade_metric args=.*--operation-id $id --from-version 1.0.0 --to-version 2.0.0 " "$tmp/log"
    [ "$(grep -E '^(schema_upgrade run|record_upgrade_metric)' "$tmp/log" | cut -d' ' -f1)" = "$(printf 'schema_upgrade\nrecord_upgrade_metric')" ]
}

@test "a completed update records the infrastructure notice after the upgrade metric" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run_update "$tmp" 2.0.0
    [ "$status" -eq 0 ]
    grep -q "^record_infrastructure_notice args=.*--to-version 2.0.0" "$tmp/log"
    [ "$(grep -E '^(record_upgrade_metric|record_infrastructure_notice)' "$tmp/log" | cut -d' ' -f1)" = "$(printf 'record_upgrade_metric\nrecord_infrastructure_notice')" ]
}

@test "a failed infrastructure notice does not change a completed update" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run_update "$tmp" 2.0.0 FAKE_NOTICE_STATUS=1
    [ "$status" -eq 0 ]
    [ "$(operation "$tmp" status)" = completed ]
    [[ "$output" == *"will retry at startup"* ]]
}

@test "a failed update records no infrastructure notice" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run_update "$tmp" 2.0.0 FAKE_RUN_STATUS=1 FAKE_SCHEMA_STATUS='{"settled": false}'
    [ "$status" -ne 0 ]
    ! grep -q record_infrastructure_notice "$tmp/log"
}

@test "a failed update keeps its operation unfinished and records no upgrade" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run_update "$tmp" 2.0.0 FAKE_RUN_STATUS=1 FAKE_SCHEMA_STATUS='{"settled": false}'
    [ "$status" -ne 0 ]
    [ "$(operation "$tmp" status)" = in_progress ]
    [ -z "$(operation "$tmp" completed_at)" ]
    ! grep -q record_upgrade_metric "$tmp/log"
}

@test "a readiness failure records no upgrade" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run_update "$tmp" 2.0.0 FAKE_READY=no BIOAF_READY_TIMEOUT_SECONDS=0
    [ "$status" -ne 0 ]
    [ "$(operation "$tmp" status)" = in_progress ]
    ! grep -q record_upgrade_metric "$tmp/log"
}

@test "a retry after the target image started keeps the operation's id, start and source version" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run_update "$tmp" 2.0.0 FAKE_RUN_STATUS=1 FAKE_SCHEMA_STATUS='{"settled": false}'
    [ "$status" -ne 0 ]
    [ "$(cat "$tmp/state/backend")" = v2.0.0 ]   # the target image runs; its database upgrade did not finish
    id="$(operation "$tmp" id)"; started="$(operation "$tmp" started_at)"
    sleep 1

    run_update "$tmp" 2.0.0 FAKE_SCHEMA_STATUS='{"settled": false}'
    [ "$status" -eq 0 ]
    [ "$(operation "$tmp" id)" = "$id" ]
    [ "$(operation "$tmp" started_at)" = "$started" ]
    [ "$(operation "$tmp" from_version)" = 1.0.0 ]
    [ "$(operation "$tmp" status)" = completed ]
    grep -q "^record_upgrade_metric args=.*--operation-id $id --from-version 1.0.0 --to-version 2.0.0 --started-at $started " "$tmp/log"
}

@test "an interrupted update whose target already runs settled is finished with readiness, not skipped" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run_update "$tmp" 2.0.0 FAKE_READY=no BIOAF_READY_TIMEOUT_SECONDS=0
    [ "$status" -ne 0 ]
    id="$(operation "$tmp" id)"

    run_update "$tmp" 2.0.0 FAKE_SCHEMA_STATUS='{"settled": true}'
    [ "$status" -eq 0 ]
    [[ "$output" != *"Nothing to update"* ]]
    [ "$(operation "$tmp" status)" = completed ]
    grep -q "^record_upgrade_metric args=.*--operation-id $id " "$tmp/log"
}

@test "a settled update with no unfinished operation is a no-op that records nothing" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v2.0.0
    printf 'BIOAF_IMAGE_TAG=v2.0.0\n' > "$tmp/.env"
    run_update "$tmp" 2.0.0 FAKE_SCHEMA_STATUS='{"settled": true}'
    [ "$status" -eq 0 ]
    [[ "$output" == *"Nothing to update"* ]]
    [ ! -e "$tmp/host-state/deployments.json" ] || [ -z "$(operation "$tmp" id)" ]
    ! grep -q record_upgrade_metric "$tmp/log" 2>/dev/null
}

@test "a later update to a different target is a new operation" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run_update "$tmp" 2.0.0
    first="$(operation "$tmp" id)"
    run_update "$tmp" 3.0.0
    [ "$status" -eq 0 ]
    [ "$(operation "$tmp" id)" != "$first" ]
    [ "$(operation "$tmp" from_version)" = 2.0.0 ]
    [ "$(grep -c '^record_upgrade_metric' "$tmp/log")" = 2 ]
}

@test "the background recovery diagnostics never hold the deployment lock after the update returns" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" BIOAF_SKIP_RESTART_WARN=1 bash -c "
        source '$tmp/harness.sh'; cmd_ssh_recovery_diagnostics() { /bin/sleep 5; }; cmd_update 2.0.0 --yes"
    [ "$status" -eq 0 ]
    python3 -I -c '
import fcntl, sys
with open(sys.argv[1], "a") as f:
    fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
' "$tmp/host-state/deployment.lock"
}

@test "a failed metrics record never changes the update's outcome" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run_update "$tmp" 2.0.0 FAKE_RECORD_STATUS=1
    [ "$status" -eq 0 ]
    [ "$(status_field "$tmp" status)" = completed ]
    grep -q '^record_upgrade_metric' "$tmp/log"
}

@test "a damaged deployment record suppresses the report but never stops the update" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    mkdir -m 700 "$tmp/host-state"; echo '{not json' > "$tmp/host-state/deployments.json"
    run_update "$tmp" 2.0.0
    [ "$status" -eq 0 ]
    [ "$(status_field "$tmp" status)" = completed ]
    [ "$(cat "$tmp/host-state/deployments.json")" = '{not json' ]
    ! grep -q record_upgrade_metric "$tmp/log"
}

@test "recording the operation keeps the rest of the deployment record" {
    tmp="$(mktemp -d)"
    mkdir -m 700 "$tmp/host-state"
    cat > "$tmp/host-state/deployments.json" <<'JSON'
{"format": 1, "current": {"tag": "v1.0.0", "backend": "sha256:b", "frontend": "sha256:f"}, "previous": null,
 "candidate": {"operation": "update", "tag": "v2.0.0", "started_at": "2026-01-01T00:00:00+00:00"}, "extra": 7}
JSON
    run bash -c "source '$BIOAF_SCRIPT' >/dev/null; SCRIPT_DIR='$tmp'; deploy_operation_start v2.0.0 1.0.0 && deploy_operation_complete v2.0.0"
    [ "$status" -eq 0 ]
    python3 - "$tmp/host-state/deployments.json" <<'PY'
import json, sys
r = json.load(open(sys.argv[1]))
assert r["current"] == {"tag": "v1.0.0", "backend": "sha256:b", "frontend": "sha256:f"}, r
assert r["candidate"]["tag"] == "v2.0.0" and r["extra"] == 7, r
op = r["update_operation"]
assert op["status"] == "completed" and op["target"] == "v2.0.0" and op["from_version"] == "1.0.0", op
PY
}

@test "a completed operation's completion time never changes" {
    tmp="$(mktemp -d)"
    run bash -c "source '$BIOAF_SCRIPT' >/dev/null; SCRIPT_DIR='$tmp'
        deploy_operation_start v2.0.0 1.0.0 >/dev/null; first=\$(deploy_operation_complete v2.0.0); sleep 1
        again=\$(deploy_operation_complete v2.0.0); [ \"\$first\" = \"\$again\" ] && [ -n \"\$first\" ]"
    [ "$status" -eq 0 ]
}

@test "a local build records no update operation and asks for no upgrade report" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_LOG="$tmp/log" bash -c "
        source '$BIOAF_SCRIPT' >/dev/null
        DC='$tmp/fake-dc'; DC_BUILD='$tmp/fake-dc build'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'
        get_current_version() { echo 2.0.0; }
        cmd_build"
    [ "$status" -eq 0 ]
    [ -z "$(operation "$tmp" id 2>/dev/null)" ]
    ! grep -q record_upgrade_metric "$tmp/log" 2>/dev/null
}

@test "reset-install-metrics-identity passes its arguments to the backend command" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_LOG="$tmp/log" bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc'; cmd_reset_install_metrics_identity --confirm"
    [ "$status" -eq 0 ]
    grep -q '^reset_install_metrics_identity args=.*exec -T backend python -m app.cli.reset_install_metrics_identity --confirm' "$tmp/log"
    run bash "$BIOAF_SCRIPT" help
    [[ "$output" == *"reset-install-metrics-identity"* ]]
}

# ---------------------------------------------------------------------------
# register-outputs: the command's exit status reaches the caller
# ---------------------------------------------------------------------------

@test "register-outputs propagates a failing command's exit status" {
    tmp="$BATS_TEST_TMPDIR"
    printf '#!/bin/sh\necho "args: $*"\nexit 3\n' > "$tmp/fake-dc"
    chmod +x "$tmp/fake-dc"
    run bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc'; cmd_register_outputs --run-id 7"
    [ "$status" -eq 3 ]
    [[ "$output" == *"exec -T backend python -m app.cli.register_outputs --run-id 7"* ]]
}

@test "register-outputs succeeds when the command does" {
    tmp="$BATS_TEST_TMPDIR"
    printf '#!/bin/sh\nexit 0\n' > "$tmp/fake-dc"
    chmod +x "$tmp/fake-dc"
    run bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc'; cmd_register_outputs"
    [ "$status" -eq 0 ]
}

# ---------------------------------------------------------------------------
# Version guidance: releases are calendar versions, YYYY.M.N (tags add a leading v).
# ---------------------------------------------------------------------------

@test "help shows calendar-version usage and examples" {
    run bash "$BIOAF_SCRIPT" help
    [ "$status" -eq 0 ]
    [[ "$output" == *"setup [--version YYYY.M.N]"* ]]
    [[ "$output" == *"./bioaf setup --version 2026.11.21"* ]]
    [[ "$output" == *"./bioaf update 2026.11.21"* ]]
    [[ "$output" != *"X.Y.Z"* ]]
    [[ "$output" != *"0.8.1"* ]]
    [[ "$output" != *"0.7.0"* ]]
}

@test "setup --version without a value gives a calendar-version example" {
    run bash "$BIOAF_SCRIPT" setup --version </dev/null
    [ "$status" -eq 1 ]
    [[ "$output" == *"--version requires a value"* ]]
    [[ "$output" == *"2026.11.21"* ]]
    [[ "$output" != *"0.8.1"* ]]
}

@test "update rejects a malformed version with the calendar-version format" {
    for bad in 2026.11 latest 2026.11.21-rc1 'v' '1.2.3.4'; do
        run bash -c "source '$BIOAF_SCRIPT' >/dev/null; get_running_version() { echo 2026.11.20; }
            deploy_begin() { echo DEPLOY-BEGIN; return 1; }; cmd_update '$bad' --yes" </dev/null
        [ "$status" -eq 1 ]
        [[ "$output" == *"Invalid version format"* ]]
        [[ "$output" == *"YYYY.M.N"* ]]
        [[ "$output" != *"X.Y.Z"* ]]
        [[ "$output" != *"DEPLOY-BEGIN"* ]]
    done
}

@test "update accepts calendar versions and legacy three-number pins, with or without v" {
    for pin in 2026.11.21 v2026.11.21 0.8.1 v0.8.1; do
        want="${pin#v}"
        run bash -c "source '$BIOAF_SCRIPT' >/dev/null; get_running_version() { echo '$want'; }
            db_upgrade_settled() { return 0; }; deploy_operation_unfinished() { return 1; }; cmd_update '$pin' --yes" </dev/null
        [ "$status" -eq 0 ]
        [[ "$output" == *"Already running version $want"* ]]
    done
}

# ---------------------------------------------------------------------------
# Host python3 prerequisite. Commands that run python3 on the host check it before changing anything;
# commands that only reach the backend container, and help, work without it.
# ---------------------------------------------------------------------------

load host_python

# host_checkout <tmp>: a checkout at <tmp>/repo and logging stand-ins in <tmp>/stubs for every host
# tool these commands reach (docker, sudo, systemctl, systemd-run, sg, curl, git, a Linux uname).
#   FAKE_GCE=1           curl answers the GCE metadata server (otherwise every curl fails)
#   FAKE_DOCKER_INFO=1   `docker info` fails (the socket is not accessible to this user)
host_checkout() {
    local tmp="$1" tool
    mkdir -p "$tmp/repo/installer" "$tmp/repo/scripts" "$tmp/repo/docker/certs" "$tmp/stubs" "$tmp/home"
    cp "$BIOAF_SCRIPT" "$tmp/repo/bioaf"
    cp "$REPO_ROOT/installer/output.sh" "$REPO_ROOT/installer/deployments.sh" "$REPO_ROOT/installer/managed_file.sh" \
        "$REPO_ROOT/installer/host_prereqs.sh" "$REPO_ROOT/installer/cloud_identity.sh" "$tmp/repo/installer/"
    cp "$REPO_ROOT/scripts/update_host_io.py" "$REPO_ROOT/scripts/update-agent.sh" \
        "$REPO_ROOT/scripts/update-agent-activate.sh" "$tmp/repo/scripts/"
    cp "$REPO_ROOT/docker/bioaf-update-agent.service" "$tmp/repo/docker/"
    printf '#!/bin/sh\necho "install.sh $*" >> "%s/calls"\n' "$tmp" > "$tmp/repo/install.sh"
    chmod +x "$tmp/repo/install.sh"
    for tool in docker sudo systemctl systemd-run sg git; do
        printf '#!/bin/sh\necho "%s $*" >> "%s/calls"\n[ "%s $1" = "docker info" ] && [ "${FAKE_DOCKER_INFO:-0}" = 1 ] && exit 1\nexit 0\n' \
            "$tool" "$tmp" "$tool" > "$tmp/stubs/$tool"
    done
    # Owner-approved change (review round 18, findings 3 and 5): the pin is Compose's own reading of docker/.env
    # (deploy_env_probe), which the docker stub passes to the real Docker CLI.
    printf '#!/bin/sh\ncase "$*" in *"-p bioaf-env-probe "*) exec env DOCKER_CONFIG="%s" "%s" "$@" ;; esac\necho "docker $*" >> "%s/calls"\n[ "docker $1" = "docker info" ] && [ "${FAKE_DOCKER_INFO:-0}" = 1 ] && exit 1\nexit 0\n' \
        "${DOCKER_CONFIG:-$HOME/.docker}" "$(command -v docker)" "$tmp" > "$tmp/stubs/docker"
    printf '#!/bin/sh\necho "curl $*" >> "%s/calls"\n[ "${FAKE_GCE:-0}" = 1 ] && { printf fixture-project; exit 0; }\nexit 7\n' "$tmp" > "$tmp/stubs/curl"
    printf '#!/bin/sh\necho Linux\n' > "$tmp/stubs/uname"
    chmod +x "$tmp/stubs/"*
}

# in_checkout <tmp> <python kind> <command...>: run <command> in the checkout with only that python3.
in_checkout() {
    local tmp="$1" kind="$2"; shift 2
    run env PATH="$tmp/stubs:$(host_python_path "$BATS_FILE_TMPDIR/py" "$kind")" HOME="$tmp/home" "$@" </dev/null
}

# The diagnostic every refused command gives.
refused_for_python() {
    [ "$status" -ne 0 ]
    [[ "$output" == *"python3"* ]]
    [[ "$output" == *"3.10"* ]]
}

# Nothing but the prerequisite check ran: no host tool, no file or directory created or changed.
nothing_changed() {
    local tmp="$1"
    [ ! -s "$tmp/calls" ] || { echo "host tools ran:"; cat "$tmp/calls"; return 1; }
    [ "$(cd "$tmp/repo" && find . -newer "$tmp/marker" | grep -v '^\.$' || true)" = "" ] || {
        echo "changed:"; (cd "$tmp/repo" && find . -newer "$tmp/marker"); return 1; }
    [ ! -e "$tmp/home/.bioaf" ]
}

mark_unchanged() { sleep 1; touch "$1/marker"; sleep 1; }

@test "help, unknown commands, status, stop and logs work without host python3" {
    tmp="$(mktemp -d)"; host_checkout "$tmp"
    in_checkout "$tmp" none bash "$tmp/repo/bioaf" help
    [ "$status" -eq 0 ]; [[ "$output" == *"Usage:"* ]]
    in_checkout "$tmp" none bash "$tmp/repo/bioaf" notarealcommand
    [ "$status" -eq 1 ]; [[ "$output" == *"Unknown command"* ]]; [[ "$output" != *"python3"* ]]
    for cmd in status stop "logs backend"; do
        : > "$tmp/calls"
        in_checkout "$tmp" none bash "$tmp/repo/bioaf" $cmd
        [ "$status" -eq 0 ]
        grep -q '^docker compose' "$tmp/calls"
    done
}

@test "start, restart, build and update refuse to run without a usable python3 and change nothing" {
    tmp="$(mktemp -d)"; host_checkout "$tmp"
    printf 'POSTGRES_PASSWORD=keep\n' > "$tmp/repo/docker/.env"
    mark_unchanged "$tmp"
    for kind in none broken old nocap; do
        for cmd in start restart build "build backend" update "update 2026.11.21"; do
            in_checkout "$tmp" "$kind" bash "$tmp/repo/bioaf" $cmd
            refused_for_python
            nothing_changed "$tmp"
        done
    done
}

@test "start with a working python3 still starts the services" {
    tmp="$(mktemp -d)"; host_checkout "$tmp"
    printf 'BIOAF_IMAGE_TAG=v2026.11.21\n' > "$tmp/repo/docker/.env"
    in_checkout "$tmp" real env BIOAF_ENV_FILE="$tmp/repo/docker/.env" bash -c "source '$tmp/repo/bioaf' >/dev/null; sleep() { :; }; cmd_start"
    [ "$status" -eq 0 ]
    grep -q '^docker compose .* up -d db' "$tmp/calls"
    grep -q '^docker compose .* up -d nginx' "$tmp/calls"
}

@test "setup without python3 stops before the install log, docker-group recovery or installation" {
    tmp="$(mktemp -d)"; host_checkout "$tmp"
    mark_unchanged "$tmp"
    in_checkout "$tmp" none env FAKE_DOCKER_INFO=1 bash "$tmp/repo/bioaf" setup
    refused_for_python
    nothing_changed "$tmp"
}

@test "a repeat setup without python3 leaves the existing env and certificates alone" {
    tmp="$(mktemp -d)"; host_checkout "$tmp"
    printf 'POSTGRES_PASSWORD=keep\n' > "$tmp/repo/docker/.env"; : > "$tmp/repo/docker/certs/tls.crt"
    mark_unchanged "$tmp"
    in_checkout "$tmp" none bash "$tmp/repo/bioaf" setup --version 2026.11.21
    refused_for_python
    nothing_changed "$tmp"
}

@test "setup without python3 still reports bad arguments and unsupported operating systems first" {
    tmp="$(mktemp -d)"; host_checkout "$tmp"
    in_checkout "$tmp" none bash "$tmp/repo/bioaf" setup --version
    [ "$status" -eq 1 ]; [[ "$output" == *"--version requires a value"* ]]
    printf '#!/bin/sh\necho Darwin\n' > "$tmp/stubs/uname"
    in_checkout "$tmp" none bash "$tmp/repo/bioaf" setup
    [ "$status" -eq 1 ]; [[ "$output" == *"cannot be installed on macOS"* ]]
    [ ! -e "$tmp/home/.bioaf" ]
}

@test "the cloud logging hook needs python3 only on GCE, and changes nothing without it there" {
    tmp="$(mktemp -d)"; host_checkout "$tmp"
    in_checkout "$tmp" none bash "$tmp/repo/bioaf" ensure-cloud-logging
    [ "$status" -eq 0 ]
    mark_unchanged "$tmp"; : > "$tmp/calls"
    in_checkout "$tmp" none env FAKE_GCE=1 bash "$tmp/repo/bioaf" ensure-cloud-logging
    refused_for_python
    ! grep -qvE '^curl ' "$tmp/calls"
}

@test "the update agent hook without python3 changes nothing" {
    tmp="$(mktemp -d)"; host_checkout "$tmp"
    mark_unchanged "$tmp"
    in_checkout "$tmp" none bash "$tmp/repo/bioaf" ensure-update-agent
    refused_for_python
    nothing_changed "$tmp"
}

@test "the update agent activation waiter without python3 exits at once and changes nothing" {
    tmp="$(mktemp -d)"; host_checkout "$tmp"
    mark_unchanged "$tmp"
    in_checkout "$tmp" none env UPDATE_AGENT_WAIT_LIMIT=4 bash "$tmp/repo/scripts/update-agent-activate.sh"
    refused_for_python
    nothing_changed "$tmp"
}

# ---------------------------------------------------------------------------
# Approved custom Git server keys (plan 03C)
# ---------------------------------------------------------------------------

@test "import-git-known-hosts sends the file to the backend import with its source" {
    tmp="$(mktemp -d)"
    printf '#!/usr/bin/env bash\necho "dc $*" >> "%s/log"\ncat >> "%s/stdin"\n' "$tmp" "$tmp" > "$tmp/fake-dc"; chmod +x "$tmp/fake-dc"
    printf 'git.example.org ssh-ed25519 AAAAkey\n' > "$tmp/hosts"
    run bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc'; cmd_import_git_known_hosts '$tmp/hosts' 'from the server admin'"
    [ "$status" -eq 0 ]
    grep -q 'exec -T backend python -m app.cli.import_git_known_hosts /dev/stdin --source from the server admin' "$tmp/log"
    grep -q 'git.example.org ssh-ed25519 AAAAkey' "$tmp/stdin"
}

@test "import-git-known-hosts needs a readable file and a source" {
    run bash -c "source '$BIOAF_SCRIPT' >/dev/null; cmd_import_git_known_hosts /nonexistent 'x'"
    [ "$status" -ne 0 ]
    run bash -c "source '$BIOAF_SCRIPT' >/dev/null; cmd_import_git_known_hosts '$BIOAF_SCRIPT'"
    [ "$status" -ne 0 ]
    run bash "$BIOAF_SCRIPT" help
    [[ "$output" == *"import-git-known-hosts"* ]]
}

@test "ssh-recovery-diagnostics collects fixed facts and publishes them through the host program" {
    tmp="$(mktemp -d)"; mkdir -p "$tmp/bin" "$tmp/scripts"
    cp "$BATS_TEST_DIRNAME/../../scripts/update_host_io.py" "$tmp/scripts/"
    printf '#!/bin/sh\ncase "$*" in *instance/id*) echo 481516;; *project/project-id*) echo lab;; *) exit 22;; esac\n' > "$tmp/bin/curl"
    printf '#!/bin/sh\n[ "$1" = -n ] && shift; case "$*" in *"sshd -t"*) exit 0;; *"sshd -T"*) printf "pubkeyauthentication yes\\nauthorizedkeyscommand none\\n";; esac\n' > "$tmp/bin/sudo"
    printf '#!/bin/sh\n[ "$2" = google-guest-agent ] && echo active || echo inactive\n' > "$tmp/bin/systemctl"
    printf '#!/bin/sh\nexit 1\n' > "$tmp/bin/dpkg"
    chmod +x "$tmp/bin/"*
    run env PATH="$tmp/bin:$PATH" bash -c "source '$BIOAF_SCRIPT' >/dev/null; SCRIPT_DIR='$tmp'; HOST_IO_PY=\"\$(cat '$tmp/scripts/update_host_io.py')\"; cmd_ssh_recovery_diagnostics"
    [ "$status" -eq 0 ]
    python3 -c "import json; d=json.load(open('$tmp/update-status/ssh-recovery-diagnostics.json')); assert d['provider']=='gcp' and d['instance_id']=='481516' and d['guest_agent'] is True and d['pubkey_auth'] is True and d['eic_package'] is False, d"
}

@test "the managed edge vouches for the address it saw with the installation's token" {
    conf="$BATS_TEST_DIRNAME/../../docker/nginx.conf"
    compose="$BATS_TEST_DIRNAME/../../docker/docker-compose.yml"
    # Rendered by the nginx image from a template, substituting only BIOAF_ variables.
    grep -q 'nginx.conf:/etc/nginx/templates/default.conf.template:ro' "$compose"
    grep -q 'NGINX_ENVSUBST_FILTER: "\^BIOAF_"' "$compose"
    grep -q 'BIOAF_EDGE_TOKEN: \${BIOAF_EDGE_TOKEN:-}' "$compose"
    [ "$(grep -c 'proxy_set_header X-Bioaf-Edge-Token "\${BIOAF_EDGE_TOKEN}";' "$conf")" -ge 2 ]
    [ "$(grep -c 'proxy_set_header X-Real-IP \$remote_addr;' "$conf")" -ge 2 ]
}

# ---------------------------------------------------------------------------
# Certificates through ./bioaf (plan 03.5A): the TLS helper must get bioaf's own Compose command.
# Seen live on GKE (2026-11-26): `TLS_COMPOSE="$DC" source ...` scoped the variable to the source
# builtin, so installing an issued certificate died with "TLS_COMPOSE: unbound variable".
# ---------------------------------------------------------------------------

@test "bioaf installs an uploaded certificate with its own Compose command" {
    local stubs="$BATS_TEST_TMPDIR/stubs" upload="$BATS_TEST_TMPDIR/upload" certs="$BATS_TEST_TMPDIR/certs"
    mkdir -p "$stubs" "$upload" "$certs"
    printf '#!/bin/sh\necho "docker $*" >> "%s/calls"\nexit 0\n' "$BATS_TEST_TMPDIR" > "$stubs/docker"
    chmod +x "$stubs/docker"
    openssl req -x509 -newkey rsa:2048 -nodes -keyout "$upload/tls.key" -out "$upload/tls.crt" -days 7 \
        -subj /CN=bioaf.lab.internal >/dev/null 2>&1
    unset TLS_COMPOSE
    PATH="$stubs:$PATH" TLS_UPLOAD_DIR="$upload" TLS_CERTS_DIR="$certs" TLS_STATE_DIR="$BATS_TEST_TMPDIR/state" \
        TLS_REPORT_DIR="$BATS_TEST_TMPDIR/report" run bash "$BIOAF_SCRIPT" tls-install-uploaded
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    [[ "$output" != *"unbound variable"* ]]
    [ -s "$certs/tls.crt" ]
    grep -q "docker compose .*exec -T nginx nginx -t" "$BATS_TEST_TMPDIR/calls"
    grep -q "docker compose .*exec -T nginx nginx -s reload" "$BATS_TEST_TMPDIR/calls"
}

# ---------------------------------------------------------------------------
# backend-init (plan 05C): every mutating schema call goes through its fixed operations in a fresh
# one-off container; the serving backend (65532) never migrates. A checkout whose Compose has no
# backend-init (an older release) keeps that release's own lifecycle.
# ---------------------------------------------------------------------------

INIT_SERVICES=$'db\nbackend-init\nbackend\nnotebook-gateway\nfrontend\nnginx'

@test "migrate upgrades through backend-init, never in the serving backend" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_LOG="$tmp/log" FAKE_SERVICES="$INIT_SERVICES" bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc --env-file $tmp/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'; wait_for_db() { :; }; cmd_migrate"
    [ "$status" -eq 0 ]
    grep -q '^schema_upgrade run \[init\]$' "$tmp/log"
    ! grep -q '^schema_upgrade run$' "$tmp/log"
}

@test "migrate reports a failed backend-init upgrade as a failure" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_LOG="$tmp/log" FAKE_SERVICES="$INIT_SERVICES" FAKE_RUN_STATUS=1 bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc --env-file $tmp/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'; wait_for_db() { :; }; cmd_migrate"
    [ "$status" -ne 0 ]
    [[ "$output" == *"Database upgrade failed"* ]]
}

@test "the settings check prepares the keyring first and stops on a rejected preparation" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_LOG="$tmp/log" FAKE_SERVICES="$INIT_SERVICES" bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc --env-file $tmp/.env'; check_backend_settings"
    [ "$status" -eq 0 ]
    [ "$(cut -d' ' -f1 "$tmp/log")" = "$(printf 'prepare\ncheck')" ]
    rm -f "$tmp/log"
    run env FAKE_LOG="$tmp/log" FAKE_SERVICES="$INIT_SERVICES" FAKE_PREPARE_STATUS=78 bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc --env-file $tmp/.env'; check_backend_settings"
    [ "$status" -eq 78 ]
    ! grep -q '^check' "$tmp/log"
}

@test "update with backend-init pulls it, prepares before the check and upgrades through it" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"; update_env "$tmp" v1.0.0
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" FAKE_SERVICES="$INIT_SERVICES" \
        BIOAF_SKIP_RESTART_WARN=1 bash -c "source '$tmp/harness.sh'; DC_PULL='$tmp/fake-dc --env-file $tmp/.env pull'; cmd_update 2.0.0 --yes"
    [ "$status" -eq 0 ]
    # Owner-approved change (review round 13, finding 1): the updater prepares the keyring itself right after the
    # checkout (the database kept as it is, then backend-init), where the install.sh hook used to; the settings check
    # prepares again with the pulled images.
    [ "$(grep -E '^(pull|prepare|check|up|schema_upgrade)' "$tmp/log" | grep -v 'no-deps nginx' | cut -d' ' -f1)" = \
      "$(printf 'up\nprepare\npull\nprepare\ncheck\nup\nschema_upgrade')" ]
    grep -q '^up args=\[.* up -d --no-recreate db\] tag=v2.0.0$' "$tmp/log"
    grep -q '^prepare tag=v2.0.0$' "$tmp/log"
    grep -q '^schema_upgrade run \[init\]$' "$tmp/log"
    [ -d "$tmp/.bioaf-keyring" ] && [ -d "$tmp/tls-upload" ] && [ -d "$tmp/update-requests" ]
}

@test "start prepares the keyring after the database and before the backend, and stops if it cannot" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    harness="source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc --env-file $tmp/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'
        wait_for_db() { :; }; ensure_cloud_logging() { :; }; ensure_update_agent() { :; }; ensure_pinned_image_tag() { :; }
        cmd_status() { :; }; sleep() { :; }"
    run env FAKE_LOG="$tmp/log" FAKE_SERVICES="$INIT_SERVICES" bash -c "$harness; cmd_start"
    [ "$status" -eq 0 ]
    [ "$(grep -E '^(up|prepare)' "$tmp/log" | sed -E 's/^up args=\[.* up -d ([a-z-]+)\].*/up \1/' | head -3)" = \
      "$(printf 'up db\nprepare tag=v1.0.0\nup backend')" ]
    rm -f "$tmp/log"
    run env FAKE_LOG="$tmp/log" FAKE_SERVICES="$INIT_SERVICES" FAKE_PREPARE_STATUS=73 bash -c "$harness; cmd_start"
    [ "$status" -ne 0 ]
    ! grep -q 'up -d backend' "$tmp/log"
}

@test "stop stops the notebook gateway with the other serving services, before the database" {
    # Left running, the gateway kept connections the database restart closed: after ./bioaf restart every
    # notebook open failed (500, then 403) until its pool recycled them (found live, dec-sec step 02).
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_LOG="$tmp/log" FAKE_SERVICES="$INIT_SERVICES" bash -c "source '$BIOAF_SCRIPT' >/dev/null
        DC='$tmp/fake-dc --env-file $tmp/.env'; SCRIPT_DIR='$tmp'; stop_lock() { :; }; cmd_stop"
    [ "$status" -eq 0 ]
    stopped="$(sed -nE 's/^stop args=\[.* stop ([a-z-]+)\].*/\1/p' "$tmp/log" | tr '\n' ' ')"
    [ "$stopped" = "nginx frontend notebook-gateway backend db " ] || { echo "$stopped"; false; }
}

@test "status reports the notebook gateway with the other serving services" {
    tmp="$(mktemp -d)"
    printf '#!/bin/sh\necho running\n' > "$tmp/dc"; chmod +x "$tmp/dc"
    run bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/dc'; cmd_status"
    [ "$status" -eq 0 ]
    [[ "$output" == *"notebook-gateway: running"* ]]
}

@test "start starts the notebook gateway after the backend, so a restart renews its database connections" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run env FAKE_LOG="$tmp/log" FAKE_SERVICES="$INIT_SERVICES" bash -c "source '$BIOAF_SCRIPT' >/dev/null
        DC='$tmp/fake-dc --env-file $tmp/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'
        wait_for_db() { :; }; ensure_cloud_logging() { :; }; ensure_update_agent() { :; }; ensure_pinned_image_tag() { :; }
        cmd_status() { :; }; sleep() { :; }; cmd_start"
    [ "$status" -eq 0 ]
    started="$(sed -nE 's/^up args=\[.* up -d ([a-z-]+)\].*/\1/p' "$tmp/log" | tr '\n' ' ')"
    [ "$started" = "db backend notebook-gateway frontend nginx " ] || { echo "$started"; false; }
}

@test "reset-db stops the gateway too and rebuilds the schema through backend-init before serving" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_LOG="$tmp/log" FAKE_SERVICES="$INIT_SERVICES" bash -c "source '$BIOAF_SCRIPT' >/dev/null
        DC='$tmp/fake-dc --env-file $tmp/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'; wait_for_db() { :; }
        printf 'yes\n' | cmd_reset_db"
    [ "$status" -eq 0 ]
    grep -q '^stop args=\[.*stop backend notebook-gateway frontend nginx\]' "$tmp/log"
    [ "$(grep -E '^(schema_upgrade|up)' "$tmp/log" | grep -v 'up -d db' | cut -d' ' -f1)" = "$(printf 'schema_upgrade\nup')" ]
}

@test "migrate-down stops the writers, downgrades through backend-init and leaves them stopped" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_LOG="$tmp/log" FAKE_SERVICES="$INIT_SERVICES" bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc --env-file $tmp/.env'; wait_for_db() { :; }; cmd_migrate_down 152"
    [ "$status" -eq 0 ]
    [ "$(cut -d' ' -f1 "$tmp/log")" = "$(printf 'stop\nschema_downgrade')" ]
    grep -q 'stop backend notebook-gateway' "$tmp/log"
    grep -q 'run --rm --no-deps -T backend-init schema-downgrade 152\]' "$tmp/log"
    ! grep -q '^up' "$tmp/log"
    [[ "$output" == *"matches revision 152"* ]]
}

@test "a failed downgrade is reported as one" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_LOG="$tmp/log" FAKE_SERVICES="$INIT_SERVICES" FAKE_DOWNGRADE_STATUS=1 bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc --env-file $tmp/.env'; wait_for_db() { :; }; cmd_migrate_down 152"
    [ "$status" -ne 0 ]
    [[ "$output" == *"Downgrade to 152 failed"* ]]
}

@test "an older release's Compose without backend-init keeps its own downgrade" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_LOG="$tmp/log" bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc --env-file $tmp/.env'; wait_for_db() { :; }; cmd_migrate_down 052"
    [ "$status" -eq 0 ]
    grep -q '^alembic downgrade args=\[.*exec -T backend alembic -c alembic/alembic.ini downgrade 052\]' "$tmp/log"
}

@test "the only serving-container schema mutations are the older-release fallbacks" {
    # Every exec of a mutating schema command sits in a has_backend_init-else branch.
    local script="$BATS_TEST_DIRNAME/../../bioaf"
    [ "$(grep -c 'exec -T backend python -m app.schema_upgrade run' "$script")" -eq 2 ]
    [ "$(grep -c 'exec -T backend alembic' "$script")" -eq 1 ]
    run bash -c "awk '/^schema_upgrade_op\\(\\)/,/^}/' '$script'"
    [[ "$output" == *"has_backend_init"* && "$output" == *"app.schema_upgrade run"* ]]
}

# --- rotation (plan 05C): prepare, readiness, recreate both cached readers, then rotate as non-root -----------

rotation_run() {
    run env FAKE_LOG="$tmp/log" FAKE_SERVICES="$INIT_SERVICES" "$@" bash -c "source '$BIOAF_SCRIPT' >/dev/null
        DC='$tmp/fake-dc --env-file $tmp/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'
        wait_for_db() { :; }; deploy_lock() { :; }; get_running_version() { echo 2.0.0; }
        wait_for_backend_ready() { echo ready >> '$tmp/log'; }
        cmd_rotate_encryption_keys \${ROTATE_ARGS:-}"
}

@test "rotation activates the new keyring in every cached process before re-encrypting as non-root" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    rotation_run
    [ "$status" -eq 0 ]
    [ "$(cut -d' ' -f1 "$tmp/log")" = "$(printf 'prepare\nreadiness\nup\nready\nrotate')" ]
    grep -q 'up -d --no-deps --force-recreate backend notebook-gateway' "$tmp/log"
    grep -q '^rotate args=\[.*run --rm --no-deps -T backend python -m app.cli.rotate_encryption_keys\]$' "$tmp/log"
    ! grep -q 'exec -T backend' "$tmp/log"
}

@test "a dry run projects the keyring and rewrites nothing, recreating nothing" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    rotation_run ROTATE_ARGS=--dry-run
    [ "$status" -eq 0 ]
    [ "$(cut -d' ' -f1 "$tmp/log")" = "$(printf 'prepare\nrotate')" ]
    grep -q 'rotate_encryption_keys --dry-run\]' "$tmp/log"
}

@test "rotation refuses to replace a backend older work nodes still need" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    rotation_run FAKE_READINESS=3
    [ "$status" -ne 0 ]
    ! grep -qE '^(up|rotate)' "$tmp/log"
}

@test "a failed preparation or re-encryption keeps every reader and says so" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    rotation_run FAKE_PREPARE_STATUS=78
    [ "$status" -ne 0 ]
    ! grep -qE '^(readiness|up|rotate)' "$tmp/log"
    rm -f "$tmp/log"
    rotation_run FAKE_ROTATE_STATUS=1
    [ "$status" -ne 0 ]
    [[ "$output" == *"Keep every reader key"* ]]
}

@test "rotation accepts only --dry-run" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    rotation_run ROTATE_ARGS=--retire-old
    [ "$status" -eq 64 ]
    [ ! -e "$tmp/log" ]
}

@test "activate-encryption-keys projects and recreates both processes after a reader is retired" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    run env FAKE_LOG="$tmp/log" FAKE_SERVICES="$INIT_SERVICES" bash -c "source '$BIOAF_SCRIPT' >/dev/null
        DC='$tmp/fake-dc --env-file $tmp/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'
        wait_for_db() { :; }; deploy_lock() { :; }; get_running_version() { echo 2.0.0; }
        wait_for_backend_ready() { echo ready >> '$tmp/log'; }
        cmd_activate_encryption_keys"
    [ "$status" -eq 0 ]
    [ "$(cut -d' ' -f1 "$tmp/log")" = "$(printf 'prepare\nreadiness\nup\nready')" ]
}

# --- GEO advisory report export (plan 05C) -----------------------------------------------------------------

REPORT=bioaf_geo_association_advisory_155_20261128T101500Z.jsonl

report_run() {
    run env FAKE_LOG="$tmp/log" "$@" bash -c "source '$BIOAF_SCRIPT' >/dev/null; DC='$tmp/fake-dc --env-file $tmp/.env'; SCRIPT_DIR='$tmp'
        cmd_geo_association_report \${REPORT_ARGS}"
}

@test "a report is saved from the volume, created only for this user" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    report_run FAKE_REPORT=$'{"policy_revision": 1}\n' REPORT_ARGS="$REPORT --output $tmp/out.jsonl"
    [ "$status" -eq 0 ]
    [ "$(cat "$tmp/out.jsonl")" = '{"policy_revision": 1}' ]
    [ "$(stat -c %a "$tmp/out.jsonl" 2>/dev/null || stat -f %Lp "$tmp/out.jsonl")" = 600 ]
    grep -q "run --rm --no-deps -T backend python -m app.cli.export_geo_association_report $REPORT\]" "$tmp/log"
}

@test "a report name outside the format or an existing destination is refused" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    report_run REPORT_ARGS="../../etc/passwd --output $tmp/out"
    [ "$status" -eq 64 ]
    [ ! -e "$tmp/out" ] && [ ! -e "$tmp/log" ]
    echo keep > "$tmp/existing"
    report_run REPORT_ARGS="$REPORT --output $tmp/existing"
    [ "$status" -ne 0 ]
    [ "$(cat "$tmp/existing")" = keep ]
}

@test "a historical report is read from backups/ with the operator's own access" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    mkdir -m 700 "$tmp/backups"; echo '{"historical": true}' > "$tmp/backups/$REPORT"
    report_run FAKE_REPORT_STATUS=4 REPORT_ARGS="$REPORT --output $tmp/out.jsonl"
    [ "$status" -eq 0 ]
    [ "$(cat "$tmp/out.jsonl")" = '{"historical": true}' ]
    [[ "$output" == *"historical report"* ]]
}

@test "a report that exists nowhere leaves no file behind" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    report_run FAKE_REPORT_STATUS=4 REPORT_ARGS="$REPORT --output $tmp/out.jsonl"
    [ "$status" -ne 0 ]
    [ ! -e "$tmp/out.jsonl" ]
}

# ---------------------------------------------------------------------------
# Host log collection on EC2 and one Compose selection (plan step 12). Shell-state tests: the stubs prove which
# files are installed, what is validated, restarted or refused, and which Compose files are selected. The real
# collector, driver and socket are proved by tests/integration/host_logging/fluent_bit_fixture.sh.
# ---------------------------------------------------------------------------

# ec2_env <tmp>: cloud_env on an EC2 host; the collector lives under <tmp>/etc, its socket under <tmp>/run.
ec2_env() {
    local tmp="$1"
    cloud_env "$tmp"
    mkdir -p "$tmp/run" "$tmp/etc/systemd"
    # docker: the collector's dry run (FAKE_DRYRUN_STATUS); systemctl restart creates the collector's socket.
    cat > "$tmp/bin/docker" <<'STUB'
#!/bin/sh
echo "docker $*" >> "$FAKE_LOG"
case "$*" in *--dry-run*) echo "DRYRUN-DETAIL-MARKER"; exit "${FAKE_DRYRUN_STATUS:-0}" ;; esac
[ "$1" = inspect ] && { printf '%s\n' "$FAKE_INSPECT"; exit "${FAKE_INSPECT_STATUS:-0}"; }
exit 0
STUB
    # systemctl behaves like systemd for the collector: enable and restart need the unit file, and the collector
    # starts (creating its socket) only when its config and filter are in place too. Review round 1: the earlier
    # double accepted an activation with the unit or config still missing.
    cat > "$tmp/bin/systemctl" <<STUB
#!/bin/sh
echo "systemctl \$*" >> "\$FAKE_LOG"
unit='$tmp/etc/systemd/bioaf-log-collector.service'
dir='$tmp/etc/bioaf-log-collector'
case "\$1" in
    enable) [ -f "\$unit" ] || { echo "Unit file bioaf-log-collector.service does not exist." >&2; exit 1; } ;;
    restart) [ -f "\$unit" ] || { echo "Unit bioaf-log-collector.service not found." >&2; exit 5; }
        [ "\${FAKE_RESTART_STATUS:-0}" = 0 ] || exit "\$FAKE_RESTART_STATUS"
        rm -f '$tmp/run/forward.sock'
        if [ -f "\$dir/fluent-bit.conf" ] && [ -f "\$dir/fluent-bit-host.lua" ] && [ "\${FAKE_NO_SOCKET:-0}" != 1 ]; then
            python3 -c "import socket; s = socket.socket(socket.AF_UNIX); s.bind('$tmp/run/forward.sock')" 2>/dev/null
        fi
        exit 0 ;;
    disable) rm -f '$tmp/run/forward.sock'; exit 0 ;;
    # Owner-approved change (review round 8, finding 5): like systemd, is-active prints the state unless --quiet.
    is-active) if [ -S '$tmp/run/forward.sock' ]; then [ "\$2" = --quiet ] || echo active; exit "\${FAKE_ACTIVE_STATUS:-0}"; fi
        [ "\$2" = --quiet ] || echo inactive; exit 3 ;;
esac
exit 0
STUB
    printf '#!/bin/sh\necho "systemd-analyze $*" >> "$FAKE_LOG"\nexit "${FAKE_UNIT_STATUS:-0}"\n' > "$tmp/bin/systemd-analyze"
    chmod +x "$tmp/bin/docker" "$tmp/bin/systemctl" "$tmp/bin/systemd-analyze"
    cat >> "$tmp/cloud.sh" <<HARNESS
LOG_COLLECTOR_DIR='$tmp/etc/bioaf-log-collector'
LOG_COLLECTOR_UNIT='$tmp/etc/systemd/bioaf-log-collector.service'
LOG_COLLECTOR_SOCKET='$tmp/run/forward.sock'
LOG_COLLECTOR_ACTIVE_WAIT=0
CLOUDWATCH_AGENT_CONFIG_DIR='$tmp/opt/amazon-cloudwatch-agent/etc'
# Owner-approved change (review round 11, finding 4): the agent's second documented location, isolated too.
CLOUDWATCH_AGENT_ALT_CONFIG_DIR='$tmp/etc/amazon/amazon-cloudwatch-agent'
HARNESS
}

ec2_run() {  # ec2_run <tmp> [env...]: ensure_cloud_logging on the EC2 host, then print the selected DC
    local tmp="$1"; shift
    run env FAKE_LOG="$tmp/log" FAKE_HOST="ec2 aws-123456789012-us-west-1" "$@" \
        bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging && echo \"DC=\$DC\" && echo \"INSTALLATION=\${BIOAF_LOG_INSTALLATION:-}\"" </dev/null
}

@test "a fresh EC2 host gets the collector's filter, config and unit validated, installed and started" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    ec2_run "$tmp"
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    dir="$tmp/etc/bioaf-log-collector"
    head -1 "$dir/fluent-bit-host.lua" | grep -q '^# bioaf-managed: log-collector-lua/v1 sha256=\|^-- \|^#'
    grep -q 'local INSTALLATION = "aws-123456789012-us-west-1"' "$dir/fluent-bit-host.lua"
    grep -q 'region            us-west-1' "$dir/fluent-bit.conf"
    grep -q 'log_group_name    /bioaf/123456789012-us-west-1/application' "$dir/fluent-bit.conf"
    # Owner-approved change (review round 3, finding 7): the image comes from its one definition.
    image="$(python3 -I -c 'import json, sys; print(json.load(open(sys.argv[1]))["image"])' "$REPO_ROOT/backend/app/log_collector.json")"
    [[ "$image" == *@sha256:* ]] && grep -qF "$image" "$tmp/etc/systemd/bioaf-log-collector.service"
    ! grep -rq '@[A-Z_]*@' "$dir" "$tmp/etc/systemd"
    grep -q '^docker run --rm --log-driver none .*--dry-run' "$tmp/log"
    grep -q '^systemd-analyze verify' "$tmp/log"
    grep -q '^systemctl restart bioaf-log-collector.service$' "$tmp/log"
    # The services get the EC2 logging override and the verified installation marker.
    [[ "$output" == *"DC=$tmp/fake-config -f "*"docker/docker-compose.logging-ec2.yml"* ]]
    [[ "$output" == *"INSTALLATION=aws-123456789012-us-west-1"* ]]
}

@test "a current, healthy EC2 collector is neither rewritten nor restarted" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    ec2_run "$tmp"
    : > "$tmp/log"
    ec2_run "$tmp"
    [ "$status" -eq 0 ]
    ! grep -qE '^systemctl (restart|daemon-reload)|--dry-run' "$tmp/log"
}

@test "a current but stopped EC2 collector is restarted once and must come back" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    ec2_run "$tmp"
    rm -f "$tmp/run/forward.sock"; : > "$tmp/log"
    ec2_run "$tmp"
    [ "$status" -eq 0 ]
    [ "$(grep -c '^systemctl restart bioaf-log-collector.service' "$tmp/log")" -eq 1 ]
    rm -f "$tmp/run/forward.sock"
    ec2_run "$tmp" FAKE_NO_SOCKET=1
    [ "$status" -ne 0 ]
    [[ "$output" == *"systemctl status bioaf-log-collector"* ]]
}

@test "a collector config the collector rejects is not installed and nothing is restarted" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    ec2_run "$tmp" FAKE_DRYRUN_STATUS=1
    [ "$status" -ne 0 ]
    [ ! -e "$tmp/etc/bioaf-log-collector/fluent-bit.conf" ] && [ ! -e "$tmp/etc/systemd/bioaf-log-collector.service" ]
    ! grep -q '^systemctl restart' "$tmp/log"
    [[ "$output" != *"DRYRUN-DETAIL-MARKER"* ]]
}

@test "a CloudWatch agent that already reads container logs stops the collector install" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    mkdir -p "$tmp/opt/amazon-cloudwatch-agent/etc"
    printf '{"logs": {"logs_collected": {"files": {"collect_list": [{"file_path": "/var/lib/docker/containers/*/*.log"}]}}}}' \
        > "$tmp/opt/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json"
    ec2_run "$tmp"
    [ "$status" -ne 0 ]
    [[ "$output" == *"already reads container logs"* ]]
    [ ! -e "$tmp/etc/bioaf-log-collector" ]
    [ -s "$tmp/opt/amazon-cloudwatch-agent/etc/amazon-cloudwatch-agent.json" ]
}

@test "direct delivery on EC2 installs nothing and selects no override, and refuses bioAF's own collector" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    ec2_run "$tmp" FAKE_DELIVERY=direct
    [ "$status" -eq 0 ]
    [[ "$output" == *"DC=$tmp/fake-config"$'\n'* ]] || [[ "$output" == *"DC=$tmp/fake-config" ]]
    [[ "$output" != *"logging-ec2"* ]]
    [ ! -e "$tmp/etc/bioaf-log-collector" ]
    ec2_run "$tmp"
    ec2_run "$tmp" FAKE_DELIVERY=direct
    [ "$status" -ne 0 ]
    [[ "$output" == *"ingested twice"* ]]
}

# Review round 9, finding 2: overlap is decided from the CloudWatch agent's effective inputs, fragments included:
# decoded JSON values (escaped slashes) and wildcard paths, through the one EC2 inspection for both delivery modes.
@test "a CloudWatch fragment selecting container logs through escapes or wildcards is overlap in both modes" {
    # Review round 10, finding 2: normalized paths, truncated JSON (unknown) and a log group named docker (unrelated).
    for rule in unrelated literal glob escaped normalized truncated group; do
        tmp="$(mktemp -d)"; ec2_env "$tmp"
        etc="$tmp/opt/amazon-cloudwatch-agent/etc"
        mkdir -p "$etc/amazon-cloudwatch-agent.d"
        printf '{"logs": {}}\n' > "$etc/amazon-cloudwatch-agent.json"
        group=application
        case "$rule" in
            unrelated) path='/var/log/mail/*.log' ;;
            literal) path='/var/lib/docker/containers/*/*.log' ;;
            glob) path='/var/lib/docker/*/*/*.log' ;;
            escaped) path='\/var\/lib\/docker\/containers\/*\/*.log' ;;
            normalized) path='/var/lib/docker/./containers/*/*.log' ;;
            truncated | group) path='/var/log/mail/*.log'; group=docker ;;
        esac
        printf '{"logs": {"logs_collected": {"files": {"collect_list": [{"file_path": "%s", "log_group_name": "%s"}]}}}}\n' \
            "$path" "$group" > "$etc/amazon-cloudwatch-agent.d/file_extra.json"
        [ "$rule" = truncated ] && printf '{"logs":{"logs_collected":' > "$etc/amazon-cloudwatch-agent.d/file_extra.json"
        run bash -c "source '$tmp/cloud.sh'; cloudwatch_agent_container_collection" </dev/null
        case "$rule" in unrelated | group) expected=none ;; truncated) expected=unknown ;; *) expected=overlap ;; esac
        [ "$output" = "$expected" ] || { echo "$rule: $output"; false; }
        ec2_run "$tmp" FAKE_DELIVERY=direct
        if [ "$expected" = none ]; then [ "$status" -eq 0 ] || { echo "$rule direct: $output"; false; }
        else [ "$status" -ne 0 ] || { echo "$rule direct: $output"; false; }; fi
        ec2_run "$tmp"
        if [ "$expected" = none ]; then [ "$status" -eq 0 ] || { echo "$rule stdout: $output"; false; }
        else [ "$status" -ne 0 ] && [ ! -e "$tmp/etc/bioaf-log-collector/fluent-bit.conf" ] || { echo "$rule stdout: $output"; false; }; fi
    done
}

# Review round 9, finding 3: ownership is not readiness. An operator-managed collector file is never changed and its
# service never touched, but no container starts until the collector is positively running.
@test "an operator-managed Ops Agent config must have a running agent before any container starts" {
    for active in 3 0; do
        tmp="$(mktemp -d)"; cloud_env "$tmp"
        printf '# bioaf-managed: operator\nlogging:\n  receivers: {}\n' > "$tmp/etc/config.yaml"
        cp "$tmp/etc/config.yaml" "$tmp/before"
        run env FAKE_LOG="$tmp/log" FAKE_ACTIVE_STATUS="$active" bash -c "source '$tmp/cloud.sh'; compose_up -d backend" </dev/null
        cmp -s "$tmp/before" "$tmp/etc/config.yaml"
        ! grep -q '^systemctl restart' "$tmp/log" || { cat "$tmp/log"; false; }
        if [ "$active" = 3 ]; then
            [ "$status" -ne 0 ] && ! grep -q '^up ' "$tmp/log" || { echo "$output"; cat "$tmp/log"; false; }
            [[ "$output" == *"not running its log collectors"* ]] || { echo "$output"; false; }
        else
            [ "$status" -eq 0 ] && grep -q '^up ' "$tmp/log" || { echo "$output"; cat "$tmp/log"; false; }
        fi
    done
}

@test "an operator-managed EC2 collector must be running and listening before any container starts" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    ec2_run "$tmp"
    [ "$status" -eq 0 ] || { echo "$output"; false; }
    printf '# bioaf-managed: operator\n' >> "$tmp/etc/bioaf-log-collector/fluent-bit.conf"
    cp "$tmp/etc/bioaf-log-collector/fluent-bit.conf" "$tmp/before"
    for healthy in false true; do
        if [ "$healthy" = false ]; then rm -f "$tmp/run/forward.sock"
        else python3 -c "import socket; s = socket.socket(socket.AF_UNIX); s.bind('$tmp/run/forward.sock')"; fi
        : > "$tmp/log"
        run env FAKE_LOG="$tmp/log" FAKE_HOST="ec2 aws-123456789012-us-west-1" bash -c "source '$tmp/cloud.sh'; compose_up -d backend" </dev/null
        cmp -s "$tmp/before" "$tmp/etc/bioaf-log-collector/fluent-bit.conf"
        ! grep -qE '^systemctl (restart|enable|disable|daemon-reload)' "$tmp/log" || { cat "$tmp/log"; false; }
        if [ "$healthy" = false ]; then
            [ "$status" -ne 0 ] && ! grep -q '^up ' "$tmp/log" || { echo "$output"; cat "$tmp/log"; false; }
            [[ "$output" == *"not running or not listening"* ]] || { echo "$output"; false; }
        else
            [ "$status" -eq 0 ] && grep -q '^up ' "$tmp/log" || { echo "$output"; cat "$tmp/log"; false; }
        fi
    done
}

# Review round 9, finding 5: --no-recreate keeps an existing database as it is, but a database it creates is checked
# by the shared verifier before keyring preparation continues, on both clouds.
@test "keyring preparation checks a database it creates, and leaves an existing one as it is" {
    for host in gce ec2; do
        for mode in normal-new prepare-existing prepare-stopped prepare-new; do
            tmp="$(mktemp -d)"
            cat > "$tmp/script.sh" <<'SCRIPT'
source "$1" >/dev/null
host="$2"; mode="$3"
if [ "$mode" = prepare-existing ] || [ "$mode" = prepare-stopped ]; then echo preserved > db; fi
host_python_require() { return 0; }
has_backend_init() { return 0; }
ensure_host_dirs() { return 0; }
wait_for_db() { echo waited >> calls; }
maintenance_op() { echo prepared >> calls; }
fake_compose() {
    echo "$*" >> calls
    case "$1" in
        # Like Compose, ps lists a stopped container only with --all (review round 10, finding 5).
        ps) if [ "$mode" = prepare-stopped ] && [ ! -e running ] && [[ " $* " != *" --all "* ]]; then return 0; fi
            if [ -e db ]; then cat db; fi ;;
        up) touch running; if [ ! -e db ]; then echo created > db; fi ;;
        *) return 1 ;;
    esac
}
docker() { echo "$*" >> calls; return 1; }  # the created database cannot be inspected
ensure_cloud_logging() {
    DC=fake_compose
    if [ "$host" = gce ]; then HOST_LOG_COLLECTION='gce gcp-project-a'; else HOST_LOG_COLLECTION='ec2 aws-123456789012-us-west-1'; fi
}
rc=0
if [ "$mode" = normal-new ]; then compose_up -d db || rc=$?; else cmd_prepare_backend_init || rc=$?; fi
echo "result $rc"
SCRIPT
            run bash -c 'cd "$1" && bash script.sh "$2" "$3" "$4"' _ "$tmp" "$BIOAF_SCRIPT" "$host" "$mode"
            if [ "$mode" = prepare-existing ] || [ "$mode" = prepare-stopped ]; then
                [ "$(cat "$tmp/db")" = preserved ] && grep -qx prepared "$tmp/calls" || { echo "$host $mode: $output"; cat "$tmp/calls"; false; }
                grep -qx 'up -d --no-recreate db' "$tmp/calls" && ! grep -q '^inspect' "$tmp/calls"
            else
                grep -qx 'inspect created' "$tmp/calls" && [[ "$output" != *"result 0"* ]] || { echo "$host $mode: $output"; cat "$tmp/calls"; false; }
                ! grep -qx prepared "$tmp/calls"
            fi
        done
    done
}

# Review round 10, finding 5: local and direct routes list nothing; a managed route that cannot list its containers
# stops preparation and says why, even though preparation hides Compose's own output.
@test "keyring preparation lists containers only on a managed route, and a listing failure is reported" {
    for route in none direct "gce gcp-project-a" "ec2 aws-123456789012-us-west-1"; do
        tmp="$(mktemp -d)"
        cat > "$tmp/script.sh" <<'SCRIPT'
source "$1" >/dev/null
route="$2"
host_python_require() { return 0; }
has_backend_init() { return 0; }
ensure_host_dirs() { return 0; }
wait_for_db() { echo waited >> calls; }
maintenance_op() { echo prepared >> calls; }
fake_compose() { echo "$*" >> calls; case "$1" in ps) return 1 ;; up) return 0 ;; esac; }
ensure_cloud_logging() { DC=fake_compose; HOST_LOG_COLLECTION="$route"; }
rc=0; cmd_prepare_backend_init || rc=$?
echo "result $rc"
SCRIPT
        run bash -c 'cd "$1" && bash script.sh "$2" "$3"' _ "$tmp" "$BIOAF_SCRIPT" "$route"
        case "$route" in
            none | direct) grep -qx prepared "$tmp/calls" && ! grep -q '^ps ' "$tmp/calls" || { echo "$route: $output"; cat "$tmp/calls"; false; } ;;
            *) [[ "$output" != *"result 0"* && "$output" == *"could not be listed"* ]] && ! grep -qx prepared "$tmp/calls" \
                || { echo "$route: $output"; cat "$tmp/calls"; false; } ;;
        esac
    done
}

# Review round 10, finding 1: presence and markers come from the shared observation. A failed check before the Ops
# Agent install never lets an operator's config be set aside; a marker that cannot be read is not a local host.
@test "a failed presence check before the Ops Agent install leaves the operator's config and installs nothing" {
    for observe in readable unavailable; do
        tmp="$(mktemp -d)"
        cat > "$tmp/script.sh" <<'SCRIPT'
source "$1" >/dev/null
observe="$2"
OPS_AGENT_ENGINE="$PWD/absent-engine"
OPS_AGENT_CONFIG="$PWD/config"
printf '# bioaf-managed: operator\n# keep my config\n' > config
cp config original
curl() { echo fetched >> calls; return 0; }
sudo() {
    if [ "$*" = "test -e $OPS_AGENT_CONFIG" ] && [ "$observe" = unavailable ] && [ ! -e seen ]; then touch seen; return 1; fi
    case "$1" in
        bash) echo installed >> calls; return 0 ;;
        test|cat|mkdir|chmod|cp|mv|rm|tee|touch|head|grep) command "$@" ;;
        *) return 1 ;;
    esac
}
ops_agent_validate() { return 0; }
ops_agent_activate() { echo started >> calls; }
ops_agent_healthy() { return 0; }
rc=0; _reconcile_gce_collection gcp-project-a "$PWD/detail" || rc=$?
echo "result $rc"
SCRIPT
        run bash -c 'cd "$1" && bash script.sh "$2" "$3"' _ "$tmp" "$BIOAF_SCRIPT" "$observe"
        cmp -s "$tmp/original" "$tmp/config" && [ ! -e "$tmp/config.package-default" ] || { echo "$observe: $output"; false; }
        if [ "$observe" = unavailable ]; then
            [[ "$output" == *"result 1"* ]] && ! grep -qx installed "$tmp/calls" 2>/dev/null || { echo "$output"; false; }
        fi
    done
}

@test "without metadata, a collector marker that cannot be read is never taken for a local host" {
    for host in none gce ec2; do
        for read in ok error; do
            tmp="$(mktemp -d)"
            cat > "$tmp/script.sh" <<'SCRIPT'
source "$1" >/dev/null
host="$2"; read="$3"
OPS_AGENT_CONFIG="$PWD/ops"; LOG_COLLECTOR_DIR="$PWD/ec2"; LOG_COLLECTOR_UNIT="$PWD/unit"
ENV_FILE="$PWD/env"; : > "$ENV_FILE"
echo template > template
case "$host" in
    gce) managed_file_render ops-agent-config/v3 template > "$OPS_AGENT_CONFIG" ;;
    ec2) managed_file_render log-collector-unit/v1 template > "$LOG_COLLECTOR_UNIT" ;;
esac
if [ "$read" = error ]; then  # every read of the marker fails, whatever reads it
    cat() { case " $* " in *" $OPS_AGENT_CONFIG "* | *" $LOG_COLLECTOR_UNIT "*) return 1 ;; esac; command cat "$@"; }
    head() { case " $* " in *" $OPS_AGENT_CONFIG "* | *" $LOG_COLLECTOR_UNIT "*) return 1 ;; esac; command head "$@"; }
fi
curl() { return 1; }
sudo() { echo sudo >> calls; return 1; }
mock_compose() { echo "$*" >> calls; }
DC=mock_compose
rc=0; compose_up -d db || rc=$?
echo "result $rc $HOST_LOG_COLLECTION"
SCRIPT
            run bash -c 'cd "$1" && bash script.sh "$2" "$3" "$4"' _ "$tmp" "$BIOAF_SCRIPT" "$host" "$read"
            if [ "$host" = none ]; then
                [[ "$output" == *"result 0 none"* ]] && [ "$(cat "$tmp/calls")" = "up -d db" ] || { echo "$host $read: $output"; false; }
            else
                [[ "$output" != *"result 0"* ]] && [ ! -e "$tmp/calls" ] || { echo "$host $read: $output"; cat "$tmp/calls"; false; }
            fi
        done
    done
}

# Review round 11, finding 1: the deployment lock and the host log route come before any destructive or persistent
# change (a volume removal, a database drop, an image pin), in setup, reset-db, start and update retries, on both
# clouds. Every lifecycle operation is a recording double; nothing real is stopped, removed or written.
@test "a rejected host log route stops every lifecycle command before anything is removed, dropped or pinned" {
    for host in gce ec2; do
        for action in restart start retry setup setup-busy reset; do
            tmp="$(mktemp -d)"
            cat > "$tmp/script.sh" <<'SCRIPT'

source "$1" >/dev/null
review_host="$2"
review_action="$3"
SCRIPT_DIR="$PWD"
HOME="$PWD"
ENV_FILE="$PWD/fixture.env"
UPDATE_GATE_DIR="$PWD/update-gate"
HOST_IO_PY=""
DC=simulated_compose
: > calls
: > "$ENV_FILE"
if [ "$review_action" = retry ]; then echo BIOAF_IMAGE_TAG=v1.0.0 > "$ENV_FILE"; fi
cp "$ENV_FILE" before
host_python_require() { return 0; }
refuse_during_key_recovery() { return 0; }
refuse_during_host_maintenance() { return 0; }
release_unknown_marker() { echo "$PWD/unknown"; }
deploy_lock() {
    echo lock >> calls
    if [ "$review_action" = setup-busy ]; then return "$DEPLOY_BUSY"; fi
    return 0
}
deploy_interrupted() { return 1; }
deploy_mark_candidate() { return 0; }
deploy_operation_start() { return 1; }
reopen_work_node_launches() { return 0; }
write_update_status() { return 0; }
get_running_version() { echo 2.0.0; }
db_upgrade_settled() { return 1; }
check_backend_settings() { return 0; }
backup_database() { return 0; }
wait_for_db() { return 0; }
ensure_host_dirs() { return 0; }
ensure_backups_dir() { return 0; }
ensure_update_gate_dir() { return 0; }
ensure_host_maintenance() { return 0; }
ensure_update_agent() { return 0; }
has_backend_init() { return 0; }
maintenance_op() { echo "$1" >> calls; }
host_log_collection_mode() { echo route >> calls; echo "direct $review_host"; }
simulated_collection() { if [ "$review_action" = setup-busy ]; then echo none; else echo overlap; fi; }
ops_agent_container_collection() { simulated_collection; }
log_collector_container_collection() { simulated_collection; }
resolve_and_pull_images() { exit 91; }
simulated_compose() {
    case "$1" in
        config) echo '{"volumes":{"pgdata":{"name":"test-volume"}}}' ;;
        ps) echo running ;;
        exec) echo "$4" >> calls ;;
        down) echo "$*" >> calls ;;
        stop|up) echo "$1" >> calls ;;
        *) echo unexpected >> calls; return 1 ;;
    esac
}
docker() { case "$1" in info|volume) return 0 ;; *) return 1 ;; esac; }
curl() { return 1; }
sudo() { return 1; }
uname() { echo Linux; }
git() { if [ "$3" = checkout ]; then echo checkout >> calls; fi; return 0; }
io_init() { return 0; }
section() { return 0; }
step() { shift 2; if [ "$1" = "$PWD/install.sh" ]; then return 0; fi; "$@"; }
maybe_step() { step "$@"; }
set +e
(
    set -e
    case "$review_action" in
        setup|setup-busy) cmd_setup --version 2.0.0 ;;
        reset) cmd_reset_db <<< yes ;;
        restart) cmd_restart ;;
        start) cmd_start ;;
        retry) cmd_update 2.0.0 --yes ;;
    esac
)
echo "result $?"
SCRIPT
            run bash -c 'cd "$1" && bash script.sh "$2" "$3" "$4"' _ "$tmp" "$BIOAF_SCRIPT" "$host" "$action"
            [[ "$output" != *"result 0"* ]] || { echo "$host $action: $output"; false; }
            if [ "$action" = setup-busy ]; then
                [ "$(cat "$tmp/calls")" = lock ] || { echo "$host $action"; cat "$tmp/calls"; false; }
                continue
            fi
            grep -qx route "$tmp/calls" || { echo "$host $action: $output"; cat "$tmp/calls"; false; }
            ! grep -qxE 'down -v|stop|up|dropdb|createdb|schema-upgrade' "$tmp/calls" || { echo "$host $action"; cat "$tmp/calls"; false; }
            cmp -s "$tmp/before" "$tmp/fixture.env" || { echo "$host $action: the image pin changed"; false; }
            if [ "$action" = setup ]; then
                [ "$(grep -nx lock "$tmp/calls" | cut -d: -f1)" -lt "$(grep -nx checkout "$tmp/calls" | cut -d: -f1)" ] \
                    && [ "$(grep -nx checkout "$tmp/calls" | cut -d: -f1)" -lt "$(grep -nx route "$tmp/calls" | cut -d: -f1)" ] \
                    || { cat "$tmp/calls"; false; }
            fi
        done
    done
}

# Review round 11, finding 2: each package command's own result decides, and a config the operator marked is never
# moved, even one that appears during the install.
@test "the Ops Agent install stops on a failed download or installation and keeps an operator's config" {
    for case in package-default download-failed install-failed operator-arrives; do
        tmp="$(mktemp -d)"
        cat > "$tmp/script.sh" <<'SCRIPT'

source "$1" >/dev/null
review_case="$2"
OPS_AGENT_ENGINE="$PWD/missing-engine"
OPS_AGENT_CONFIG="$PWD/config"
: > calls
curl() {
    echo download >> calls
    if [ "$review_case" = download-failed ]; then return 22; fi
    : > add-google-cloud-ops-agent-repo.sh
}
sudo() {
    case "$1" in
        bash)
            echo installer >> calls
            if [ "$review_case" = download-failed ]; then return 1; fi
            if [ "$review_case" = operator-arrives ]; then
                printf '# bioaf-managed: operator\n# local settings\n' > config
            else
                echo '# simulated package default' > config
            fi
            if [ "$review_case" = install-failed ]; then return 1; fi
            return 0 ;;
        test|cat|mkdir|chmod|cp|mv|rm|tee|touch|head|grep) command "$@" ;;
        *) return 1 ;;
    esac
}
ops_agent_validate() { echo validation >> calls; [ "$review_case" != download-failed ]; }
ops_agent_activate() { echo activation >> calls; }
ops_agent_healthy() { return 0; }
rc=0
_reconcile_gce_collection gcp-project-a "$PWD/detail" || rc=$?
echo "result $rc"
SCRIPT
        run bash -c 'cd "$1" && bash script.sh "$2" "$3"' _ "$tmp" "$BIOAF_SCRIPT" "$case"
        calls="$(cat "$tmp/calls")"
        case "$case" in
            package-default) [[ "$output" == *"result 0"* ]] && grep -qx activation "$tmp/calls" && grep -q 'ops-agent-config/v3' "$tmp/config" ;;
            operator-arrives) grep -q 'local settings' "$tmp/config" && ! grep -qx activation "$tmp/calls" && [ ! -e "$tmp/config.package-default" ] ;;
            download-failed) [ "$calls" = download ] && [[ "$output" != *"result 0"* ]] && [ ! -e "$tmp/config.package-default" ] ;;
            install-failed) [ "$calls" = "$(printf 'download\ninstaller')" ] && [[ "$output" != *"result 0"* ]] && [ ! -e "$tmp/config.package-default" ] ;;
        esac || { echo "$case: $output"; echo "$calls"; false; }
    done
}

# Review round 11, finding 3: one classifier for collector files; the unmarked legacy config and a snapshot that
# cannot be read back are never a local host.
@test "without metadata, the legacy config or an unreadable snapshot is never taken for a local host" {
    for host in none gce ec2 legacy; do
        for read in ok error snapshot-error; do
            tmp="$(mktemp -d)"
            mkdir -p "$tmp/tests/shell/fixtures" && cp "$BATS_TEST_DIRNAME/fixtures/ops-agent-config.v0.6.3.yaml" "$tmp/tests/shell/fixtures/"
            cat > "$tmp/script.sh" <<'SCRIPT'
SCRIPT_DIR_OVERRIDE="$PWD"

source "$1" >/dev/null
review_host="$2"
review_read="$3"
OPS_AGENT_CONFIG="$PWD/ops"
LOG_COLLECTOR_DIR="$PWD/ec2"
LOG_COLLECTOR_UNIT="$PWD/unit"
ENV_FILE="$PWD/env"
: > "$ENV_FILE"
echo template > template
case "$review_host" in
    gce) managed_file_render ops-agent-config/v3 template > "$OPS_AGENT_CONFIG" ;;
    ec2) managed_file_render log-collector-unit/v1 template > "$LOG_COLLECTOR_UNIT" ;;
    legacy) cp "$SCRIPT_DIR_OVERRIDE/tests/shell/fixtures/ops-agent-config.v0.6.3.yaml" "$OPS_AGENT_CONFIG"
        [ "$(_mf_sha256 < "$OPS_AGENT_CONFIG")" = "$OPS_AGENT_LEGACY_SHA256" ] || exit 6 ;;
esac
head() {
    if [ "$review_read" = error ] && { [ "$2" = "$OPS_AGENT_CONFIG" ] || [ "$2" = "$LOG_COLLECTOR_UNIT" ]; }; then return 1; fi
    if [ "$review_read" = snapshot-error ] && [ "$1" = -1 ] && [ -f "$2" ]; then return 1; fi
    command head "$@"
}
curl() { return 1; }
sudo() { echo sudo >> calls; return 1; }
mock_compose() { echo "$*" >> calls; }
DC=mock_compose
rc=0
compose_up -d db || rc=$?
echo "result $rc $HOST_LOG_COLLECTION"
SCRIPT
            run bash -c 'cd "$1" && bash script.sh "$2" "$3" "$4"' _ "$tmp" "$BIOAF_SCRIPT" "$host" "$read"
            if [ "$host" = none ]; then
                [[ "$output" == *"result 0 none"* ]] && [ "$(cat "$tmp/calls")" = "up -d db" ] || { echo "$host $read: $output"; false; }
            else
                [[ "$output" != *"result 0"* ]] && [ ! -e "$tmp/calls" ] || { echo "$host $read: $output"; cat "$tmp/calls"; false; }
            fi
        done
    done
}

# Review rounds 11 and 13, finding 2: direct delivery on GCE is accepted only for a comment-only config read back
# completely; a managed or custom config is refused at any size (an early match is a match, never an error).
@test "direct delivery on GCE needs a snapshot that was read back completely" {
    for config in managed comments custom large-custom large-managed; do
        for read in ok failed; do
            tmp="$(mktemp -d)"
            cat > "$tmp/script.sh" <<'SCRIPT'

source "$1" >/dev/null
OPS_AGENT_CONFIG="$PWD/config"
review_config="$2"
review_read="$3"
if [ "$review_config" = large-managed ]; then
    cp "$SCRIPT_DIR/docker/ops-agent-config.yaml" template
    python3 -I -c 'print("# padding for the read test\n" * 12000)' >> template
    managed_file_render ops-agent-config/v3 template > config
elif [ "$review_config" = managed ]; then
    managed_file_render ops-agent-config/v3 "$SCRIPT_DIR/docker/ops-agent-config.yaml" > config
elif [[ "$review_config" == *custom ]]; then
    printf 'logging:\n  receivers:\n    files: {type: files, include_paths: [/var/lib/docker/containers/*/*.log]}\n  service:\n    pipelines:\n      docker: {receivers: [files]}\n' > config
else
    echo '# no collector' > config
fi
if [ "$review_config" = large-custom ]; then
    python3 -I -c 'print("# padding for the read test\n" * 12000)' >> config
fi
host_log_collection_mode() { echo 'direct gce'; }
sudo() { case "$1" in test|cat|grep) command "$@" ;; *) return 1 ;; esac; }
cat() {
    if [ "$review_read" = failed ] && [ -f "$1" ] && [ "$1" != "$OPS_AGENT_CONFIG" ]; then
        touch lost
        return 1
    fi
    command cat "$@"
}
rc=0
ensure_cloud_logging || rc=$?
echo "result $rc $HOST_LOG_COLLECTION"
SCRIPT
            run bash -c 'cd "$1" && bash script.sh "$2" "$3" "$4"' _ "$tmp" "$BIOAF_SCRIPT" "$config" "$read"
            if [ "$config" = comments ] && [ ! -e "$tmp/lost" ]; then
                [[ "$output" == *"result 0 direct"* ]] || { echo "$config $read: $output"; false; }
            else
                [[ "$output" != *"result 0 direct"* ]] || { echo "$config $read: $output"; false; }
            fi
        done
    done
}

# Review rounds 11 and 13, finding 6: a named start's dependencies are checked unless --no-deps is given, and a
# stopped dependency that resumes under its old container id is checked like a new one.
@test "container log verification covers the dependencies a named start brings up" {
    for host in gce ec2; do
        for deps in allowed disabled stopped untouched; do
            tmp="$(mktemp -d)"
            installation=gcp-fixture; [ "$host" = ec2 ] && installation=aws-123456789012-us-west-1
            python3 -I - "$BATS_TEST_DIRNAME/../../installer/host_log_policy.py" "$tmp" "$host" "$installation" <<'PY'
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("policy", sys.argv[1]); policy = importlib.util.module_from_spec(spec)
sys.modules["policy"] = policy; spec.loader.exec_module(policy)
directory, host, installation = sys.argv[2:5]
for service in ("backend", "db"):
    labels = {policy.LABEL_INSTALLATION: installation, policy.LABEL_PROJECT: policy.PROJECT,
              policy.LABEL_SERVICE: service, policy.LABEL_ONEOFF: "False"}
    driver = policy.DRIVERS[host]
    options = policy.log_options(driver) if service == "backend" else {}  # the database's options are wrong
    with open(f"{directory}/{service}.json", "w") as handle:
        json.dump({"Id": service, "Name": "/" + service, "Config": {"Labels": labels},
                   "HostConfig": {"LogConfig": {"Type": driver, "Config": options}}}, handle)
PY
            cat > "$tmp/script.sh" <<'SCRIPT'

source "$1" >/dev/null
review_route="$2"
review_deps="$3"
if [ "$review_deps" = stopped ] || [ "$review_deps" = untouched ]; then touch stopped-db; fi
ensure_cloud_logging() { HOST_LOG_COLLECTION="$review_route"; DC=simulated_compose; }
simulated_compose() {
    echo "$*" >> calls
    case "$1" in
        up) touch backend; if [[ " $* " != *" --no-deps "* ]]; then touch db; fi ;;
        ps)
            if [ -e backend ] && [[ " $* " != *" db "* || " $* " = *" backend "* ]]; then echo backend; fi
            if { [ -e db ] || { [ -e stopped-db ] && [[ " $* " = *" --all "* ]]; }; } \
                && [[ " $* " != *" backend "* || " $* " = *" db "* ]]; then echo db; fi ;;
        *) return 1 ;;
    esac
}
docker() {
    echo "$*" >> calls
    [ "$1" = inspect ] || return 1
    shift
    python3 -I -c 'import json,sys; print(json.dumps([json.load(open(x+".json")) for x in sys.argv[1:]]))' "$@"
}
rc=0
if [ "$review_deps" = disabled ] || [ "$review_deps" = untouched ]; then compose_up -d --no-deps backend || rc=$?
else compose_up -d backend || rc=$?; fi
echo "result $rc"
SCRIPT
            run bash -c 'cd "$1" && bash script.sh "$2" "$3" "$4"' _ "$tmp" "$BIOAF_SCRIPT" "$host $installation" "$deps"
            case "$deps" in
                allowed | stopped) [ -e "$tmp/db" ] && [[ "$output" != *"result 0"* ]] ;;
                *) [ ! -e "$tmp/db" ] && [[ "$output" == *"result 0"* ]] ;;
            esac || { echo "$host $deps: $output"; false; }
        done
    done
}

# Review round 11, finding 4: the CloudWatch agent's second documented Linux location is inspected too, in both
# delivery modes.
@test "an overlapping CloudWatch input under either documented location is refused in both modes" {
    for location in default alternate; do
        tmp="$(mktemp -d)"; ec2_env "$tmp"
        if [ "$location" = default ]; then etc="$tmp/opt/amazon-cloudwatch-agent/etc"; else etc="$tmp/etc/amazon/amazon-cloudwatch-agent"; fi
        mkdir -p "$etc"
        printf '[[inputs.logfile.file_config]]\nfile_path = "/var/lib/docker/containers/*/*.log"\n' > "$etc/amazon-cloudwatch-agent.toml"
        run bash -c "source '$tmp/cloud.sh'; cloudwatch_agent_container_collection" </dev/null
        [ "$output" = overlap ] || { echo "$location: $output"; false; }
        ec2_run "$tmp" FAKE_DELIVERY=direct
        [ "$status" -ne 0 ] || { echo "$location direct: $output"; false; }
        ec2_run "$tmp"
        [ "$status" -ne 0 ] && [ ! -e "$tmp/etc/bioaf-log-collector/fluent-bit.conf" ] || { echo "$location stdout: $output"; false; }
    done
}

# Review round 12, finding 2: the real generate-env keeps every setting it does not manage exactly as written, so a
# refresh never changes the delivery route (or hides an invalid value) and never drops the image pin. Rendered by the
# real Compose file through effective_log_delivery.
@test "an environment refresh keeps the effective log delivery and the image pin" {
    command -v docker >/dev/null && docker compose version >/dev/null 2>&1 || skip "docker compose renders the route"
    for setting in unset direct "  DiReCt  " invalid pinned; do
        tmp="$(mktemp -d)"
        cat > "$tmp/script.sh" <<'SCRIPT'

unset BIOAF_LOG_DELIVERY BIOAF_IMAGE_TAG BIOAF_COMPOSE_FILE BIOAF_ENV_FILE
source "$1" >/dev/null
review_setting="$2"
mkdir -p docker backend/app/platform
cp "$SCRIPT_DIR/install.sh" .
cp "$SCRIPT_DIR/backend/app/platform/keyring_file.py" backend/app/platform/
cp "$SCRIPT_DIR/docker/docker-compose.yml" docker/
ENV_FILE="$PWD/docker/.env"
COMPOSE_FILE="$PWD/docker/docker-compose.yml"
compose_commands
bash ./install.sh generate-env --non-interactive >/dev/null || exit 31
case "$review_setting" in
    unset) ;;
    pinned) echo 'BIOAF_IMAGE_TAG=v2026.12.36' >> "$ENV_FILE" ;;
    *) printf 'BIOAF_LOG_DELIVERY="%s"\n' "$review_setting" >> "$ENV_FILE" ;;
esac
before=$(effective_log_delivery) || exit 32
bash ./install.sh generate-env --non-interactive >/dev/null || exit 33
after=$(effective_log_delivery) || exit 34
echo "$before $after"
SCRIPT
        run bash -c 'cd "$1" && bash script.sh "$2" "$3"' _ "$tmp" "$BIOAF_SCRIPT" "$setting"
        case "$setting" in unset | pinned) expected=stdout ;; invalid) expected=invalid ;; *) expected=direct ;; esac
        [ "$output" = "$expected $expected" ] || { echo "[$setting]: $output"; false; }
        if [ "$setting" = pinned ]; then grep -qx 'BIOAF_IMAGE_TAG=v2026.12.36' "$tmp/docker/.env" || { cat "$tmp/docker/.env"; false; }; fi
    done
}

# Review rounds 12 to 14: the installer is downloaded privately; only the package's comment-only default is set aside,
# never over an earlier saved copy, never when the config changed after inspection or a copy appeared meanwhile; a
# config whose classification fails is never moved.
@test "the Ops Agent install never moves a customized config or touches a same-named file where it runs" {
    for case in package-default custom-arrives unrelated-download config-read-error marker-read-error prior-backup \
        operator-during-backup backup-during-move; do
        tmp="$(mktemp -d)"
        cat > "$tmp/script.sh" <<'SCRIPT'

source "$1" >/dev/null
review_case="$2"
OPS_AGENT_ENGINE="$PWD/missing-engine"
OPS_AGENT_CONFIG="$PWD/config"
: > calls
if [ "$review_case" = unrelated-download ]; then echo existing-file > add-google-cloud-ops-agent-repo.sh; fi
if [ "$review_case" = prior-backup ]; then echo saved-settings > config.package-default; fi
grep() {
    case "$review_case/$1" in
        config-read-error/-qvE|marker-read-error/-qx)
            if [ ! -e read-error ] && [ -f "$3" ] && command grep -q 'local settings' "$3"; then
                touch read-error
                return 2
            fi ;;
    esac
    command grep "$@"
}
curl() {
    echo download >> calls
    if [ "$review_case" = download-failed ] || [ "$review_case" = unrelated-download ]; then return 22; fi
    if [ "$2" = -o ]; then : > "$3"; else : > add-google-cloud-ops-agent-repo.sh; fi
}
sudo() {
    if [ "$*" = "test -e $OPS_AGENT_CONFIG.package-default" ] && [ "$review_case" = operator-during-backup ]; then
        printf '# bioaf-managed: operator\n# local settings\n' > config
        touch takeover
    fi
    if [ "$*" = "test ! -e $OPS_AGENT_CONFIG.package-default" ] && [ "$review_case" = backup-during-move ]; then
        command "$@" || return 1
        echo saved-settings > config.package-default
        touch takeover
        return 0
    fi
    case "$1" in
        bash)
            echo installer >> calls
            if [ "$review_case" = download-failed ]; then return 1; fi
            if [ "$review_case" = operator-arrives ] || [ "$review_case" = marker-read-error ]; then
                printf '# bioaf-managed: operator\n# local settings\n' > config
            elif [ "$review_case" = custom-arrives ] || [ "$review_case" = config-read-error ]; then
                printf '# local settings\nlogging:\n  receivers:\n    localonly: {type: files, include_paths: [/var/log/team.log]}\n' > config
            else
                echo '# simulated package default' > config
            fi
            if [ "$review_case" = install-failed ]; then return 1; fi
            return 0 ;;
        test|cat|mkdir|chmod|cp|mv|rm|tee|touch|head|grep) command "$@" ;;
        *) return 1 ;;
    esac
}
ops_agent_validate() { echo validation >> calls; [ "$review_case" != download-failed ]; }
ops_agent_activate() { echo activation >> calls; }
ops_agent_healthy() { return 0; }
rc=0
_reconcile_gce_collection gcp-project-a "$PWD/detail" || rc=$?
echo "result $rc"
SCRIPT
        run bash -c 'cd "$1" && bash script.sh "$2" "$3"' _ "$tmp" "$BIOAF_SCRIPT" "$case"
        case "$case" in
            package-default) [[ "$output" == *"result 0"* ]] && grep -q 'ops-agent-config/v3' "$tmp/config" ;;
            custom-arrives | config-read-error | marker-read-error | operator-during-backup)
                grep -q 'local settings' "$tmp/config" && ! grep -qx activation "$tmp/calls" && [ ! -e "$tmp/config.package-default" ] ;;
            unrelated-download) [ "$(cat "$tmp/add-google-cloud-ops-agent-repo.sh")" = existing-file ] ;;
            prior-backup | backup-during-move) [ "$(cat "$tmp/config.package-default")" = saved-settings ] ;;
        esac || { echo "$case: $output"; cat "$tmp/calls"; false; }
    done
}

# Review round 12, finding 5: ./bioaf start brings services up in order; each start checks what it created,
# recreated or named, so an older backend waiting for its own turn does not stop the database's start.
@test "an ordered start finishes upgrading containers that still have the previous logging" {
    for cloud in gce ec2; do
        for state in current mixed; do
            tmp="$(mktemp -d)"
            installation=gcp-fixture; [ "$cloud" = ec2 ] && installation=aws-123456789012-us-west-1
            python3 -I - "$BATS_TEST_DIRNAME/../../installer/host_log_policy.py" "$tmp" "$cloud" "$installation" <<'PY'
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("policy", sys.argv[1]); policy = importlib.util.module_from_spec(spec)
sys.modules["policy"] = policy; spec.loader.exec_module(policy)
directory, cloud, installation = sys.argv[2:5]
driver = policy.DRIVERS[cloud]
for service in ("db", "backend", "notebook-gateway", "frontend", "nginx"):
    labels = {policy.LABEL_INSTALLATION: installation, policy.LABEL_PROJECT: policy.PROJECT,
              policy.LABEL_SERVICE: service, policy.LABEL_ONEOFF: "False"}
    with open(f"{directory}/{service}.json", "w") as handle:
        json.dump({"Id": service, "Name": "/" + service, "Config": {"Labels": labels},
                   "HostConfig": {"LogConfig": {"Type": driver, "Config": policy.log_options(driver)}}}, handle)
with open(f"{directory}/old.json", "w") as handle:
    json.dump({"Id": "old", "Name": "/backend", "Config": {"Labels": {}},
               "HostConfig": {"LogConfig": {"Type": "json-file", "Config": {}}}}, handle)
PY
            cat > "$tmp/script.sh" <<'SCRIPT'

source "$1" >/dev/null
review_route="$2"
if [ "$3" = mixed ]; then echo old > backend; else echo backend > backend; fi
ENV_FILE="$PWD/.env"
echo BIOAF_IMAGE_TAG=v2.0.0 > "$ENV_FILE"
host_python_require() { return 0; }
lifecycle_lock() { return 0; }
refuse_during_key_recovery() { return 0; }
refuse_during_host_maintenance() { return 0; }
release_unknown_marker() { echo "$PWD/no-marker"; }
ensure_cloud_logging() { HOST_LOG_COLLECTION="$review_route"; DC=simulated_compose; }
ensure_backups_dir() { return 0; }
ensure_update_gate_dir() { return 0; }
ensure_host_maintenance() { return 0; }
ensure_update_agent() { return 0; }
wait_for_db() { return 0; }
prepare_backend_init() { return 0; }
sleep() { return 0; }
deploy_finish() { return 0; }
reopen_work_node_launches() { return 0; }
cmd_ssh_recovery_diagnostics() { return 0; }
cmd_status() { return 0; }
simulated_compose() {
    local s selected=false
    echo "$*" >> calls
    case "$1" in
        unpause) return 0 ;;
        up) for s in db backend notebook-gateway frontend nginx; do
                if [[ " $* " = *" $s "* ]]; then echo "$s" > "$s"; fi
            done ;;
        ps)
            for s in db backend notebook-gateway frontend nginx; do
                if [[ " $* " = *" $s "* ]]; then selected=true; fi
            done
            for s in db backend notebook-gateway frontend nginx; do
                if [ -f "$s" ] && { [ "$selected" = false ] || [[ " $* " = *" $s "* ]]; }; then cat "$s"; fi
            done ;;
        *) return 1 ;;
    esac
}
docker() {
    echo "$*" >> calls
    [ "$1" = inspect ] || return 1
    shift
    python3 -I -c 'import json,sys; print(json.dumps([json.load(open(x+".json")) for x in sys.argv[1:]]))' "$@"
}
set +e
( set -e; cmd_start )
echo "result $?"
SCRIPT
            run bash -c 'cd "$1" && bash script.sh "$2" "$3" "$4"' _ "$tmp" "$BIOAF_SCRIPT" "$cloud $installation" "$state"
            [[ "$output" == *"result 0"* ]] && [ "$(cat "$tmp/backend")" = backend ] || { echo "$cloud $state: $output"; cat "$tmp/calls"; false; }
            grep -qE '^inspect( .*)? backend( |$)' "$tmp/calls" || { cat "$tmp/calls"; false; }
        done
    done
}

# Review round 12, finding 6: recovery steps go through ./bioaf (compose_up), never plain docker compose, which
# would start the services without the managed logging driver and installation label.
@test "migration and recovery guidance recreate services through bioaf, with managed log collection" {
    run bash -c "source '$BIOAF_SCRIPT' >/dev/null; check_backend_settings() { return 78; }; cmd_migrate" </dev/null
    [[ "$output" == *"./bioaf recreate backend"* ]] && [[ "$output" != *"docker compose -f docker/docker-compose.yml"* ]] || { echo "$output"; false; }
    ! grep -qE 'docker compose -f docker/docker-compose\.yml[^`]* up( |$)' "$BATS_TEST_DIRNAME/../../docs/deployment-guide.md"
    # recreate takes the lifecycle lock, resolves the route and starts only what it names through compose_up.
    tmp="$(mktemp -d)"
    cat > "$tmp/script.sh" <<'SCRIPT'
source "$1" >/dev/null
# Owner-approved change (review round 18): the pin and markers live in this test's own directory.
SCRIPT_DIR="$PWD"; ENV_FILE="$PWD/.env"; get_running_version() { echo 1.0.0; }
host_python_require() { return 0; }
lifecycle_lock() { echo lock >> calls; }
refuse_during_key_recovery() { return 0; }
refuse_during_host_maintenance() { return 0; }
ensure_cloud_logging() { echo route >> calls; HOST_LOG_COLLECTION=none; }
compose_up() { echo "compose_up $*" >> calls; }
( cmd_recreate frontend-typo ) && echo accepted-typo
cmd_recreate backend
SCRIPT
    run bash -c 'cd "$1" && bash script.sh "$2"' _ "$tmp" "$BIOAF_SCRIPT"
    [[ "$output" != *accepted-typo* ]] || { echo "$output"; false; }
    [ "$(cat "$tmp/calls")" = "$(printf 'lock
route
compose_up -d --no-deps --force-recreate backend')" ] || { cat "$tmp/calls"; false; }
}

# Review round 12, finding 1: one host log decision for the whole update, child processes included. The real
# install.sh hook starts keyring preparation in another ./bioaf; it adopts the updater's decision instead of looking
# the host up and reconciling again, even when the simulated identity would answer differently the second time.
@test "an update and its keyring hook reconcile host log collection once, for one installation" {
    for cloud in gce ec2; do
        for change in stable different; do
            tmp="$(mktemp -d)"
            mkdir -p "$tmp/scripts" "$tmp/installer" "$tmp/docker" "$tmp/update-status"
            root="$BATS_TEST_DIRNAME/../.."
            cp "$root/install.sh" "$tmp/"; cp "$root/scripts/update_host_io.py" "$tmp/scripts/"; cp "$root/installer/host_prereqs.sh" "$tmp/installer/"
            awk '/^# Allow this script to be sourced by tests without triggering the dispatch\./ { print "source \"$SCRIPT_DIR/fixture.sh\"" } { print }' "$root/bioaf" > "$tmp/bioaf"
            grep -q 'source "$SCRIPT_DIR/fixture.sh"' "$tmp/bioaf"
            cat > "$tmp/fixture.sh" <<'FIXTURE'

git() { return 0; }
curl() { return 1; }
sudo() { return 1; }
docker() { return 1; }
get_running_version() { echo 1.0.0; }
deploy_begin() { return 0; }
deploy_operation_start() { return 1; }
refuse_during_host_maintenance() { return 0; }
reopen_work_node_launches() { return 0; }
verify_release_images() { return 0; }
deploy_retention_before_staging() { return 0; }
backup_database() { return 0; }
ensure_update_agent() { return 0; }
ensure_host_maintenance() { return 0; }
has_backend_init() { return 0; }
ensure_host_dirs() { return 0; }
wait_for_db() { return 0; }
# Owner-approved change (review round 16, finding 2): the one Compose reading (compose_facts) answers for delivery,
# project and the backend image's tag.
compose_facts() { echo "stdout docker ${BIOAF_IMAGE_TAG:-v1.0.0} -"; }
log_policy_binding() { echo 'docker driver label'; }
cloudwatch_agent_container_collection() { echo none; }
cloud_identity_host() {
    if [ -e first_lookup ]; then echo "$REVIEW_CLOUD $REVIEW_SECOND"
    else touch first_lookup; echo "$REVIEW_CLOUD $REVIEW_FIRST"; fi
}
_reconcile_gce_collection() { echo "collector $1" >> calls; }
_reconcile_ec2_collection() { echo "collector $1" >> calls; }
compose_commands() { DC=sim_compose; DC_PULL=sim_pull; }
sim_compose() {
    case "$1" in
        ps) echo preserved ;;
        up) echo "db $BIOAF_LOG_INSTALLATION" >> calls ;;
        run) echo prepare >> calls ;;
        *) return 1 ;;
    esac
}
sim_pull() { echo pull >> calls; return 1; }
compose_commands
FIXTURE
            if [ "$cloud" = gce ]; then first=gcp-project-a; second=gcp-project-b; else first=aws-123456789012-us-west-1; second=aws-234567890123-us-west-1; fi
            [ "$change" = different ] || second="$first"
            run env REVIEW_CLOUD="$cloud" REVIEW_FIRST="$first" REVIEW_SECOND="$second" bash -c 'cd "$1" && bash ./bioaf update 2.0.0 --yes' _ "$tmp"
            [ "$status" -ne 0 ] || { echo "$cloud $change: $output"; false; }
            [ "$(cat "$tmp/calls")" = "$(printf 'collector %s\ndb %s\nprepare\npull' "$first" "$first")" ] || { echo "$cloud $change"; cat "$tmp/calls"; false; }
        done
    done
}

# Review round 16, findings 1 and 6: the pin writer reads docker/.env once, into memory, publishes only while the file
# still holds what it read, decides by what the file then holds, and leaves no copy of its settings behind, even when
# interrupted. Faults are injected at the commands the writer actually runs, and each case checks that its fault fired.
@test "the image pin writer keeps the whole environment file through failures, edits and interruption" {
    # Owner-approved change (review rounds 17 and 18, findings 3 to 5): the file is moved aside and the new one linked
    # into place, never renamed over anything. An edit before the move (edit), an editor's replacement at the move
    # (late-edit), a file written while the path is free (newer), a staged file changed as it lands (late-stage) and
    # an in-place change of the moved-aside file (double-edit) each leave every version either in place or kept, and
    # a failed publication that leaves another pin in place marks the release unknown.
    for fault in none read edit edit-noop stage lost-reply failed-rename interrupted readonly duplicate late-edit late-stage newer double-edit; do
        tmp="$(mktemp -d)"
        pin=v1.0.0; [ "$fault" = edit-noop ] && pin=v2.0.0
        original="$(printf 'BIOAF_IMAGE_TAG=%s\nBIOAF_ENCRYPTION_KEYS=fixture-key\nOTHER=keep\n' "$pin")"$'\n'
        [ "$fault" = duplicate ] && original="$(printf 'BIOAF_IMAGE_TAG="v1.0.0" # old\nBIOAF_ENCRYPTION_KEYS=fixture-key\nBIOAF_IMAGE_TAG=v1.0.0\nOTHER=keep')"
        printf '%s' "$original" > "$tmp/env"; chmod 600 "$tmp/env"
        [ "$fault" = readonly ] && chmod 400 "$tmp/env"
        mkdir "$tmp/temp"
        cat > "$tmp/script.sh" <<'SCRIPT'

source "$1" >/dev/null
review_fault="$2"
SCRIPT_DIR="$PWD"; mkdir -p update-gate
ENV_FILE="$PWD/env"
export TMPDIR="$PWD/temp"
unset BIOAF_IMAGE_TAG HOST_LOG_VERIFIED
cat() {
    if [ "$1" = "$ENV_FILE" ]; then
        # Counted in a file: the last look before the rename runs in a subshell.
        reads=$(( $(command cat reads 2>/dev/null || echo 0) + 1 )); echo "$reads" > reads
        case "$review_fault:$reads" in
            read:1) touch injected; return 2 ;;
            # The confirmation of an unchanged pin (edit-noop).
            edit-noop:2) touch injected; sed 's/v2.0.0/v3.0.0/' "$ENV_FILE" > concurrent; command mv concurrent "$ENV_FILE" ;;
        esac
    fi
    case "$review_fault:$1" in
        stage:"$ENV_FILE".publish.*) touch injected; printf 'partial'; return 0 ;;
        # The moved-aside file is read: an editor writes a new file to the free path (newer).
        newer:"$ENV_FILE".held.*) if [ ! -e injected ]; then touch injected; echo EDITOR=1 > "$ENV_FILE"; fi ;;
    esac
    command cat "$@"
}
_pin_candidate_reads_as_checked() { :; }
eval "$(declare -f _pin_candidate_reads_as | sed '1s/_pin_candidate_reads_as/_pin_candidate_reads_as_checked/')"
_pin_candidate_reads_as() {
    _pin_candidate_reads_as_checked "$@" || return
    # After the staged file is checked and before the move: an in-place edit (edit).
    if [ "$review_fault" = edit ]; then touch injected; echo OTHER_SETTING=added >> "$ENV_FILE"; fi
}
mv() {
    case "$review_fault" in
        # The move-aside: the move itself fails, reports failure after moving, is interrupted, or meets an editor's
        # replacement made an instant earlier.
        lost-reply) touch injected; command mv "$@"; return 1 ;;
        failed-rename) touch injected; return 1 ;;
        interrupted) touch injected; kill -TERM "$BASHPID"; return 143 ;;
        late-edit)
            if [ ! -e injected ]; then
                touch injected; { command cat "$ENV_FILE"; echo OTHER_SETTING=added; } > editor; command mv editor "$ENV_FILE"
            fi ;;
    esac
    command mv "$@"
}
ln() {
    case "$review_fault" in
        # The staged file changes as it is linked into place.
        late-stage) if [ ! -e injected ]; then touch injected; echo OTHER_SETTING=added >> "$1"; fi ;;
        # The moved-aside file is changed in place after the new one is in place.
        double-edit) if [ ! -e injected ] && [[ $1 == "$ENV_FILE".publish.* ]]; then touch injected; command ln "$@" || return; echo OTHER_SETTING=added >> "${ENV_FILE}".held.*; return 0; fi ;;
    esac
    command ln "$@"
}
set +e
( set -e; rc=0; pin_image_tag v2.0.0 || rc=$?; echo "result $rc $(printenv BIOAF_IMAGE_TAG || echo unset)" )
echo "exit $?"
SCRIPT
        run bash -c 'cd "$1" && bash script.sh "$2" "$3"' _ "$tmp" "$BIOAF_SCRIPT" "$fault"
        current="$(cat "$tmp/env"; printf x)"; current="${current%x}"
        retained="$(grep -rl fixture-key "$tmp/temp" 2>/dev/null; find "$tmp" -maxdepth 1 -name 'env.*' ! -name "env.held.*" 2>/dev/null)"
        held="$(find "$tmp" -maxdepth 1 -name 'env.held.*')"
        unknown=no; [ -e "$tmp/update-gate/release-unknown" ] && unknown=yes
        case "$fault" in
            late-stage | newer)
                # Neither version is lost: the previous file is kept beside the one in place.
                [ -n "$held" ] && [ "$(cat "$held"; printf x)" = "${original}x" ] || { echo "$fault: held=[$held]"; false; } ;;
            double-edit)
                [ -n "$held" ] && [ "$(cat "$held"; printf x)" = "${original}OTHER_SETTING=added"$'\n'x ] || { echo "$fault: held=[$held]"; false; } ;;
            *) [ -z "$held" ] || { echo "$fault: a held copy was left: $held"; false; } ;;
        esac
        # A failed publication marks the release unknown exactly when another pin is left in place.
        case "$fault" in late-stage | double-edit | newer) want=yes ;; *) want=no ;; esac
        [ "$unknown" = "$want" ] || { echo "$fault: release-unknown=$unknown"; false; }
        case "$fault" in none | readonly | duplicate | edit-noop) ;; *) [ -e "$tmp/injected" ] || { echo "$fault: the fault did not fire"; false; } ;; esac
        case "$fault" in
            none | lost-reply | duplicate) [ "$(stat -f %Lp "$tmp/env" 2>/dev/null || stat -c %a "$tmp/env")" = 600 ] || { echo "$fault: mode"; false; } ;;
        esac
        case "$fault" in
            none | lost-reply)
                [ "$current" = "$(printf 'BIOAF_IMAGE_TAG=v2.0.0\nBIOAF_ENCRYPTION_KEYS=fixture-key\nOTHER=keep\n')"$'\n' ] \
                    && [[ "$output" == *"result 0 v2.0.0"* ]] ;;
            duplicate)
                [ "$current" = "$(printf 'BIOAF_IMAGE_TAG=v2.0.0\nBIOAF_ENCRYPTION_KEYS=fixture-key\nOTHER=keep')" ] \
                    && [[ "$output" == *"result 0 v2.0.0"* ]] ;;
            interrupted) [ "$current" = "$original" ] && [[ "$output" == *"exit 143"* ]] ;;
            edit | late-edit) [ "$current" = "${original}OTHER_SETTING=added"$'\n' ] && [[ "$output" == *"result 1 unset"* ]] ;;
            newer) [ "$current" = EDITOR=1$'\n' ] && [[ "$output" == *"result 1 unset"* && "$output" == *"is kept as"* ]] ;;
            late-stage)
                [ "$current" = "$(printf 'BIOAF_IMAGE_TAG=v2.0.0\nBIOAF_ENCRYPTION_KEYS=fixture-key\nOTHER=keep\nOTHER_SETTING=added')"$'\n' ] \
                    && [[ "$output" == *"result 1 unset"* && "$output" == *"is kept as"* ]] ;;
            double-edit)
                [ "$current" = "$(printf 'BIOAF_IMAGE_TAG=v2.0.0\nBIOAF_ENCRYPTION_KEYS=fixture-key\nOTHER=keep')"$'\n' ] \
                    && [[ "$output" == *"result 1 unset"* && "$output" == *"is kept as"* ]] ;;
            edit-noop) [ "$current" = "${original//v2.0.0/v3.0.0}" ] && [[ "$output" == *"result 1 unset"* ]] && [ -e "$tmp/injected" ] ;;
            *) [ "$current" = "$original" ] && [[ "$output" == *"result 1 unset"* ]] ;;
        esac || { echo "$fault: $output"; printf '%s' "$current"; false; }
        [ -z "$retained" ] || { echo "$fault: a copy was left: $retained"; false; }
        chmod 600 "$tmp/env"
    done
}

# Review rounds 16 to 18, findings 3 to 5 (owner-approved change, round 18): Compose is the one authority for the pin.
# For every form, the reader reports what a clean Compose render of docker-compose.yml runs ("latest" reads as no
# pin), and an unreadable file as unreadable. The writer either publishes a file that a clean render reads with the
# new tag and every other setting unchanged, or refuses and leaves the file byte for byte as it was. Both are judged
# by Compose commands independent of bioAF's own reading.
@test "the pin is what Compose reads, and the writer changes only the pin or nothing" {
    command -v docker >/dev/null && docker compose version >/dev/null 2>&1 || skip "docker compose reads the pin"
    tmp="$(mktemp -d)"; mkdir -p "$tmp/update-gate"
    cp "$BATS_TEST_DIRNAME/../../docker/docker-compose.yml" "$tmp/compose.yml"
    clean() {  # clean <env file> <config arguments...>: Compose in an isolated environment
        local file="$1"; shift
        (cd "$tmp" && /usr/bin/env -i PATH="$PATH" HOME="$HOME" DOCKER_CONFIG="${DOCKER_CONFIG:-$HOME/.docker}" \
            docker compose -p pincheck -f compose.yml --env-file "$file" config "$@" 2>/dev/null)
    }
    clean_pin() {
        local image
        image=$(clean "$1" --format json | python3 -c 'import json, sys; print(json.load(sys.stdin)["services"]["backend"]["image"].rsplit(":", 1)[1])') \
            || { echo unreadable; return; }
        if [ "$image" = latest ]; then echo missing; else echo "set $image"; fi
    }
    others() { clean "$1" --environment | grep -v -e '^BIOAF_IMAGE_TAG=' -e '^DOCKER_CLI_'; }
    while IFS='|' read -r content writer; do
        printf "$content" > "$tmp/env"; chmod 600 "$tmp/env"
        printf "$content" > "$tmp/original"
        expected="$(clean_pin "$tmp/original")"
        run bash -c "source '$BIOAF_SCRIPT' >/dev/null; ENV_FILE='$tmp/env'; deploy_read_pin; echo \"\$DEPLOY_PIN_STATE\${DEPLOY_PIN:+ \$DEPLOY_PIN}\""
        [ "$output" = "$expected" ] || { [ "$output" = ambiguous ] && ! [[ "${expected#set }" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]*$ ]]; } \
            || { echo "read $content: $output, Compose: $expected"; false; }
        run bash -c "source '$BIOAF_SCRIPT' >/dev/null; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/env'; unset HOST_LOG_VERIFIED; pin_image_tag v2.0.0"
        if [ "$status" -eq 0 ]; then
            [ "$writer" != refuse ] && [ "$(clean_pin "$tmp/env")" = "set v2.0.0" ] && [ "$(others "$tmp/env")" = "$(others "$tmp/original")" ] \
                || { echo "write $content: published $(clean_pin "$tmp/env")"; cat "$tmp/env"; false; }
        else
            [ "$writer" != publish ] && cmp -s "$tmp/env" "$tmp/original" \
                || { echo "write $content: refused: $output"; cat "$tmp/env"; false; }
        fi
        [ ! -e "$tmp/update-gate/release-unknown" ] || { echo "write $content: release marked unknown"; false; }
    done <<'CASES'
BIOAF_IMAGE_TAG=v1\nK=x\n|publish
BIOAF_IMAGE_TAG="v1"\n|publish
BIOAF_IMAGE_TAG='v1' # pinned\n|publish
BIOAF_IMAGE_TAG=v1 # installed release\n|publish
export BIOAF_IMAGE_TAG=v1\n|publish
BIOAF_IMAGE_TAG=v1\nBIOAF_IMAGE_TAG=v1\n|publish
BIOAF_IMAGE_TAG=v1\nBIOAF_IMAGE_TAG=v2\n|publish
BIOAF_IMAGE_TAG=v1\nBIOAF_IMAGE_TAG=\n|publish
BIOAF_IMAGE_TAG=v1\nBIOAF_IMAGE_TAG=""\n|publish
BIOAF_IMAGE_TAG=\n|publish
K=x\n|publish
\xef\xbb\xbfBIOAF_IMAGE_TAG=v1\nA=1\n|publish
BIOAF_IMAGE_TAG: v1\nA=1\n|publish
HY-PHEN=x\nBIOAF_IMAGE_TAG=v1\n|publish
BIOAF_IMAGE_TAG=${OTHER}\n|either
BIOAF_IMAGE_TAG=v1#x\n|either
NOTES='first\nBIOAF_IMAGE_TAG=v9\nlast'\n|either
NOTES='first\nBIOAF_IMAGE_TAG=v1\nlast'\nBIOAF_IMAGE_TAG=v1\n|either
NOTES='it\\'s\nBIOAF_IMAGE_TAG=v1.2.3\nend'\nBIOAF_IMAGE_TAG=v1.2.3\n|either
NOTES="a \\" quote\nBIOAF_IMAGE_TAG=v9\nend"\nBIOAF_IMAGE_TAG=v1\n|either
NOTES='never closed\nBIOAF_IMAGE_TAG=v1\n|refuse
CASES
    run bash -c "source '$BIOAF_SCRIPT' >/dev/null; ENV_FILE='$tmp/absent'; deploy_read_pin; echo \"\$DEPLOY_PIN_STATE\""
    [ "$output" = missing ]
}

# Review round 18, finding 3: a publication that fails and leaves another pin in place keeps the release unresolved,
# so a separate later command does not run that unverified candidate; after a clean publication it does.
@test "a later command never runs a pin whose publication failed, and runs a cleanly published one" {
    for fault in clean late-stage; do
        tmp="$(mktemp -d)"; mkdir -p "$tmp/update-gate"
        printf 'BIOAF_IMAGE_TAG=v1.2.3\nSETTING=keep\n' > "$tmp/env"
        cat > "$tmp/script.sh" <<'SCRIPT'

source "$1" >/dev/null
SCRIPT_DIR="$PWD"
ENV_FILE="$PWD/env"
unset BIOAF_IMAGE_TAG HOST_LOG_VERIFIED LIFECYCLE_PIN LIFECYCLE_PROJECT
review_ln="$2"
(
    # The staged file changes as it is linked into place.
    ln() {
        if [ "$review_ln" = ln-fault ] && [ ! -e injected ] && [[ $1 == "$ENV_FILE".publish.* ]]; then
            echo SETTING2=new >> "$1"; touch injected
        fi
        command ln "$@"
    }
    rc=0; pin_image_tag v2.0.0 || rc=$?
    echo "$rc" > outcome
)
host_python_require() { return 0; }
lifecycle_lock() { return 0; }
refuse_during_host_maintenance() { return 0; }
refuse_during_key_recovery() { return 0; }
ensure_cloud_logging() { HOST_LOG_COLLECTION=none; }
get_running_version() { echo 1.2.3; }
compose_up() { echo "${BIOAF_IMAGE_TAG:-none}" > next; }
set +e
( set -e; unset BIOAF_IMAGE_TAG; cmd_recreate backend )
echo "result $?"
SCRIPT
        mode=clean; [ "$fault" = late-stage ] && mode=ln-fault
        run bash -c 'cd "$1" && bash script.sh "$2" "$3"' _ "$tmp" "$BIOAF_SCRIPT" "$mode"
        case "$fault" in
            clean) [ "$(cat "$tmp/outcome")" = 0 ] && [ "$(cat "$tmp/next")" = v2.0.0 ] && [[ "$output" == *"result 0"* ]] ;;
            late-stage)
                [ -e "$tmp/injected" ] && [ "$(cat "$tmp/outcome")" = 1 ] && [ -e "$tmp/update-gate/release-unknown" ] \
                    && [ ! -e "$tmp/next" ] && [[ "$output" != *"result 0"* ]] ;;
        esac || { echo "$fault: $output"; cat "$tmp/env"; ls "$tmp"; false; }
    done
}

# Review round 16, finding 5: each stale-gate recovery attempt records what actually happened. A pin that cannot be
# written back marks the release unknown; the same frozen backend is still resumed (on this attempt or the next, never
# replaced), launches stay paused, and no message recommends starting bioAF while the release is unknown.
@test "stale-gate recovery records the actual outcome across two polls" {
    for fault in healthy pin-only resume-only both pin-and-not-ready; do
        tmp="$(mktemp -d)"
        cat > "$tmp/script.sh" <<'SCRIPT'

source "$1" >/dev/null
SCRIPT_DIR="$PWD"
ENV_FILE="$PWD/.env"
review_fault="$2"
mkdir update-status update-gate
echo '{"status":"in_progress","from_version":"1.0.0","to_version":"2.0.0","step":"restart"}' > update-status/current.json
echo 'BIOAF_IMAGE_TAG=v2.0.0' > "$ENV_FILE"
touch update-gate/work-node-launch.closed
deploy_lock() { return 0; }
host_maintenance_state() { echo none; }
BIOAF_STALE_GATE_RETRY_SECONDS=0
wait_for_backend_ready() {
    if [ "$review_fault" = pin-and-not-ready ] && [ "$poll" = first ]; then return 1; fi
    [ -f resumed ]
}
write_update_status() { echo "$*" >> status; }
mv() {
    if [ "$poll" = first ] && [[ "$review_fault" == pin-* || "$review_fault" == both ]]; then return 1; fi
    command mv "$@"
}
# Owner-approved change (review round 18, finding 2): the backend is one row (container, state, image) in a
# rendered project.
compose_facts() { echo "stdout docker v2.0.0 -"; }
sim_compose() {
    case "$*" in
        *"{{.ID}} {{.State}} {{.Image}}"*)
            if [ -f resumed ]; then echo "0123456789ab running ghcr.io/example/bioaf-backend:v1.0.0"
            else echo "0123456789ab paused ghcr.io/example/bioaf-backend:v1.0.0"; fi ;;
        "unpause backend")
            echo "$poll" >> attempts
            if [ "$poll" = first ] && [[ "$review_fault" == resume-only || "$review_fault" == both ]]; then return 1; fi
            touch resumed ;;
        *) echo "unexpected $*" >> attempts; return 1 ;;
    esac
}
DC=sim_compose
set +e
for poll in first second; do
    ( set -e; cmd_release_stale_update_gate )
    echo "$poll result $?"
    if [ -e status ]; then cp status "$poll"; fi
done
SCRIPT
        run bash -c 'cd "$1" && bash script.sh "$2" "$3"' _ "$tmp" "$BIOAF_SCRIPT" "$fault"
        first="$(cat "$tmp/first" 2>/dev/null)"
        closed=no; [ -e "$tmp/update-gate/work-node-launch.closed" ] && closed=yes
        unknown=no; [ -e "$tmp/update-gate/release-unknown" ] && unknown=yes
        resumed=no; [ -e "$tmp/resumed" ] && resumed=yes
        ! grep -q '^unexpected' "$tmp/attempts" || { echo "$fault: $(cat "$tmp/attempts")"; false; }
        [ -n "$first" ] || { echo "$fault: the first attempt recorded nothing: $output"; false; }
        case "$fault" in
            healthy) [ "$resumed $closed $unknown" = "yes no no" ] && grep -q 'BIOAF_IMAGE_TAG=v1.0.0' "$tmp/.env" ;;
            pin-only) [ "$resumed $closed $unknown" = "yes yes yes" ] && [[ "$first" == *"Contact support"* ]] ;;
            both | pin-and-not-ready)
                [ "$resumed $closed $unknown" = "yes yes yes" ] && [[ "$first" != *"running again"* && "$first" != *"./bioaf start"* ]] ;;
            resume-only)
                [ "$resumed $closed $unknown" = "yes no no" ] && [[ "$first" != *"running again"* ]] \
                    && [ "$(cat "$tmp/attempts")" = "$(printf 'first\nsecond')" ] ;;
        esac || { echo "$fault: resumed=$resumed closed=$closed unknown=$unknown first=$first"; cat "$tmp/status"; false; }
    done
}

# Review round 18, finding 2: recovery acts only in a project it rendered, on exactly one observed backend (its
# container, state and image read together). A failed render, no project, or two containers (whatever their states)
# change no pin, service or admission; one paused, running or stopped backend is recovered.
@test "recovery needs a rendered project and exactly one backend" {
    for condition in single-paused single-running single-stopped distinct both-paused both-running both-stopped no-project-paused no-project-running no-project-stopped render-failed-paused render-failed-running render-failed-stopped; do
        tmp="$(mktemp -d)"
        cat > "$tmp/script.sh" <<'SCRIPT'

source "$1" >/dev/null
condition="$2"
SCRIPT_DIR="$PWD"
ENV_FILE="$PWD/.env"
mkdir update-status update-gate
echo '{"status":"in_progress","from_version":"1.0.0","to_version":"2.0.0","step":"restart"}' > update-status/current.json
echo 'BIOAF_IMAGE_TAG=v2.0.0' > "$ENV_FILE"
touch update-gate/work-node-launch.closed calls
deploy_lock() { return 0; }
host_maintenance_state() { echo none; }
wait_for_backend_ready() { echo ready >> calls; return 0; }
write_update_status() { echo "$*" > status; }
compose_up() { echo up >> calls; }
compose_facts() {
    case "$condition" in
        render-failed-*) return 1 ;;
        no-project-*) echo "direct - v2.0.0 -" ;;
        *) echo "direct test_project v2.0.0 -" ;;
    esac
}
row() { echo "$1 $2 example/backend:$3"; }
sim_compose() {
    case "$*" in
        *"{{.ID}} {{.State}} {{.Image}}"*)
            case "$condition" in
                distinct) row 0123456789ab running v1.0.0; row 123456789abc paused v2.0.0 ;;
                both-*) state="${condition#both-}"; [ "$state" != stopped ] || state=exited
                    row 0123456789ab "$state" v1.0.0; row 123456789abc "$state" v2.0.0 ;;
                *-running) row 0123456789ab running v1.0.0 ;;
                *-stopped) row 0123456789ab exited v1.0.0 ;;
                *-paused) row 0123456789ab paused v1.0.0 ;;
            esac ;;
        "unpause backend") echo resume >> calls ;;
        *) return 1 ;;
    esac
}
DC=sim_compose
set +e
( set -e; cmd_release_stale_update_gate )
echo "result $?"
SCRIPT
        run bash -c 'cd "$1" && bash script.sh "$2" "$3"' _ "$tmp" "$BIOAF_SCRIPT" "$condition"
        calls="$(cat "$tmp/calls")"; status="$(cat "$tmp/status" 2>/dev/null)"; pin="$(cat "$tmp/.env")"
        closed=no; [ -e "$tmp/update-gate/work-node-launch.closed" ] && closed=yes
        case "$condition" in
            single-paused) [ "$calls" = "$(printf 'resume\nready')" ] && [ "$closed" = no ] && [ -n "$status" ] ;;
            single-running) [ "$calls" = ready ] && [ "$closed" = no ] && [ -n "$status" ] ;;
            single-stopped) [ "$calls" = "$(printf 'up\nready')" ] && [ "$closed" = no ] && [ -n "$status" ] ;;
            *) [ -z "$calls" ] && [ "$closed" = yes ] && [ -n "$status" ] && [ "$pin" = BIOAF_IMAGE_TAG=v2.0.0 ] ;;
        esac || { echo "$condition: calls=[$calls] closed=$closed pin=$pin status=$status"; false; }
    done
}

# Review round 17, findings 2 and 3: recovery acts only on what it observed. A failed or ambiguous state query replaces
# nothing and keeps launches paused; a stopped backend is started only when the release is known, and the start's own
# result is reported; a refusal that cannot be made durable leaves the frozen backend frozen, so a later poll (a new
# process) cannot reopen launches on a release that disagrees with the pin.
@test "recovery acts only on an observed backend and keeps a refusal durable" {
    for fault in known-running known-paused known-stopped known-start-failed unknown-stopped unknown-running ps-failed ps-failed-ready failed-marker pin-failed read-error-tag; do
        tmp="$(mktemp -d)"
        cat > "$tmp/script.sh" <<'SCRIPT'

source "$1" >/dev/null
SCRIPT_DIR="$PWD"
ENV_FILE="$PWD/.env"
review_fault="$2"
mkdir update-status update-gate
echo '{"status":"in_progress","from_version":"1.0.0","to_version":"2.0.0","step":"restart"}' > update-status/current.json
echo 'BIOAF_IMAGE_TAG=v2.0.0' > "$ENV_FILE"
touch update-gate/work-node-launch.closed calls
case "$review_fault" in
    unknown-*) touch update-gate/release-unknown ;;
    failed-marker|pin-failed) chmod 400 "$ENV_FILE" ;;
esac
deploy_lock() { return 0; }
host_maintenance_state() { echo none; }
BIOAF_STALE_GATE_RETRY_SECONDS=0
wait_for_backend_ready() { [ -f resumed ] || [[ "$review_fault" == *-running || "$review_fault" == ps-failed-ready ]]; }
write_update_status() { echo "$poll $*" >> status; }
compose_up() {
    echo "$poll up $*" >> calls
    if [ "$review_fault" = known-start-failed ]; then return 1; fi
    if [ "$review_fault" = known-stopped ]; then touch resumed; fi
}
# Owner-approved change (review round 18, finding 2): the backend is one row (container, state, image) in a rendered
# project; an image that cannot be read as a release is "read-error-tag".
compose_facts() { echo "stdout docker v2.0.0 -"; }
sim_compose() {
    case "$*" in
        *"{{.ID}} {{.State}} {{.Image}}"*)
            local image=ghcr.io/example/bioaf-backend:v1.0.0 state
            [ "$review_fault" != read-error-tag ] || image=ghcr.io/example/bioaf-backend
            case "$review_fault" in
                ps-failed*) return 1 ;;
                *-running) state=running ;;
                *-stopped | known-start-failed) state=exited ;;
                *) if [ -e resumed ]; then state=running; else state=paused; fi ;;
            esac
            echo "0123456789ab $state $image" ;;
        "unpause backend") echo "$poll resume" >> calls; touch resumed ;;
        *) return 1 ;;
    esac
}
DC=sim_compose
set +e
for poll in first second; do
    if [ "$review_fault" = failed-marker ] && [ "$poll" = first ]; then chmod 500 update-gate; fi
    ( set -e; cmd_release_stale_update_gate )
    echo "$poll result $?"
    chmod 700 update-gate
    if [ -e update-gate/work-node-launch.closed ]; then echo "$poll closed" >> calls; fi
    if [ -e update-gate/release-unknown ]; then echo "$poll unknown" >> calls; fi
done
SCRIPT
        run bash -c 'cd "$1" && bash script.sh "$2" "$3"' _ "$tmp" "$BIOAF_SCRIPT" "$fault"
        calls="$(cat "$tmp/calls")"; status="$(cat "$tmp/status" 2>/dev/null)"; pin="$(cat "$tmp/.env")"
        [ -n "$status" ] || { echo "$fault: no status recorded: $output"; false; }
        case "$fault" in
            known-running) ! grep -qx 'second closed' <<< "$calls" ;;
            known-paused | read-error-tag)
                [ "$(grep -v 'closed$\|unknown$' <<< "$calls")" = "first resume" ] && [ "$pin" = BIOAF_IMAGE_TAG=v1.0.0 ] \
                    && ! grep -qx 'second closed' <<< "$calls" ;;
            known-stopped) [ "$(grep -v 'closed$\|unknown$' <<< "$calls")" = "first up -d backend" ] && ! grep -qx 'second closed' <<< "$calls" ;;
            known-start-failed)
                grep -qx 'first up -d backend' <<< "$calls" && grep -qx 'first closed' <<< "$calls" \
                    && [[ "$status" != *"has been restarted"* ]] ;;
            *)
                ! grep -q ' up ' <<< "$calls" && grep -qx 'first closed' <<< "$calls" && grep -qx 'second closed' <<< "$calls" \
                    && [[ "$status" != *"has been restarted"* ]] \
                    && case "$fault" in
                        failed-marker) ! grep -qx 'first resume' <<< "$calls" && grep -qx 'second unknown' <<< "$calls" ;;
                        *) true ;;
                    esac ;;
        esac || { echo "$fault: $calls / $status"; false; }
        chmod 600 "$tmp/.env"
    done
}

# Review rounds 13 to 15: every command that can stop, replace, recreate, rebuild or repin services refuses a release
# left unknown by an interrupted update before anything changes; with no marker, build runs as before.
@test "a release left unknown stops start, restart, reset-db and recreate before anything changes" {
    # Owner-approved change (review round 16, finding 4): key activation and rotation, and their clear controls.
    for action in start restart reset recreate recreate-clear retry fresh-update build build-clear activate rotate activate-clear rotate-clear; do
        tmp="$(mktemp -d)"
        cat > "$tmp/script.sh" <<'SCRIPT'

source "$1" >/dev/null
SCRIPT_DIR="$PWD"
ENV_FILE="$PWD/fixture.env"
action="$2"
mkdir update-gate
if [[ "$action" != *-clear ]]; then touch update-gate/release-unknown; fi
if [[ "$action" == activate* || "$action" == rotate* ]]; then
    touch update-gate/work-node-launch.closed
    get_running_version() { echo 2026.12.36; }
    wait_for_backend_ready() { return 0; }
fi
if [[ "$action" == build* ]]; then
    touch update-gate/work-node-launch.closed
    get_current_version() { echo 2026.12.37; }
    deploy_interrupted() { return 1; }
    deploy_mark_candidate() { echo candidate >> calls; }
    deploy_retention_before_staging() { echo stage >> calls; }
    dc_build() { echo build >> calls; }
fi
if [ "$action" = retry ] || [ "$action" = fresh-update ]; then
    touch update-gate/work-node-launch.closed
    HOST_IO_PY=""
    get_current_version() { echo 2026.12.36; }
    db_upgrade_settled() { return 1; }
    deploy_mark_candidate() { return 0; }
    deploy_interrupted() { return 1; }
    deploy_operation_start() { return 1; }
    verify_release_images() { return 1; }
    check_backend_settings() { return 0; }
    backup_database() { return 0; }
    write_update_status() { return 0; }
fi
: > calls
: > "$ENV_FILE"
host_python_require() { return 0; }
deploy_lock() { return 0; }
refuse_during_key_recovery() { return 0; }
refuse_during_host_maintenance() { return 0; }
ensure_cloud_logging() { HOST_LOG_COLLECTION=none; }
ensure_backups_dir() { return 0; }
ensure_host_dirs() { return 0; }
wait_for_db() { return 0; }
has_backend_init() { return 0; }
maintenance_op() { echo "$1" >> calls; }
simulated_compose() {
    case "$1" in
        ps) echo running ;;
        stop|up) echo "$*" >> calls; if [ "$action" = retry ]; then return 1; fi ;;
        run) echo "run ${*: -1}" >> calls ;;
        exec) echo "$4" >> calls ;;
        *) return 1 ;;
    esac
}
DC=simulated_compose
docker() { return 1; }
sudo() { return 1; }
set +e
(
    set -e
    case "$action" in
        start) cmd_start ;;
        restart) cmd_restart ;;
        reset) cmd_reset_db <<< yes ;;
        recreate*) cmd_recreate backend ;;
        build*) cmd_build ;;
        activate*) cmd_activate_encryption_keys ;;
        rotate*) cmd_rotate_encryption_keys ;;
        retry) cmd_update 2026.12.36 --yes ;;
        fresh-update) cmd_update 2026.12.37 --yes ;;
    esac
)
echo "result $?"
SCRIPT
        run bash -c 'cd "$1" && bash script.sh "$2" "$3"' _ "$tmp" "$BIOAF_SCRIPT" "$action"
        pin="$(cat "$tmp/fixture.env" 2>/dev/null)"
        case "$action" in
            recreate-clear)
                [ "$(cat "$tmp/calls")" = "up -d --no-deps --force-recreate backend" ] && [[ "$output" == *"result 0"* ]] ;;
            activate-clear | rotate-clear)
                grep -qx 'up -d --no-deps --force-recreate backend notebook-gateway' "$tmp/calls" && [[ "$output" == *"result 0"* ]] ;;
            build-clear)
                [ "$(cat "$tmp/calls")" = "$(printf 'candidate\nstage\nbuild')" ] && [ "$pin" = BIOAF_IMAGE_TAG=v2026.12.37 ] ;;
            build) [ ! -s "$tmp/calls" ] && [ -z "$pin" ] ;;
            retry | fresh-update)
                [ -e "$tmp/update-gate/work-node-launch.closed" ] && [ ! -s "$tmp/calls" ] && [ -z "$pin" ] \
                    && [[ "$output" != *"result 0"* ]] ;;
            *) [ ! -s "$tmp/calls" ] && [[ "$output" != *"result 0"* ]] ;;
        esac || { echo "$action: $output"; cat "$tmp/calls"; false; }
    done
}

# Review rounds 13 to 15: one lifecycle decision renders the configuration exactly as the operation will run it (the
# intended image exported), verifies delivery and Compose project from that render, and compose_up starts nothing
# unless it still renders identically; the intended image is the pin (or the running release for an installation
# from before pinning), never the checkout or latest; a pin that cannot be persisted, or an unknown release, stops the
# command before anything stops or is removed.
@test "an image pin that would change the verified log delivery is refused before anything starts" {
    command -v docker >/dev/null && docker compose version >/dev/null 2>&1 || skip "docker compose renders the route"
    for cloud in gce ec2; do
        # Owner-approved change (review round 16, findings 2 and 3): the quoted and commented pin forms, a pin edited
        # during the stop, a pin that cannot be read, a project changed during the start, and a fresh update whose
        # keyring hook changes the project or the delivery.
        for setting in literal tag-dependent restart setup retry restore-flag readonly project retry-same-tag retry-same-project retry-stable restart-unpinned restart-pinned recreate-unpinned recreate-pinned setup-unknown restart-readonly reset-unpinned reset-pinned start-inherited-pinned setup-same-tag restart-quoted-pinned restart-comment-pinned restart-edited-pinned restart-read-error-pinned restart-late-pinned fresh-init-stable fresh-init-project fresh-init-delivery fresh-init-direct-project fresh-init-direct-stable restart-direct-middle restart-direct-late restart-direct-stable restart-managed-middle restart-managed-late restart-managed-stable restart-direct-shell restart-direct-file restart-direct-shell-file restart-managed-interpolation reset-direct-shell reset-direct-file; do
            tmp="$(mktemp -d)"; mkdir -p "$tmp/docker"
            cp "$BATS_TEST_DIRNAME/../../docker/docker-compose.yml" "$BATS_TEST_DIRNAME/../../docker/docker-compose.logging-$cloud.yml" "$tmp/docker/"
            case "$setting" in
                tag-dependent | restart | setup | retry | restore-flag | retry-same-tag | setup-same-tag) value='${BIOAF_IMAGE_TAG:+direct}' ;;
                *-direct-*) value=direct ;;
                *) value=stdout ;;
            esac
            mode=stdout; [[ "$setting" == *-direct-* ]] && mode=direct
            # Owner-approved change (review round 18, finding 1): a project from the shell, from docker/.env, or both,
            # and a delivery that depends on the project.
            [ "$setting" != restart-managed-interpolation ] || value='${COMPOSE_PROJECT_NAME:+direct}'

            printf 'BIOAF_LOG_DELIVERY=%s\n' "$value" > "$tmp/docker/.env"
            case "$setting" in project | retry-same-project) printf 'COMPOSE_PROJECT_NAME=${BIOAF_IMAGE_TAG:+different}\n' >> "$tmp/docker/.env" ;; esac
            case "$setting" in *-file) printf 'COMPOSE_PROJECT_NAME=fromfile\n' >> "$tmp/docker/.env" ;; esac
            case "$setting" in
                retry-same-tag | retry-same-project | retry-stable | restart-pinned | recreate-pinned | reset-pinned | start-inherited-pinned | setup-same-tag | restart-edited-pinned | restart-read-error-pinned | restart-late-pinned | fresh-init-* | restart-direct-* | restart-managed-* | reset-direct-*)
                    printf 'BIOAF_IMAGE_TAG=v2026.12.36\n' >> "$tmp/docker/.env" ;;
                restart-quoted-pinned) printf 'BIOAF_IMAGE_TAG="v2026.12.36"\n' >> "$tmp/docker/.env" ;;
                restart-comment-pinned) printf 'BIOAF_IMAGE_TAG=v2026.12.36 # installed release\n' >> "$tmp/docker/.env" ;;
            esac
            case "$setting" in readonly | restart-readonly) chmod 400 "$tmp/docker/.env" ;; esac
            cat > "$tmp/script.sh" <<'SCRIPT'

unset BIOAF_LOG_DELIVERY BIOAF_IMAGE_TAG BIOAF_LOG_ROUTE_DECISION COMPOSE_PROJECT_NAME BIOAF_PIN_RESTORE
if [[ "$3" == restart-direct-shell* || "$3" = reset-direct-shell ]]; then export COMPOSE_PROJECT_NAME=fromshell; fi
source "$1" >/dev/null
review_host="$2"
review_action="$3"
if [ "$review_action" = restore-flag ]; then export BIOAF_PIN_RESTORE=1; fi
export DOCKER_CONFIG="${DOCKER_CONFIG:-$HOME/.docker}"
HOME="$PWD"
HOST_IO_PY=""
: > calls
ENV_FILE="$PWD/docker/.env"
COMPOSE_FILE="$PWD/docker/docker-compose.yml"
compose_commands
deploy_interrupted() { return 1; }
deploy_mark_candidate() { return 0; }
deploy_operation_start() { return 1; }
reopen_work_node_launches() { return 0; }
write_update_status() { echo "$1 $2" > last_status; }
db_upgrade_settled() { return 1; }
check_backend_settings() { return 0; }
backup_database() { return 0; }
ensure_host_dirs() { return 0; }
resolve_and_pull_images() { export BIOAF_IMAGE_TAG=v2026.12.36; }
io_init() { return 0; }
section() { return 0; }
step() { shift 2; if [ "$1" = "$SCRIPT_DIR/install.sh" ]; then return 0; fi; "$@"; }
maybe_step() { step "$@"; }
git() { return 0; }
uname() { echo Linux; }
host_python_require() { return 0; }
deploy_lock() { return 0; }
refuse_during_key_recovery() { return 0; }
refuse_during_host_maintenance() { return 0; }
release_unknown_marker() { echo "$PWD/missing"; }
cloud_identity_host() { echo "$review_host"; }
if [ "$review_action" = setup-unknown ]; then touch missing; fi
if [ "$review_action" = start-inherited-pinned ]; then export BIOAF_IMAGE_TAG=v2026.12.37; fi
if [[ "$review_action" == fresh-init-* ]]; then
    verify_release_images() { return 0; }
    deploy_retention_before_staging() { return 0; }
    has_backend_init() { return 0; }
    bash() {
        [ "$1" = "$SCRIPT_DIR/install.sh" ] && [ "$2" = ensure-encryption-key ] || return 1
        echo hook >> calls
        case "$review_action" in
            fresh-init-project | fresh-init-direct-project) echo COMPOSE_PROJECT_NAME=another >> "$ENV_FILE" ;;
            fresh-init-delivery) sed 's/BIOAF_LOG_DELIVERY=stdout/BIOAF_LOG_DELIVERY=direct/' "$ENV_FILE" > changed; mv changed "$ENV_FILE" ;;
        esac
        return 0
    }
fi
if [[ "$review_action" == reset-* ]]; then
    has_backend_init() { return 0; }
    maintenance_op() { echo "$1" >> calls; }
fi
case "$review_action" in
    restart-unpinned|restart-pinned|recreate-unpinned|recreate-pinned|reset-pinned|reset-unpinned|start-inherited-pinned)
        get_current_version() { echo 2026.12.37; } ;;
    *) get_running_version() { echo 2026.12.36; } ;;
esac
cloudwatch_agent_container_collection() { echo none; }
log_collector_container_collection() { echo none; }
ops_agent_container_collection() { echo none; }
_reconcile_gce_collection() { echo reconciled >> calls; }
_reconcile_ec2_collection() { echo reconciled >> calls; }
ensure_host_maintenance() { return 0; }
ensure_backups_dir() { return 0; }
ensure_update_gate_dir() { return 0; }
ensure_update_agent() { return 0; }
prepare_backend_init() { return 0; }
if [ "$review_action" = restart-late-pinned ] || [[ "$review_action" == restart-*-late ]]; then
    ensure_update_agent() { echo "COMPOSE_PROJECT_NAME=another" >> "$ENV_FILE"; }
fi
wait_for_db() { return 0; }
sudo() { return 1; }
curl() { return 1; }
rendered_image() {
    $DC config --format json | python3 -I -c 'import json,sys; print(json.load(sys.stdin)["services"]["backend"]["image"].split(":")[-1])'
}
docker() {
    case "$*" in
        "compose "*" config --format json") command docker "$@" ;;
        info|"volume inspect "*) return 0 ;;
        "compose "*" ps -q backend")
            if [ ! -f stopped ] && [[ "$review_action" == *-unpinned || "$review_action" == *-pinned ]]; then echo oldid; fi
            return 0 ;;
        "inspect oldid --format "*) echo ghcr.io/bioaf/bioaf-backend:v2026.12.36 ;;
        "compose "*" down -v") echo down >> calls ;;
        "compose "*" exec -T db "*)
            if [[ "$review_action" == reset-direct-* && "$*" == *" dropdb "* ]]; then echo "dropdb target $(compose_project)" >> calls; fi
            echo "exec $*" >> calls; return 0 ;;
        "compose "*" stop "*)
            echo "stop ${*: -1}" >> calls
            if [[ "$review_action" == restart-direct-shell* || "$review_action" == restart-direct-file ]]; then
                echo "target ${*: -1} $(compose_project)" >> calls
            fi
            if [[ "$review_action" == restart-*-middle ]]; then
                echo "target ${*: -1} $(compose_project)" >> calls
                if [ "${*: -1}" = nginx ]; then echo COMPOSE_PROJECT_NAME=another >> "$ENV_FILE"; fi
            fi
            if [ "${*: -1}" = backend ]; then touch stopped; fi
            if [ "${*: -1}" = db ] && [ "$review_action" = restart-edited-pinned ]; then
                sed 's/v2026.12.36/v2026.12.37/' "$ENV_FILE" > changed; mv changed "$ENV_FILE"
            fi ;;
        "compose "*" up -d --no-recreate db")
            echo "init $(effective_log_delivery) $(compose_project)" >> calls
            return 9 ;;
        "compose "*" up -d")
            if [[ "$review_action" == retry-* ]]; then echo "run $(effective_log_delivery) $(compose_project)" >> calls; fi
            if [[ "$review_action" == reset-* ]]; then echo "image $(rendered_image)" >> calls; fi
            if [ "$review_action" = setup-same-tag ]; then echo "run $(effective_log_delivery) $(compose_project)" >> calls; fi
            echo up >> calls; return 9 ;;
        "compose "*" up -d backend"|"compose "*" up -d --no-deps --force-recreate backend")
            local mode
            mode=$(effective_log_delivery) || exit 93
            if [[ "$review_action" == *-unpinned || "$review_action" == *-pinned ]]; then echo "image $(rendered_image)" >> calls; fi
            if [ "$review_action" = project ]; then echo "project $(compose_project)" >> calls; fi
            echo "backend $mode" >> calls
            return 9 ;;
        "compose "*" unpause backend"|"compose "*" up -d db")
            if [[ "$review_action" == restart-direct-* || "$review_action" == restart-managed-* ]]; then
                echo "target ${*: -1} $(compose_project)" >> calls
            fi
            return 0 ;;
        "compose "*" ps "*) return 0 ;;
        *) echo unexpected >> calls; return 1 ;;
    esac
}
before=$(effective_log_delivery) || exit 91
echo "before $before" >> calls
case "$review_action" in *-shell | *-file | *-shell-file) echo "project before $(compose_project)" >> calls ;; esac
if [[ "$review_action" == restart-*-pinned ]]; then
    echo "initial $(rendered_image)" >> calls
fi
if [ "$review_action" = restart-read-error-pinned ]; then
    # Owner-approved change (review round 18, finding 5): the pin's reading (Compose's, deploy_env_probe) fails.
    deploy_env_probe() { echo read-failed >> calls; return 2; }
    get_running_version() { echo 2026.12.37; }
fi
set +e
(
    set -e
    case "$review_action" in
        restart|restart-*) cmd_restart ;;
        recreate-*) cmd_recreate backend ;;
        setup|setup-unknown|setup-same-tag) cmd_setup --version 2026.12.36 ;;
        reset-*) cmd_reset_db <<< yes ;;
        fresh-init-*) cmd_update 2026.12.37 --yes ;;
        retry|retry-*) cmd_update 2026.12.36 --yes ;;
        *) cmd_start ;;
    esac
)
echo "result $?"
SCRIPT
            host="gce gcp-fixture"; [ "$cloud" = ec2 ] && host="ec2 aws-123456789012-us-west-1"
            run bash -c 'cd "$1" && bash script.sh "$2" "$3" "$4"' _ "$tmp" "$BIOAF_SCRIPT" "$host" "$setting"
            head -1 "$tmp/calls" | grep -qx "before $mode" && ! grep -qx unexpected "$tmp/calls" || { echo "$cloud $setting: $output"; cat "$tmp/calls"; false; }
            selected=fromfile; [[ "$setting" == *-shell* ]] && selected=fromshell
            case "$setting" in
                reset-direct-shell | reset-direct-file)
                    grep -qx "project before $selected" "$tmp/calls" \
                        && [ "$(grep '^dropdb target ' "$tmp/calls" | awk '{print $3}')" = "$selected" ] ;;
                restart-direct-shell | restart-direct-file | restart-direct-shell-file)
                    grep -qx "project before $selected" "$tmp/calls" \
                        && ! grep '^target ' "$tmp/calls" | grep -qv " $selected\$" \
                        && { [ "$setting" = restart-direct-shell-file ] || { grep -q '^target ' "$tmp/calls" && grep -qx 'backend direct' "$tmp/calls"; }; } ;;
                restart-managed-interpolation) ! grep -qx 'backend direct' "$tmp/calls" && grep -qx 'backend stdout' "$tmp/calls" ;;
                literal) [ "$(tail -n +2 "$tmp/calls")" = "$(printf 'reconciled\nbackend stdout')" ] ;;
                # Owner-approved change (review round 17, finding 1): one project for the whole operation, in both
                # delivery modes; nothing is ever done in the project an edit selects later.
                restart-direct-* | restart-managed-*)
                    grep -qx 'stop nginx' "$tmp/calls" && ! grep -q ' another$' "$tmp/calls" \
                        && case "$setting" in
                            *-stable) grep -qx "backend $mode" "$tmp/calls" && grep -qx 'target db docker' "$tmp/calls" ;;
                            *-middle) ! grep -qx 'stop frontend' "$tmp/calls" && ! grep -q '^backend ' "$tmp/calls" ;;
                            *) ! grep -q '^backend ' "$tmp/calls" && [[ "$output" == *"configuration changed"* ]] ;;
                        esac ;;
                fresh-init-direct-stable) grep -qx hook "$tmp/calls" && grep -qx 'init direct docker' "$tmp/calls" ;;
                fresh-init-stable) grep -qx hook "$tmp/calls" && grep -qx 'init stdout docker' "$tmp/calls" ;;
                fresh-init-*) grep -qx hook "$tmp/calls" && ! grep -q '^init ' "$tmp/calls" ;;
                restart-quoted-pinned | restart-comment-pinned)
                    grep -qx 'initial v2026.12.36' "$tmp/calls" && grep -qx 'image v2026.12.36' "$tmp/calls" ;;
                restart-edited-pinned | restart-read-error-pinned | restart-late-pinned)
                    grep -qx 'initial v2026.12.36' "$tmp/calls" && ! grep -qx 'image v2026.12.37' "$tmp/calls" \
                        && ! grep -q '^backend ' "$tmp/calls" \
                        && case "$setting" in
                            restart-read-error-pinned) grep -qx read-failed "$tmp/calls" && ! grep -qx 'stop backend' "$tmp/calls" ;;
                            *) [[ "$output" == *"configuration changed"* ]] ;;
                        esac ;;
                retry-stable) grep -qx 'run stdout docker' "$tmp/calls" && grep -qx up "$tmp/calls" ;;
                retry-same-*) ! grep -qx up "$tmp/calls" || grep -qx 'run stdout docker' "$tmp/calls" ;;
                start-inherited-pinned) grep -qx 'image v2026.12.36' "$tmp/calls" || { [[ "$output" != *"result 0"* ]] && ! grep -q '^backend ' "$tmp/calls"; } ;;
                *-unpinned | *-pinned) grep -qx 'image v2026.12.36' "$tmp/calls" ;;
                retry) grep -q '^failed ' "$tmp/last_status" && ! grep -qx up "$tmp/calls" ;;
                setup | restart | setup-unknown | restart-readonly | setup-same-tag) ! grep -qE '^(down|stop )' "$tmp/calls" ;;
                project) ! grep -qx 'project different' "$tmp/calls" ;;
                readonly) ! grep -q '^backend ' "$tmp/calls" ;;
                *) ! { grep -qx reconciled "$tmp/calls" && grep -qx 'backend direct' "$tmp/calls"; } ;;
            esac || { echo "$cloud $setting: $output"; cat "$tmp/calls"; false; }
            chmod 600 "$tmp/docker/.env"
        done
    done
}

# Review round 13, finding 1: this release's updater prepares the keyring itself; the install.sh hook leaves it to a
# caller-v2 updater and still prepares for an older one (the predecessor procedure).
@test "the install.sh keyring hook prepares only for an updater that does not prepare itself" {
    tmp="$(mktemp -d)"; mkdir -p "$tmp/scripts"
    root="$BATS_TEST_DIRNAME/../.."
    cp "$root/install.sh" "$tmp/"; cp "$root/scripts/update_host_io.py" "$tmp/scripts/"
    printf '#!/bin/sh\necho "prepare $*" >> "%s/calls"\n' "$tmp" > "$tmp/bioaf"
    # Only the hook function is loaded (sourcing install.sh runs its installer); the status reader is stubbed.
    run bash -c 'cd "$1" && SCRIPT_DIR="$PWD" && eval "$(sed -n "/^prepare_backend_init_for_update()/,/^}/p" ./install.sh)"
        python3() { if [ "$3" = read-status-fields ]; then printf "in_progress\tensure_encryption_key\t-\t2.0.0\n"; else command python3 "$@"; fi; }
        BIOAF_HOST_LOG_COLLECTION=caller-v2 prepare_backend_init_for_update; echo "caller-v2 done"
        BIOAF_HOST_LOG_COLLECTION=caller prepare_backend_init_for_update; echo "caller done"' _ "$tmp"
    [ "$(cat "$tmp/calls" 2>/dev/null)" = "prepare prepare-backend-init v2.0.0" ] || { echo "$output"; cat "$tmp/calls"; false; }
}

# Review rounds 13 to 15, finding 7: the documented restore runs each ./bioaf command in a checkout that has it, waits
# for the database, points to the sealed GCE config's rollback step before anything stops, and its database image
# probe prints the image for the predecessor and the current release.
@test "the documented restore uses only commands the checkout running them provides" {
    root="$BATS_TEST_DIRNAME/../.."
    section="$(awk '/^### If an update fails/{f=1; next} /^### /{f=0} f' "$root/docs/deployment-guide.md")"
    block="$(printf '%s\n' "$section" | awk '/^ *```bash/{f=1; b=""; next} /^ *```/{if (f && b ~ /pg_restore/) {printf "%s", b; exit} f=0; next} f {b = b $0 "\n"}')"
    [ -n "$block" ]
    before="$(printf '%s\n' "$block" | sed -n '1,/git checkout/p')"
    after="$(printf '%s\n' "$block" | sed -n '/git checkout/,$p')"
    previous="$(git -C "$root" show 703b76ac:bioaf)"
    for verb in $(printf '%s\n' "$before" | grep -oE '\./bioaf [a-z-]+' | awk '{print $2}'); do
        grep -qE "^    $verb\)" "$root/bioaf" || { echo "the current checkout lacks $verb"; false; }
    done
    for verb in $(printf '%s\n' "$after" | grep -oE '\./bioaf [a-z-]+' | awk '{print $2}'); do
        printf '%s\n' "$previous" | grep -qE "^    $verb\)" || { echo "the previous release lacks $verb"; false; }
    done
    printf '%s\n' "$before" | grep -q 'pg_isready'
    ! printf '%s\n' "$block" | grep -qE 'docker-compose\.yml[^`]* up( |$)'
    printf '%s\n' "$section" | awk '/\.\/bioaf stop/{exit} {print}' | grep -q '(#rollback)'
    ! printf '%s\n' "$section" | grep -q 'Both releases use the same database image'
    # The documented image probe, run against each release's Compose file.
    probe="$(printf '%s\n' "$section" | grep -oE "awk '/\^  db:/[^']*'" | head -1)"
    [ -n "$probe" ]
    for revision in v2026.11.20 v2026.12.36 HEAD; do
        image="$(git -C "$root" show "$revision:docker/docker-compose.yml" | eval "$probe")"
        [[ "$image" == postgres:* ]] || { echo "$revision: $image"; false; }
    done
}

# Review round 14, finding 4: ownership and collection are independent facts; an operator-managed Ops Agent config
# that is comment-only or declares no container collection is accepted for direct delivery, as in 703b76ac.
@test "direct delivery keeps the GCE operator contract: ownership does not decide collection" {
    for config in plain owner-comments owner-declared owner-unknown bioaf-declared; do
        tmp="$(mktemp -d)"
        owner='# bioaf-managed: operator'; declared='# bioaf-log-delivery: no-container-logs'
        settings='logging:
  receivers:
    sys: {type: files, include_paths: [/var/log/syslog]}'
        case "$config" in
            plain) printf '%s\n%s\n' "$declared" "$settings" ;;
            owner-comments) printf '%s\n# no sources\n' "$owner" ;;
            owner-declared) printf '%s\n%s\n%s\n' "$owner" "$declared" "$settings" ;;
            owner-unknown) printf '%s\n%s\n' "$owner" "$settings" ;;
            bioaf-declared) printf '# bioaf-managed: ops-agent-config/v3 sha256=old\n%s\n%s\n' "$declared" "$settings" ;;
        esac > "$tmp/config"
        run bash -c 'source "$1" >/dev/null; OPS_AGENT_CONFIG="$2"; sudo() { "$@"; }; ops_agent_container_collection' _ "$BIOAF_SCRIPT" "$tmp/config"
        case "$config" in
            plain | owner-comments | owner-declared) expected=none ;;
            owner-unknown) expected=unknown ;;
            bioaf-declared) expected=overlap ;;
        esac
        [ "$output" = "$expected" ] || { echo "$config: $output"; false; }
    done
}

# Review round 14, finding 2: a pin is exported only once docker/.env reads it back; a failed write, a failed rename
# or a read-only file leaves the pin and this process unchanged, and a later pass writes it.
@test "an image pin is used only once docker/.env holds it: failed writes and renames, then recovery" {
    for failure in readonly rename append; do
        tmp="$(mktemp -d)"
        case "$failure" in append) : > "$tmp/env" ;; *) printf 'BIOAF_IMAGE_TAG=v1.0.0\nOTHER=1\n' > "$tmp/env" ;; esac
        cp "$tmp/env" "$tmp/before"
        [ "$failure" = readonly ] && chmod 400 "$tmp/env"
        [ "$failure" = append ] && chmod 400 "$tmp/env"
        cat > "$tmp/script.sh" <<'SCRIPT'
source "$1" >/dev/null
ENV_FILE="$PWD/env"
unset BIOAF_IMAGE_TAG
if [ "$2" = rename ]; then mv() { return 1; }; fi
rc=0; _write_image_pin v2.0.0 || rc=$?
echo "first $rc ${BIOAF_IMAGE_TAG:-unset}"
unset -f mv; chmod 600 env
rc=0; _write_image_pin v2.0.0 || rc=$?
echo "second $rc ${BIOAF_IMAGE_TAG:-unset}"
SCRIPT
        run bash -c 'cd "$1" && bash script.sh "$2" "$3"' _ "$tmp" "$BIOAF_SCRIPT" "$failure"
        [[ "$output" == *"first 1 unset"* && "$output" == *"second 0 v2.0.0"* ]] || { echo "$failure: $output"; false; }
        grep -qx 'BIOAF_IMAGE_TAG=v2.0.0' "$tmp/env" && [ "$(grep -c '^BIOAF_IMAGE_TAG=' "$tmp/env")" = 1 ]
        [ "$failure" = append ] || grep -qx 'OTHER=1' "$tmp/env"
        ! ls "$tmp"/env.pin.* >/dev/null 2>&1
    done
}

# Owner-approved change (review round 17, finding 4): "a failed image pin never publishes an unverified replacement"
# (round 15) is consolidated into "the image pin writer keeps the whole environment file through failures, edits and
# interruption": its read-error case intercepted a grep the writer no longer runs, and its normal, duplicate, rename
# and lost-reply cases are that test's none, duplicate, failed-rename and lost-reply.

# Review round 15, finding 5: a stale-gate recovery whose pin cannot be written back resumes the backend but records
# the failure and keeps launches paused, with the release marked unknown.
@test "a frozen update recovery reports a failed pin and resumes safely" {
    for fault in normal failed-rename readonly; do
        tmp="$(mktemp -d)"
        cat > "$tmp/script.sh" <<'SCRIPT'

source "$1" >/dev/null
SCRIPT_DIR="$PWD"
ENV_FILE="$PWD/.env"
review_fault="$2"
mkdir update-status update-gate
echo '{"status":"in_progress","from_version":"1.0.0","to_version":"2.0.0","step":"restart"}' > update-status/current.json
echo 'BIOAF_IMAGE_TAG=v2.0.0' > "$ENV_FILE"
touch update-gate/work-node-launch.closed
if [ "$review_fault" = readonly ]; then chmod 400 "$ENV_FILE"; fi
if [ "$review_fault" = failed-rename ]; then mv() { return 1; }; fi
deploy_lock() { return 0; }
host_maintenance_state() { echo none; }
wait_for_backend_ready() { [ -e resumed ]; }
write_update_status() { echo "$*" > status; }
# Owner-approved change (review round 18, finding 2): one row in a rendered project.
compose_facts() { echo "stdout docker v2.0.0 -"; }
sim_compose() {
    case "$*" in
        *"{{.ID}} {{.State}} {{.Image}}"*) echo "0123456789ab paused ghcr.io/example/bioaf-backend:v1.0.0" ;;
        "unpause backend") touch resumed ;;
        *) return 1 ;;
    esac
}
DC=sim_compose
set +e
( set -e; cmd_release_stale_update_gate )
echo "result $?"
SCRIPT
        run bash -c 'cd "$1" && bash script.sh "$2" "$3"' _ "$tmp" "$BIOAF_SCRIPT" "$fault"
        chmod 600 "$tmp/.env" 2>/dev/null || true
        if [ "$fault" = normal ]; then
            [ -e "$tmp/resumed" ] && [ -s "$tmp/status" ] && [ ! -e "$tmp/update-gate/work-node-launch.closed" ] \
                && [ "$(cat "$tmp/.env")" = BIOAF_IMAGE_TAG=v1.0.0 ] || { echo "$fault: $output"; false; }
        else
            [ -s "$tmp/status" ] && [ -e "$tmp/update-gate/work-node-launch.closed" ] \
                && ! grep -q 'running again and nothing was changed' "$tmp/status" || { echo "$fault: $output"; cat "$tmp/status"; false; }
        fi
    done
}

@test "an unverified host changes nothing" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    run env FAKE_LOG="$tmp/log" bash -c "source '$tmp/cloud.sh'; cloud_identity_host() { return 1; }; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ]
    [[ "$output" == *"could not be verified"* ]]
    [ ! -e "$tmp/etc/bioaf-log-collector" ] && [ ! -e "$tmp/etc/config.yaml" ]
}

@test "a local host selects no override and installs nothing" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    run env FAKE_LOG="$tmp/log" FAKE_HOST=none bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging && echo \"DC=\$DC\"" </dev/null
    [ "$status" -eq 0 ]
    [[ "$output" == "DC=$tmp/fake-config" ]]
    [ ! -s "$tmp/log" ]
}

@test "the GCE override is selected with the verified installation, and collection is reconciled once" {
    tmp="$(mktemp -d)"; cloud_env "$tmp"
    run env FAKE_LOG="$tmp/log" bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging; ensure_cloud_logging; echo \"DC=\$DC\"" </dev/null
    [ "$status" -eq 0 ]
    [[ "$output" == *"docker/docker-compose.logging-gce.yml"* ]]
    [ "$(grep -c '^systemctl restart google-cloud-ops-agent$' "$tmp/log")" -eq 1 ]
}

@test "the shell and the application normalize BIOAF_LOG_DELIVERY the same way" {
    tmp="$(mktemp -d)"; cloud_env "$tmp"
    for raw in stdout direct " Direct " STDOUT agent "" "direct,stdout"; do
        shell=$(env FAKE_DELIVERY="$raw" bash -c "source '$tmp/cloud.sh'; effective_log_delivery")
        app=$(python3 -I -c 'import runpy, sys; print(runpy.run_path(sys.argv[1])["normalize"](sys.argv[2]) or "invalid")' \
            "$REPO_ROOT/backend/app/log_delivery_rule.py" "$raw")
        [ "$shell" = "$app" ] || { echo "'$raw': shell=$shell app=$app"; return 1; }
    done
}

@test "restart validates host log collection before it stops anything" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    stubs="DC='$tmp/fake-dc --env-file $tmp/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'; lifecycle_lock() { :; }; refuse_during_key_recovery() { :; }; refuse_during_host_maintenance() { :; }"
    printf 'BIOAF_IMAGE_TAG=v1.0.0\n' > "$tmp/.env"
    run env FAKE_LOG="$tmp/log" bash -c "source '$BIOAF_SCRIPT' >/dev/null; $stubs; ensure_cloud_logging() { return 1; }; cmd_restart"
    [ "$status" -ne 0 ]
    # Owner-approved change (review round 13, finding 4): restart's shared preconditions name the command refused.
    [[ "$output" == *"nothing was restarted"* ]]
    ! grep -q '^stop ' "$tmp/log"
}

@test "keyring preparation never recreates a running database" {
    run bash -c "grep -A12 '^cmd_prepare_backend_init()' '$BIOAF_SCRIPT'"
    # Owner-approved change (review round 1, finding 4): the start goes through compose_up, the one route owner.
    [[ "$output" == *'compose_up -d --no-recreate db'* ]]
}

@test "setup configures host log collection after checking out the requested release" {
    run bash -c "awk '/^cmd_setup\\(\\)/,/^}/' '$BIOAF_SCRIPT'"
    checkout=$(printf '%s\n' "$output" | grep -n 'Checkout v' | cut -d: -f1)
    collection=$(printf '%s\n' "$output" | grep -n 'ensure_cloud_logging' | cut -d: -f1)
    [ -n "$checkout" ] && [ -n "$collection" ] && [ "$checkout" -lt "$collection" ]
}

# The gate-aware predecessor (v2026.12.36) declares BIOAF_HOST_LOG_COLLECTION=caller. It reconciles with its own
# code and restarts with its fixed Compose files, so where managed collection applies the target's hook gives it
# the one-time preparation pass; the retry runs the new updater. Direct delivery and local hosts continue.
predecessor_env() {  # predecessor_env <tmp> <mode printed by the target's host-log-collection-mode>
    local tmp="$1" mode="$2"
    make_fake_dc "$tmp"
    # The predecessor runs from the checkout like a real one: its sourced helpers are this checkout's files.
    mkdir -p "$tmp/installer"; cp "$REPO_ROOT"/installer/*.sh "$tmp/installer/"
    cp "$BATS_TEST_DIRNAME/fixtures/bioaf.v2026.12.36" "$tmp/bioaf.predecessor"
    old_update_env "$tmp" "$tmp/bioaf.predecessor"
    cat > "$tmp/bioaf" <<STUB
#!/usr/bin/env bash
echo "target-bioaf \$*" >> "\$FAKE_LOG"
case "\$1" in
    host-log-collection-mode) [ -n "$mode" ] && { echo "$mode"; exit 0; }; exit 1 ;;
    ensure-update-agent) exit "\${FAKE_AGENT_HOOK_STATUS:-0}" ;;
esac
exit 0
STUB
    chmod +x "$tmp/bioaf"
}

@test "the v2026.12.36 updater stops at the hook with the retry instruction where managed collection applies" {
    for mode in "gce gcp-my-lab-project" "ec2 aws-123456789012-us-west-1" ""; do
        tmp="$(mktemp -d)"; predecessor_env "$tmp" "$mode"
        cp "$tmp/.env" "$tmp/env.before"
        run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" BIOAF_SKIP_RESTART_WARN=1 BIOAF_LAUNCH_DRAIN_SECONDS=0 \
            bash -c "source '$tmp/harness.sh'; cmd_update 2.0.0 --yes"
        [ "$status" -ne 0 ] || { echo "'$mode' proceeded"; false; }
        grep -q '^target-bioaf ensure-update-agent' "$tmp/log"
        ! grep -qE '^(pull|up |schema_upgrade|readiness)' "$tmp/log" || { echo "'$mode' replaced services"; cat "$tmp/log"; false; }
        cmp -s "$tmp/.env" "$tmp/env.before"
        [ "$(cat "$tmp/state/backend")" = v1.0.0 ]
        [[ "$output" == *"Retry the update to continue."* ]]
        # The predecessor reports its own hook failure (ensure_encryption_key); the prepared record turns it
        # into the retry instruction.
        grep -q '"step": "ensure_encryption_key"' "$tmp/update-status/current.json"
        python3 -I "$tmp/scripts/update_host_io.py" normalize-prepared-failure "$tmp"
        grep -q 'Retry the update to continue.' "$tmp/update-status/current.json"
    done
}

@test "the v2026.12.36 updater continues where no managed collection applies" {
    for mode in none "direct gce" "direct ec2"; do
        tmp="$(mktemp -d)"; predecessor_env "$tmp" "$mode"
        run env -u BIOAF_IMAGE_TAG FAKE_LOG="$tmp/log" FAKE_STATE="$tmp/state" BIOAF_SKIP_RESTART_WARN=1 BIOAF_LAUNCH_DRAIN_SECONDS=0 \
            bash -c "source '$tmp/harness.sh'; cmd_update 2.0.0 --yes"
        [ "$status" -eq 0 ] || { echo "'$mode' stopped: $output"; false; }
        ! grep -q '^target-bioaf ensure-cloud-logging' "$tmp/log"
    done
}

@test "this release's updater declares the versioned handoff and is never stopped for it" {
    run grep -c 'BIOAF_HOST_LOG_COLLECTION=caller-v2 bash "$SCRIPT_DIR/install.sh" ensure-encryption-key' "$BIOAF_SCRIPT"
    [ "$output" = 1 ]
    tmp="$(mktemp -d)"; predecessor_env "$tmp" "gce gcp-my-lab-project"
    run env BIOAF_UPDATE_GATE=caller BIOAF_HOST_LOG_COLLECTION=caller-v2 FAKE_LOG="$tmp/log" bash "$tmp/install.sh" ensure-encryption-key
    [ "$status" -eq 0 ]
    ! grep -q 'host-log-collection-mode\|ensure-cloud-logging' "$tmp/log"
}


@test "a fresh EC2 collector activates once, with its unit, config and filter all in place" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    ec2_run "$tmp"
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    [ "$(grep -c '^systemctl restart bioaf-log-collector.service' "$tmp/log")" -eq 1 ]
    ! grep -q 'does not exist\|not found' "$tmp/log"
    # The unit is verified under its real name, never as a staged file.
    grep -q '^systemd-analyze verify .*/bioaf-log-collector.service$' "$tmp/log"
}

@test "a fresh EC2 collector that does not come up is removed whole and stopped" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    ec2_run "$tmp" FAKE_NO_SOCKET=1
    [ "$status" -ne 0 ]
    [ ! -e "$tmp/etc/bioaf-log-collector/fluent-bit.conf" ] && [ ! -e "$tmp/etc/bioaf-log-collector/fluent-bit-host.lua" ]
    [ ! -e "$tmp/etc/systemd/bioaf-log-collector.service" ]
    grep -q '^systemctl disable --now bioaf-log-collector.service' "$tmp/log"
    # A retry once the collector can start installs the whole set.
    ec2_run "$tmp"
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
}

@test "a rejected EC2 unit installs none of the collector's files" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    ec2_run "$tmp" FAKE_UNIT_STATUS=1
    [ "$status" -ne 0 ]
    [ ! -e "$tmp/etc/bioaf-log-collector/fluent-bit.conf" ] && [ ! -e "$tmp/etc/systemd/bioaf-log-collector.service" ]
    ! grep -q '^systemctl restart' "$tmp/log"
}

# Review round 1, finding 2: a failed v3 migration never reactivates a broader predecessor, and a downgrade to a
# release before step 12 cannot replace the narrow config with its own wildcard one.
@test "a failed v3 migration from the wildcard config reactivates a safe fallback, never the wildcard" {
    tmp="$(mktemp -d)"; cloud_env "$tmp"
    git -C "$REPO_ROOT" show 703b76ac:docker/ops-agent-config.yaml > "$tmp/v2.yaml"
    (source "$REPO_ROOT/installer/managed_file.sh"; managed_file_render ops-agent-config/v2 "$tmp/v2.yaml") > "$tmp/etc/config.yaml"
    # The agent does not come back on v3; restarts after that succeed.
    cat > "$tmp/bin/systemctl" <<STUB
#!/bin/sh
echo "systemctl \$*" >> "\$FAKE_LOG"
case "\$1" in
    restart) n=\$(grep -c '^systemctl restart' "\$FAKE_LOG"); [ "\$n" -gt 1 ] || touch '$tmp/failing'; exit 0 ;;
    is-active) [ -e '$tmp/failing' ] && { rm -f '$tmp/failing'; exit 3; }; exit 0 ;;
esac
STUB
    chmod +x "$tmp/bin/systemctl"
    run env FAKE_LOG="$tmp/log" bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ]
    ! grep -q '/var/lib/docker/containers' "$tmp/etc/config.yaml" || { cat "$tmp/etc/config.yaml"; false; }
    grep -q '/var/lib/docker/containers' "$tmp/etc/config.yaml.bioaf-unsafe"
    [[ "$output" == *"not restored"* ]]
    [ "$(grep -c '^systemctl restart google-cloud-ops-agent$' "$tmp/log")" -eq 2 ]
}

# Review round 7, finding 3: an inspection that fails (a read error) is not a safe verdict.
@test "a failed v3 migration whose predecessor cannot be inspected never reactivates the wildcard" {
  # Review round 8, finding 3: a privileged read that fails with status 1 (as sudo itself can) as well as 2.
  for sudo_status in 2 1; do
    tmp="$(mktemp -d)"; cloud_env "$tmp"
    git -C "$REPO_ROOT" show 703b76ac:docker/ops-agent-config.yaml > "$tmp/v2.yaml"
    (source "$REPO_ROOT/installer/managed_file.sh"; managed_file_render ops-agent-config/v2 "$tmp/v2.yaml") > "$tmp/etc/config.yaml"
    cat > "$tmp/bin/systemctl" <<STUB
#!/bin/sh
echo "systemctl \$*" >> "\$FAKE_LOG"
case "\$1" in
    restart) if grep -q bioaf_admit '$tmp/etc/config.yaml'; then touch '$tmp/failing'
        elif grep -q '/var/lib/docker/containers' '$tmp/etc/config.yaml'; then echo wildcard >> '$tmp/restarts'; fi; exit 0 ;;
    is-active) [ -e '$tmp/failing' ] && { rm -f '$tmp/failing'; exit 3; }; exit 0 ;;
esac
STUB
    chmod +x "$tmp/bin/systemctl"
    # Every privileged grep (the predecessor inspection) fails with a read error.
    run env FAKE_LOG="$tmp/log" FAKE_SUDO_FAIL=grep FAKE_SUDO_FAIL_STATUS="$sudo_status" bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ]
    [ ! -e "$tmp/restarts" ] || { cat "$tmp/restarts"; false; }
    ! grep -q '/var/lib/docker/containers' "$tmp/etc/config.yaml" || { cat "$tmp/etc/config.yaml"; false; }
    grep -q '/var/lib/docker/containers' "$tmp/etc/config.yaml.bioaf-unsafe"
    [[ "$output" == *"could not be inspected"* ]] || { echo "$output"; false; }
  done
}

@test "the v2026.12.36 release leaves a v3 config alone instead of reinstalling its wildcard one" {
    tmp="$(mktemp -d)"; cloud_env "$tmp"
    run env FAKE_LOG="$tmp/log" bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -eq 0 ]
    cp "$tmp/etc/config.yaml" "$tmp/v3.before"
    old="$tmp/bioaf.old"; cp "$BATS_TEST_DIRNAME/fixtures/bioaf.v2026.12.36" "$old"
    mkdir -p "$tmp/oldrepo/installer" "$tmp/oldrepo/docker"
    for f in managed_file.sh host_prereqs.sh output.sh deployments.sh; do
        git -C "$REPO_ROOT" show "703b76ac:installer/$f" > "$tmp/oldrepo/installer/$f"
    done
    git -C "$REPO_ROOT" show 703b76ac:docker/ops-agent-config.yaml > "$tmp/oldrepo/docker/ops-agent-config.yaml"
    cp "$old" "$tmp/oldrepo/bioaf"
    sed "s|source '$BIOAF_SCRIPT'|source '$tmp/oldrepo/bioaf'|; /^cloud_identity_host()/d; /^compose_commands()/d" "$tmp/cloud.sh" > "$tmp/old-cloud.sh"
    echo 'is_gce() { return 0; }' >> "$tmp/old-cloud.sh"
    run env FAKE_LOG="$tmp/log" bash -c "source '$tmp/old-cloud.sh'; SCRIPT_DIR='$tmp/oldrepo'; ensure_cloud_logging" </dev/null
    cmp -s "$tmp/etc/config.yaml" "$tmp/v3.before" || { echo "the older release replaced the v3 config"; false; }
}

# --- One route owner for every container creation (review round 1, finding 4) ------------------------------

@test "every container creation or recreation goes through compose_up" {
    # Stale-gate recovery, key activation and key recovery used to call Compose directly and, in a fresh process,
    # recreate containers with the base file alone.
    run bash -c "awk '/^compose_up\\(\\)/,/^}/ { next } { sub(/^[[:space:]]+/, \"\") } /^(#|echo |red |yellow |green |bold )/ { next } { gsub(/\"[^\"]*\"/, \"\") } /(\\\$DC|\\\$TLS_COMPOSE|docker compose)[^|;&]* up( |\$)/ { print FILENAME \":\" FNR \": \" \$0 }' '$BIOAF_SCRIPT' '$REPO_ROOT/installer/host_maintenance_steps.sh'"
    [ "$status" -eq 0 ]
    [ -z "$output" ] || { echo "direct Compose up outside compose_up:"; echo "$output"; return 1; }
    [ "$(grep -c '^compose_up()' "$BIOAF_SCRIPT")" -eq 1 ]
}

@test "a managed host whose metadata does not answer is unverifiable, never local" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    mkdir -p "$tmp/etc/systemd"
    printf '# bioaf-managed: log-collector-unit/v1 sha256=%064d\n' 0 > "$tmp/etc/systemd/bioaf-log-collector.service"
    run env FAKE_LOG="$tmp/log" FAKE_HOST=none bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ]
    [[ "$output" == *"could not be verified"* ]]
    rm -f "$tmp/etc/systemd/bioaf-log-collector.service"
    printf '# bioaf-managed: ops-agent-config/v3 sha256=%064d sealed\n' 0 > "$tmp/etc/config.yaml"
    run env FAKE_LOG="$tmp/log" FAKE_HOST=none bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ]
    [[ "$output" == *"could not be verified"* ]]
    [ ! -e "$tmp/etc/bioaf-log-collector" ]
}

@test "a Compose project the collectors do not admit is refused before anything is installed" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    ec2_run "$tmp" FAKE_PROJECT=lab-bioaf
    [ "$status" -ne 0 ]
    [[ "$output" == *"lab-bioaf"* && "$output" == *"docker"* ]]
    [ ! -e "$tmp/etc/bioaf-log-collector/fluent-bit.conf" ] && [ ! -e "$tmp/etc/systemd/bioaf-log-collector.service" ]
}

compose_up_run() {  # compose_up_run <tmp> [env...]: compose_up -d on the EC2 host
    local tmp="$1"; shift
    run env FAKE_LOG="$tmp/log" FAKE_HOST="ec2 aws-123456789012-us-west-1" FAKE_PS_IDS="c1 c2" "$@" \
        bash -c "source '$tmp/cloud.sh'; compose_up -d" </dev/null
}

# inspect_json "id name driver installation project [option=value...]"...: docker inspect's JSON for containers
# started with the EC2 override (its options, unless an option=value replaces one, or option= removes it).
# Owner-approved change (review round 2, finding 6): the check reads the full inspection, options included.
inspect_json() {
    python3 -I - "$REPO_ROOT/installer/host_log_policy.py" "$@" <<'PY'
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("policy", sys.argv[1]); policy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(policy)
out = []
for row in sys.argv[2:]:
    cid, name, driver, installation, project, *changes = row.split()
    options = dict(policy.log_options("fluentd"))
    for change in changes:
        key, _, value = change.partition("=")
        if value: options[key] = value
        else: options.pop(key, None)
    # Compose's own labels too (review round 3, finding 6: the check reuses the collectors' admission decision).
    labels = {"com.docker.compose.project": project, policy.LABEL_SERVICE: name.split("-")[1], policy.LABEL_ONEOFF: "False"}
    if installation != "-": labels[policy.LABEL_INSTALLATION] = installation
    out.append({"Id": cid + "0" * 52, "Name": "/" + name,
                "HostConfig": {"LogConfig": {"Type": driver, "Config": options}}, "Config": {"Labels": labels}})
print(json.dumps(out))
PY
}

@test "compose_up starts with the collector's override, then requires it on every running container" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    I=aws-123456789012-us-west-1
    good="$(inspect_json "c1 docker-backend-1 fluentd $I docker" "c2 docker-nginx-1 fluentd $I docker")"
    compose_up_run "$tmp" FAKE_INSPECT="$good"
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    grep -q "^up $tmp/fake-config -f .*docker/docker-compose.logging-ec2.yml up -d$" "$tmp/log"
    grep -q '^docker inspect c1 c2$' "$tmp/log"
    for bad in "c2 docker-nginx-1 json-file $I docker" \
               "c2 docker-nginx-1 fluentd - docker" \
               "c2 docker-nginx-1 fluentd aws-999999999999-us-west-1 docker" \
               "c2 docker-nginx-1 fluentd $I other-project" \
               "c2 docker-nginx-1 fluentd $I docker mode=blocking" \
               "c2 docker-nginx-1 fluentd $I docker fluentd-address=unix:///tmp/elsewhere.sock" \
               "c2 docker-nginx-1 fluentd $I docker fluentd-buffer-limit="; do
        compose_up_run "$tmp" FAKE_INSPECT="$(inspect_json "c1 docker-backend-1 fluentd $I docker" "$bad")"
        [ "$status" -ne 0 ] || { echo "accepted: $bad"; return 1; }
        [[ "$output" == *"docker-nginx-1"* && "$output" != *"docker-backend-1"* ]]
    done
}

# Review round 2, finding 6: missing evidence is never accepted as delivery.
@test "compose_up fails when the running containers cannot be inspected" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    compose_up_run "$tmp" FAKE_INSPECT="" FAKE_INSPECT_STATUS=1
    [ "$status" -ne 0 ]
    [[ "$output" == *"could not be inspected"* ]]
}

@test "compose_up fails when a listed container is missing from the inspection" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    compose_up_run "$tmp" FAKE_INSPECT="$(inspect_json "c1 docker-backend-1 fluentd aws-123456789012-us-west-1 docker")"
    [ "$status" -ne 0 ]
    [[ "$output" == *"c2 (not inspected)"* ]]
}

@test "compose_up fails on an inspection it cannot read" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    compose_up_run "$tmp" FAKE_INSPECT="not json"
    [ "$status" -ne 0 ]
    [[ "$output" == *"could not be read"* ]]
}

@test "a genuinely empty selection after compose_up has nothing to check" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    compose_up_run "$tmp" FAKE_PS_IDS=""
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    absent '^docker inspect' "$tmp/log"
}

@test "a CloudWatch agent configuration that cannot be read is unknown, never no overlap" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    mkdir -p "$tmp/opt/amazon-cloudwatch-agent/etc"
    printf '{"logs": {}}\n' > "$tmp/opt/amazon-cloudwatch-agent/etc/readable.json"
    printf '{"logs": {"collect_list": [{"file_path": "/var/lib/docker/containers/*"}]}}\n' > "$tmp/opt/amazon-cloudwatch-agent/etc/secret.json"
    chmod 000 "$tmp/opt/amazon-cloudwatch-agent/etc/secret.json"
    run bash -c "source '$tmp/cloud.sh'; cloudwatch_agent_container_collection" </dev/null
    chmod 600 "$tmp/opt/amazon-cloudwatch-agent/etc/secret.json"
    [ "$output" = unknown ] || { echo "$output"; false; }
    chmod 000 "$tmp/opt/amazon-cloudwatch-agent/etc/secret.json"
    ec2_run "$tmp"
    chmod 600 "$tmp/opt/amazon-cloudwatch-agent/etc/secret.json"
    [ "$status" -ne 0 ]
    [ ! -e "$tmp/etc/bioaf-log-collector/fluent-bit.conf" ]
}

# Review round 8, finding 3: a privileged read that fails with sudo's status 1 is unknown, never "no match".
@test "a CloudWatch agent inspection whose privileged read fails is unknown, never no overlap" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    mkdir -p "$tmp/opt/amazon-cloudwatch-agent/etc"
    printf '{"logs": {}}\n' > "$tmp/opt/amazon-cloudwatch-agent/etc/agent.json"
    run bash -c "source '$tmp/cloud.sh'; cloudwatch_agent_container_collection" </dev/null
    [ "$output" = none ] || { echo "$output"; false; }
    printf '{"file_path": "/var/lib/docker/containers/*/*.log"}\n' > "$tmp/opt/amazon-cloudwatch-agent/etc/agent.json"
    for sudo_status in 1 2; do
        run env FAKE_SUDO_FAIL=grep FAKE_SUDO_FAIL_STATUS="$sudo_status" \
            bash -c "source '$tmp/cloud.sh'; cloudwatch_agent_container_collection" </dev/null
        [ "$output" = unknown ] || { echo "$sudo_status: $output"; false; }
    done
}

@test "compose_up starts nothing when the host's log route cannot be resolved" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    run env FAKE_LOG="$tmp/log" bash -c "source '$tmp/cloud.sh'; cloud_identity_host() { return 1; }; compose_up -d backend" </dev/null
    [ "$status" -ne 0 ]
    [[ "$output" == *"no container was started or recreated"* ]]
    absent '^up ' "$tmp/log"
}

@test "a local host's compose_up uses the base file and checks no collector" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    compose_up_run "$tmp" FAKE_HOST=none
    [ "$status" -eq 0 ] || { echo "$output"; return 1; }
    grep -q "^up $tmp/fake-config up -d$" "$tmp/log"
    absent '^docker inspect' "$tmp/log"
}

@test "stale-gate recovery starts a stopped backend only through the resolved route" {
    stale_gate_env
    printf 'BIOAF_IMAGE_TAG=v2.0.0\n' > "$tmp/.env"
    stale_route() {
        run env FAKE_LOG="$tmp/log" BIOAF_READY_TIMEOUT_SECONDS=1 FAKE_BACKEND_STATE=exited bash -c "source '$BIOAF_SCRIPT' >/dev/null
            DC='$tmp/fake-dc --env-file $tmp/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'; sleep() { :; }
            $1
            cmd_release_stale_update_gate"
    }
    stale_route "ensure_cloud_logging() { return 1; }"
    absent '^up ' "$tmp/log"
    stale_gate_env; printf 'BIOAF_IMAGE_TAG=v2.0.0\n' > "$tmp/.env"
    stale_route "ensure_cloud_logging() { DC=\"\$DC -f $tmp/docker-compose.logging-gce.yml\"; HOST_LOG_COLLECTION=none; }"
    grep -q '^up args=\[.*-f .*docker-compose.logging-gce.yml up -d backend\]' "$tmp/log"
}

@test "key activation recreates nothing when the route cannot be resolved, and uses it when it can" {
    tmp="$(mktemp -d)"; make_fake_dc "$tmp"
    activation() {
        run env FAKE_LOG="$tmp/log" FAKE_SERVICES="$INIT_SERVICES" bash -c "source '$BIOAF_SCRIPT' >/dev/null
            DC='$tmp/fake-dc --env-file $tmp/.env'; SCRIPT_DIR='$tmp'; ENV_FILE='$tmp/.env'
            wait_for_db() { :; }; deploy_lock() { :; }; get_running_version() { echo 2.0.0; }
            wait_for_backend_ready() { echo ready >> '$tmp/log'; }
            $1
            cmd_activate_encryption_keys"
    }
    activation "ensure_cloud_logging() { return 1; }"
    [ "$status" -ne 0 ]
    absent '^up ' "$tmp/log"
    rm -f "$tmp/log"
    activation "ensure_cloud_logging() { DC=\"\$DC -f $tmp/docker-compose.logging-ec2.yml\"; HOST_LOG_COLLECTION=none; }"
    [ "$status" -eq 0 ]
    grep -q '^up args=\[.*-f .*docker-compose.logging-ec2.yml up -d --no-deps --force-recreate backend notebook-gateway\]' "$tmp/log"
}

# Review round 2, finding 5: an activation cut short by the process ending (the restart never verified) is not taken
# as current by the next pass: that pass activates and verifies it, and a healthy pass after that does nothing.
@test "an Ops Agent migration cut short at its restart is activated by the next pass, then nothing more" {
    tmp="$(mktemp -d)"; cloud_env "$tmp"
    git -C "$REPO_ROOT" show 703b76ac:docker/ops-agent-config.yaml > "$tmp/v2.yaml"
    (source "$REPO_ROOT/installer/managed_file.sh"; managed_file_render ops-agent-config/v2 "$tmp/v2.yaml") > "$tmp/etc/config.yaml"
    cat > "$tmp/bin/systemctl" <<STUB
#!/bin/sh
echo "systemctl \$* \$(sed -n 1p '$tmp/etc/config.yaml' | cut -d' ' -f3)" >> "\$FAKE_LOG"
case "\$1" in
    restart) if [ -n "\${KILL_AT_RESTART:-}" ] && [ ! -e '$tmp/killed' ]; then touch '$tmp/killed'; kill -9 "\$KILL_AT_RESTART"; fi ;;
esac
exit 0
STUB
    chmod +x "$tmp/bin/systemctl"
    run env FAKE_LOG="$tmp/log" bash -c "export KILL_AT_RESTART=\$\$; source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ] && [ -e "$tmp/killed" ]
    head -1 "$tmp/etc/config.yaml" | grep -q 'ops-agent-config/v3'  # written, never verified running
    : > "$tmp/log"
    run env FAKE_LOG="$tmp/log" bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -eq 0 ] || { echo "$output"; cat "$tmp/log"; false; }
    # Owner-approved change (review round 5, finding 4): the cut-short pass is undone first, restarting the agent on
    # the safe fallback (the wildcard predecessor is never restarted), then the v3 config is activated.
    [ "$(grep -c '^systemctl restart google-cloud-ops-agent ops-agent-config/v3' "$tmp/log")" -eq 2 ]
    grep -q '^systemctl is-active --quiet google-cloud-ops-agent-fluent-bit' "$tmp/log"
    : > "$tmp/log"
    run env FAKE_LOG="$tmp/log" bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -eq 0 ]
    ! grep -qE '^systemctl restart|^engine' "$tmp/log"
}

@test "an EC2 collector install cut short at its restart is activated by the next pass, then nothing more" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    # The first restart ends the whole ./bioaf process, as a killed run would.
    sed -i.bak "s|    restart) \[ -f|    restart) if [ -n \"\\\${KILL_AT_RESTART:-}\" ] \&\& [ ! -e '$tmp/killed' ]; then touch '$tmp/killed'; kill -9 \"\\\$KILL_AT_RESTART\"; fi; [ -f|" "$tmp/bin/systemctl"
    run env FAKE_LOG="$tmp/log" FAKE_HOST="ec2 aws-123456789012-us-west-1" \
        bash -c "export KILL_AT_RESTART=\$\$; source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ] && [ -e "$tmp/killed" ] || { echo "$output"; cat "$tmp/bin/systemctl"; false; }
    [ -f "$tmp/etc/bioaf-log-collector/fluent-bit.conf" ] && [ ! -S "$tmp/run/forward.sock" ]
    : > "$tmp/log"
    ec2_run "$tmp"
    [ "$status" -eq 0 ] || { echo "$output"; cat "$tmp/log"; false; }
    [ "$(grep -c '^systemctl restart bioaf-log-collector.service' "$tmp/log")" -eq 1 ]
    [ -S "$tmp/run/forward.sock" ]
    : > "$tmp/log"
    ec2_run "$tmp"
    [ "$status" -eq 0 ]
    ! grep -qE '^systemctl (restart|daemon-reload)|--dry-run' "$tmp/log"
}

# Review round 4, finding 1: an Ops Agent migration from the wildcard config cut short at its restart, whose retry the
# engine then rejects, never leaves the wildcard predecessor in the active path: recovery puts the safe fallback back.
@test "a rejected retry after an interrupted wildcard migration leaves the safe fallback, never the wildcard" {
    tmp="$(mktemp -d)"; cloud_env "$tmp"
    git -C "$REPO_ROOT" show 703b76ac:docker/ops-agent-config.yaml > "$tmp/v2.yaml"
    (source "$REPO_ROOT/installer/managed_file.sh"; managed_file_render ops-agent-config/v2 "$tmp/v2.yaml") > "$tmp/etc/config.yaml"
    cat > "$tmp/bin/systemctl" <<STUB
#!/bin/sh
echo "systemctl \$*" >> "\$FAKE_LOG"
case "\$1" in
    restart) if [ -n "\${KILL_AT_RESTART:-}" ] && [ ! -e '$tmp/killed' ]; then touch '$tmp/killed'; kill -9 "\$KILL_AT_RESTART"; fi ;;
esac
exit 0
STUB
    chmod +x "$tmp/bin/systemctl"
    run env FAKE_LOG="$tmp/log" bash -c "export KILL_AT_RESTART=\$\$; source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ] && [ -e "$tmp/killed" ]
    # The engine rejects the candidate only (the safe fallback is a valid config): review round 5, finding 4.
    printf '#!/bin/sh\nfor a in "$@"; do [ "$prev" = -in ] && f="$a"; prev="$a"; done\necho "engine $*" >> "$FAKE_LOG"\n! grep -q bioaf_admit "$f"\n' > "$tmp/engine"
    run env FAKE_LOG="$tmp/log" bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ]
    [[ "$output" == *"invalid"* ]] || { echo "$output"; false; }
    ! grep -q '/var/lib/docker/containers' "$tmp/etc/config.yaml" || { cat "$tmp/etc/config.yaml"; false; }
    grep -q '/var/lib/docker/containers' "$tmp/etc/config.yaml.bioaf-unsafe"
}

# Review round 6, finding 2: a migration cut after its update was recorded but before its first rename; the retry
# never restarts the Ops Agent on the wildcard config, at any point.
@test "an Ops Agent migration cut before its first rename never restarts the wildcard config" {
    tmp="$(mktemp -d)"; cloud_env "$tmp"
    git -C "$REPO_ROOT" show 703b76ac:docker/ops-agent-config.yaml > "$tmp/v2.yaml"
    (source "$REPO_ROOT/installer/managed_file.sh"; managed_file_render ops-agent-config/v2 "$tmp/v2.yaml") > "$tmp/etc/config.yaml"
    cat > "$tmp/bin/systemctl" <<STUB
#!/bin/sh
echo "systemctl \$*" >> "\$FAKE_LOG"
case "\$1" in
    restart) if grep -q bioaf_admit '$tmp/etc/config.yaml'; then echo admitted; elif grep -q '/var/lib/docker/containers' '$tmp/etc/config.yaml'; then echo wildcard; else echo fallback; fi >> '$tmp/restarts' ;;
esac
exit 0
STUB
    cat > "$tmp/bin/mv" <<STUB
#!/bin/sh
case "\$2" in *.bioaf-staged) if [ -n "\${KILL_AT_MV:-}" ] && [ ! -e '$tmp/killed' ]; then touch '$tmp/killed'; kill -9 "\$KILL_AT_MV"; exit 1; fi ;; esac
exec /bin/mv "\$@"
STUB
    chmod +x "$tmp/bin/systemctl" "$tmp/bin/mv"
    run env FAKE_LOG="$tmp/log" bash -c "export KILL_AT_MV=\$\$; source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ] && [ -e "$tmp/killed" ] && [ -e "$tmp/etc/config.yaml.bioaf-activating" ]
    [ ! -e "$tmp/restarts" ]
    run env FAKE_LOG="$tmp/log" bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -eq 0 ] || { echo "$output"; cat "$tmp/restarts"; false; }
    # Every restart of the retry: the safe fallback (the pass cut short is undone), then the new config.
    [ "$(cat "$tmp/restarts")" = "$(printf 'fallback\nadmitted')" ] || { cat "$tmp/restarts"; false; }
    grep -q '/var/lib/docker/containers' "$tmp/etc/config.yaml.bioaf-unsafe"
}

# Review round 4, finding 2: a file an operator takes over after a pass was cut short is never replaced by the
# recovery of that pass, for either collector.
@test "an Ops Agent config taken over after an interrupted migration is left to the operator" {
    tmp="$(mktemp -d)"; cloud_env "$tmp"
    cp "$LEGACY_OPS_CONFIG" "$tmp/etc/config.yaml"
    cat > "$tmp/bin/systemctl" <<STUB
#!/bin/sh
echo "systemctl \$*" >> "\$FAKE_LOG"
case "\$1" in
    restart) if [ -n "\${KILL_AT_RESTART:-}" ] && [ ! -e '$tmp/killed' ]; then touch '$tmp/killed'; kill -9 "\$KILL_AT_RESTART"; fi ;;
esac
exit 0
STUB
    chmod +x "$tmp/bin/systemctl"
    run env FAKE_LOG="$tmp/log" bash -c "export KILL_AT_RESTART=\$\$; source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ] && [ -e "$tmp/killed" ]
    printf '# bioaf-managed: operator\nOPERATOR-CONFIG\n' > "$tmp/etc/config.yaml"
    run env FAKE_LOG="$tmp/log" bash -c "source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ]
    [[ "$output" == *"rollback_failed"* ]] || { echo "$output"; false; }
    grep -q OPERATOR-CONFIG "$tmp/etc/config.yaml"
    [ -e "$tmp/etc/config.yaml.bioaf-activating" ]
}

@test "an EC2 collector file taken over after an interrupted install is left to the operator" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    sed -i.bak "s|    restart) \[ -f|    restart) if [ -n \"\\\${KILL_AT_RESTART:-}\" ] \&\& [ ! -e '$tmp/killed' ]; then touch '$tmp/killed'; kill -9 \"\\\$KILL_AT_RESTART\"; fi; [ -f|" "$tmp/bin/systemctl"
    run env FAKE_LOG="$tmp/log" FAKE_HOST="ec2 aws-123456789012-us-west-1" \
        bash -c "export KILL_AT_RESTART=\$\$; source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ] && [ -e "$tmp/killed" ]
    printf '# bioaf-managed: operator\nOPERATOR-FILTER\n' > "$tmp/etc/bioaf-log-collector/fluent-bit-host.lua"
    ec2_run "$tmp"
    [ "$status" -ne 0 ]
    [[ "$output" == *"rollback_failed"* ]] || { echo "$output"; false; }
    grep -q OPERATOR-FILTER "$tmp/etc/bioaf-log-collector/fluent-bit-host.lua"
    # Nothing of the set was removed or replaced around the operator's file.
    [ -f "$tmp/etc/bioaf-log-collector/fluent-bit.conf" ] && [ -f "$tmp/etc/systemd/bioaf-log-collector.service" ]
}

# Review round 5, finding 4: a fresh EC2 collector install cut short at its restart, whose retry is then rejected, is
# stopped and removed before the recovery record is retired (the service is never left running the candidate).
# Review round 6, finding 3: stopping a rolled-back fresh collector must reach stopped state; a failure keeps the
# record (the next pass stops it again); a collector already stopped is fine.
@test "a fresh EC2 collector that cannot be stopped keeps its record, and the next pass stops it" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    sed -i.bak "s|    restart) \[ -f|    restart) if [ -n \"\\\${KILL_AT_RESTART:-}\" ] \&\& [ ! -e '$tmp/killed' ]; then touch '$tmp/killed'; kill -9 \"\\\$KILL_AT_RESTART\"; fi; [ -f|" "$tmp/bin/systemctl"
    sed -i.bak "s|    disable) rm -f|    disable) [ \"\\\${FAKE_DISABLE_STATUS:-0}\" = 0 ] \|\| exit \"\\\$FAKE_DISABLE_STATUS\"; rm -f|" "$tmp/bin/systemctl"
    run env FAKE_LOG="$tmp/log" FAKE_HOST="ec2 aws-123456789012-us-west-1" \
        bash -c "export KILL_AT_RESTART=\$\$; source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ] && [ -e "$tmp/killed" ]
    # The restart the pass died in still starts the collector (the double finishes after killing the pass).
    for _ in $(seq 50); do [ -S "$tmp/run/forward.sock" ] && break; sleep 0.1; done
    [ -S "$tmp/run/forward.sock" ]
    marker="$tmp/etc/bioaf-log-collector/fluent-bit.conf.bioaf-activating"
    # The stop fails and the collector keeps running: the rollback fails and its record is kept.
    ec2_run "$tmp" FAKE_UNIT_STATUS=1 FAKE_DISABLE_STATUS=1
    [ "$status" -ne 0 ] && [ -e "$marker" ] && [ -S "$tmp/run/forward.sock" ] || { echo "$output"; false; }
    [[ "$output" == *"could not be stopped"* ]] || { echo "$output"; false; }
    # The next pass stops it, then retires the record.
    ec2_run "$tmp" FAKE_UNIT_STATUS=1
    [ "$status" -ne 0 ] && [ ! -e "$marker" ] && [ ! -S "$tmp/run/forward.sock" ] || { echo "$output"; false; }
    [ ! -e "$tmp/etc/systemd/bioaf-log-collector.service" ]
}

# Review round 7, finding 4: a service-state query that fails is not a confirmed stop.
@test "a fresh EC2 collector whose state cannot be read after a failed stop keeps its record" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    sed -i.bak "s|    restart) \[ -f|    restart) if [ -n \"\\\${KILL_AT_RESTART:-}\" ] \&\& [ ! -e '$tmp/killed' ]; then touch '$tmp/killed'; kill -9 \"\\\$KILL_AT_RESTART\"; fi; [ -f|" "$tmp/bin/systemctl"
    sed -i.bak "s|    disable) rm -f|    disable) exit 1 ;; unused) rm -f|" "$tmp/bin/systemctl"
    sed -i.bak "s|    is-active) if|    is-active) [ -n \"\\\${FAKE_QUERY_FAILS:-}\" ] \&\& exit 1; if|" "$tmp/bin/systemctl"
    run env FAKE_LOG="$tmp/log" FAKE_HOST="ec2 aws-123456789012-us-west-1" \
        bash -c "export KILL_AT_RESTART=\$\$; source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ] && [ -e "$tmp/killed" ]
    marker="$tmp/etc/bioaf-log-collector/fluent-bit.conf.bioaf-activating"
    # The stop fails and the state query fails too: nothing confirms a stop, so the record is kept.
    ec2_run "$tmp" FAKE_UNIT_STATUS=1 FAKE_QUERY_FAILS=1
    [ "$status" -ne 0 ] && [ -e "$marker" ] || { echo "$output"; false; }
    [[ "$output" == *"rollback_failed"* ]] || { echo "$output"; false; }
}

# Review round 8, finding 5: status 3 also covers transitional states; only a settled stop retires the record.
@test "a fresh EC2 collector still activating or deactivating after a failed stop keeps its record" {
  for state in activating deactivating; do
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    sed -i.bak "s|    restart) \[ -f|    restart) if [ -n \"\\\${KILL_AT_RESTART:-}\" ] \&\& [ ! -e '$tmp/killed' ]; then touch '$tmp/killed'; kill -9 \"\\\$KILL_AT_RESTART\"; fi; [ -f|" "$tmp/bin/systemctl"
    sed -i.bak "s|    disable) rm -f|    disable) exit 1 ;; unused) rm -f|" "$tmp/bin/systemctl"
    sed -i.bak "s|    is-active) if|    is-active) [ -n \"\\\${FAKE_STATE:-}\" ] \&\& { [ \"\\\$2\" = --quiet ] \|\| echo \"\\\$FAKE_STATE\"; exit 3; }; if|" "$tmp/bin/systemctl"
    run env FAKE_LOG="$tmp/log" FAKE_HOST="ec2 aws-123456789012-us-west-1" \
        bash -c "export KILL_AT_RESTART=\$\$; source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ] && [ -e "$tmp/killed" ]
    marker="$tmp/etc/bioaf-log-collector/fluent-bit.conf.bioaf-activating"
    ec2_run "$tmp" FAKE_UNIT_STATUS=1 FAKE_STATE="$state"
    [ "$status" -ne 0 ] && [ -e "$marker" ] || { echo "$output"; false; }
    [[ "$output" == *"rollback_failed"* ]] || { echo "$output"; false; }
  done
}

@test "a fresh EC2 collector already stopped when its install is rolled back is settled though disable reports an error" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    sed -i.bak "s|    restart) \[ -f|    restart) if [ -n \"\\\${KILL_AT_RESTART:-}\" ] \&\& [ ! -e '$tmp/killed' ]; then touch '$tmp/killed'; kill -9 \"\\\$KILL_AT_RESTART\"; fi; [ -f|" "$tmp/bin/systemctl"
    sed -i.bak "s|    disable) rm -f|    disable) [ \"\\\${FAKE_DISABLE_STATUS:-0}\" = 0 ] \|\| exit \"\\\$FAKE_DISABLE_STATUS\"; rm -f|" "$tmp/bin/systemctl"
    run env FAKE_LOG="$tmp/log" FAKE_HOST="ec2 aws-123456789012-us-west-1" \
        bash -c "export KILL_AT_RESTART=\$\$; source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ] && [ -e "$tmp/killed" ]
    for _ in $(seq 50); do [ -S "$tmp/run/forward.sock" ] && break; sleep 0.1; done
    rm -f "$tmp/run/forward.sock"  # the collector it started then exited on its own
    ec2_run "$tmp" FAKE_UNIT_STATUS=1 FAKE_DISABLE_STATUS=5
    [ "$status" -ne 0 ] || { echo "$output"; false; }
    [ ! -e "$tmp/etc/bioaf-log-collector/fluent-bit.conf.bioaf-activating" ] || { echo "$output"; false; }
    [[ "$output" != *"could not be stopped"* ]]
}

@test "a fresh EC2 collector cut short, then rejected on retry, is stopped and removed" {
    tmp="$(mktemp -d)"; ec2_env "$tmp"
    sed -i.bak "s|    restart) \[ -f|    restart) if [ -n \"\\\${KILL_AT_RESTART:-}\" ] \&\& [ ! -e '$tmp/killed' ]; then touch '$tmp/killed'; kill -9 \"\\\$KILL_AT_RESTART\"; fi; [ -f|" "$tmp/bin/systemctl"
    run env FAKE_LOG="$tmp/log" FAKE_HOST="ec2 aws-123456789012-us-west-1" \
        bash -c "export KILL_AT_RESTART=\$\$; source '$tmp/cloud.sh'; ensure_cloud_logging" </dev/null
    [ "$status" -ne 0 ] && [ -e "$tmp/killed" ]
    : > "$tmp/log"
    ec2_run "$tmp" FAKE_UNIT_STATUS=1
    [ "$status" -ne 0 ]
    grep -q '^systemctl disable --now bioaf-log-collector.service' "$tmp/log" || { echo "$output"; cat "$tmp/log"; false; }
    [ ! -e "$tmp/etc/bioaf-log-collector/fluent-bit.conf" ] && [ ! -e "$tmp/etc/systemd/bioaf-log-collector.service" ]
    [ ! -e "$tmp/etc/bioaf-log-collector/fluent-bit.conf.bioaf-activating" ]
}
