#!/usr/bin/env bash
# bioAF Installer
# Idempotent: safe to run multiple times. Preserves existing secrets and certs.
#
# Usage:
#   ./install.sh              Interactive install (prompts for values)
#   ./install.sh --help       Show usage
#   ./install.sh check-prereqs   Check prerequisites only
#   ./install.sh generate-env    Generate docker/.env (preserves existing values)
#   ./install.sh generate-certs  Generate self-signed TLS certificate

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
ENV_FILE="$SCRIPT_DIR/docker/.env"
CERTS_DIR="$SCRIPT_DIR/docker/certs"

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
red()    { printf '\033[0;31m%s\033[0m\n' "$*"; }
green()  { printf '\033[0;32m%s\033[0m\n' "$*"; }
yellow() { printf '\033[0;33m%s\033[0m\n' "$*"; }
bold()   { printf '\033[1m%s\033[0m\n' "$*"; }

# ---------------------------------------------------------------------------
# OS check -- bioAF requires a Linux host (typically a GCP VM)
# ---------------------------------------------------------------------------
check_os() {
    local os
    os="$(uname -s)"
    case "$os" in
        Darwin)
            echo ""
            red "bioAF cannot be installed on macOS."
            echo ""
            echo "bioAF requires a Linux server, typically a VM in Google Cloud."
            echo "See the installation guide for step-by-step instructions:"
            echo ""
            bold "  https://bioaf.co/docs/installation/gcp-setup/"
            echo ""
            exit 1
            ;;
        MINGW*|MSYS*|CYGWIN*|Windows_NT)
            echo ""
            red "bioAF cannot be installed on Windows."
            echo ""
            echo "bioAF requires a Linux server, typically a VM in Google Cloud."
            echo "See the installation guide for step-by-step instructions:"
            echo ""
            bold "  https://bioaf.co/docs/installation/gcp-setup/"
            echo ""
            exit 1
            ;;
    esac
}

usage() {
    bold "bioAF Installer"
    echo ""
    echo "Usage: ./install.sh [command] [options]"
    echo ""
    bold "Commands:"
    echo "  (none)            Run full interactive install"
    echo "  check-prereqs     Check that required tools are installed"
    echo "  generate-env      Generate docker/.env (preserves existing values)"
    echo "  generate-certs    Generate self-signed TLS certificate"
    echo "  prepare-letsencrypt  Install certbot + create /var/www/letsencrypt (requires sudo)"
    echo "  --help, -h        Show this usage information"
    echo ""
    bold "Options:"
    echo "  --non-interactive   Skip prompts, use generated defaults"
    echo "  --force             Regenerate secrets (WARNING: breaks existing DB)"
    echo ""
}

# The host python3 check (installer/host_prereqs.sh), loaded when a command needs it.
host_python_require() {
    # shellcheck source=installer/host_prereqs.sh
    if ! source "$SCRIPT_DIR/installer/host_prereqs.sh" 2>/dev/null; then
        red "ERROR: installer/host_prereqs.sh is missing from $SCRIPT_DIR; this checkout is incomplete." >&2
        return 1
    fi
    host_python_check
}

# Read a value from the existing .env file, or return empty string.
read_env_value() {
    local key="$1"
    if [ -f "$ENV_FILE" ]; then
        grep -E "^${key}=" "$ENV_FILE" 2>/dev/null | tail -1 | cut -d'=' -f2- || true
    fi
}

# ---------------------------------------------------------------------------
# Prerequisite checks
# ---------------------------------------------------------------------------
# _bounded_output <seconds> <command...>: the command's output, or nothing (status 124) if it has not finished
# within the limit; then it and anything it started are stopped. timeout(1) is not assumed.
_bounded_output() {
    local limit="$1" out pid ticks=0 monitor=+m status
    shift
    out="$(mktemp)" || return 1
    case $- in *m*) monitor=-m ;; esac
    set -m
    "$@" >"$out" 2>/dev/null &
    pid=$!
    set "$monitor"
    while kill -0 "$pid" 2>/dev/null; do
        if [ "$ticks" -ge $((limit * 10)) ]; then
            # The group when job control gave it one (not inside every subshell), and the process itself.
            kill -KILL -- "-$pid" 2>/dev/null
            kill -KILL "$pid" 2>/dev/null
            wait "$pid" 2>/dev/null
            rm -f "$out"
            return 124
        fi
        sleep 0.1
        ticks=$((ticks + 1))
    done
    wait "$pid"
    status=$?
    cat "$out"
    rm -f "$out"
    return "$status"
}

# first_boot_state <probe seconds>: "running" while a new cloud VM's first-boot script is still provisioning it,
# "unknown" if a probe did not answer in time, else "done". That script installs Docker and its Compose plugin
# (cloud-init user-data from install-aws.sh, the startup script from install-gcp.sh), and the worksheet tells the
# operator to run setup as soon as the VM is up.
first_boot_state() {
    local limit="$1" answer
    if command -v cloud-init >/dev/null 2>&1; then
        answer="$(_bounded_output "$limit" cloud-init status)"
        [ $? -eq 124 ] && { echo unknown; return; }
        case "$answer" in *"status: running"*) echo running; return ;; esac
    fi
    if command -v systemctl >/dev/null 2>&1; then
        answer="$(_bounded_output "$limit" systemctl is-active google-startup-scripts.service)"
        [ $? -eq 124 ] && { echo unknown; return; }
        [ "$answer" = activating ] && { echo running; return; }
    fi
    echo "done"
}

# wait_for_first_boot: sleep and check until first-boot provisioning finishes, for at most
# BIOAF_FIRST_BOOT_WAIT_SECONDS (default 900) in all, probes included: each probe is bounded by
# BIOAF_FIRST_BOOT_PROBE_SECONDS (default 10) and by the time left. A host with no provisioning in progress is
# not delayed. If it is still running (or unanswered) at the deadline, say so; the prerequisite check then
# reports what is missing.
wait_for_first_boot() {
    local limit="${BIOAF_FIRST_BOOT_WAIT_SECONDS:-900}" poll="${BIOAF_FIRST_BOOT_POLL_SECONDS:-5}"
    local probe="${BIOAF_FIRST_BOOT_PROBE_SECONDS:-10}" deadline left state announced=false
    deadline=$((SECONDS + limit))
    while :; do
        left=$((deadline - SECONDS))
        [ "$left" -lt 1 ] && left=1
        [ "$left" -lt "$probe" ] && probe="$left"
        state="$(first_boot_state "$probe")"
        [ "$state" = "done" ] && break
        if [ "$announced" = false ]; then
            echo "Waiting for this server's first-boot setup to finish installing Docker (up to $limit seconds)..."
            announced=true
        fi
        if [ "$SECONDS" -ge "$deadline" ]; then
            yellow "This server's first-boot setup is still running after $limit seconds."
            echo "If a prerequisite is reported missing below, wait a few minutes and run setup again."
            echo ""
            return 0
        fi
        sleep "$poll"
    done
    if [ "$announced" = true ]; then
        green "First-boot setup finished."
        echo ""
    fi
}

check_prereqs() {
    check_os
    wait_for_first_boot

    local missing=0

    bold "Checking prerequisites..."
    echo ""

    # Docker
    if command -v docker &>/dev/null; then
        green "  docker ......... $(docker --version 2>/dev/null | head -1)"
    else
        red "  docker ......... NOT FOUND"
        missing=1
    fi

    # Docker Compose (v2 plugin)
    if docker compose version &>/dev/null 2>&1; then
        green "  docker compose . $(docker compose version 2>/dev/null | head -1)"
    else
        red "  docker compose . NOT FOUND"
        missing=1
    fi

    # Git
    if command -v git &>/dev/null; then
        green "  git ............ $(git --version 2>/dev/null)"
    else
        red "  git ............ NOT FOUND"
        missing=1
    fi

    # openssl (for secret and cert generation)
    if command -v openssl &>/dev/null; then
        green "  openssl ........ $(openssl version 2>/dev/null | head -1)"
    else
        red "  openssl ........ NOT FOUND"
        missing=1
    fi

    # python3 on the host: ./bioaf and the update agent run it (not the backend container's).
    if host_python_require; then
        green "  python3 ........ Python $HOST_PYTHON_VERSION"
    else
        red "  python3 ........ NOT USABLE (see above)"
        missing=1
    fi

    echo ""

    if [ "$missing" -ne 0 ]; then
        red "Some prerequisites are missing. Please install them before continuing."
        return 1
    fi

    # Check Docker socket permissions (catches the "usermod but no re-login" case)
    if ! docker info &>/dev/null; then
        echo ""
        red "Docker is installed but your user cannot connect to it."
        echo "Add yourself to the docker group, then try again:"
        bold "  sudo usermod -aG docker \$USER && newgrp docker"
        echo ""
        return 1
    fi

    green "All prerequisites satisfied."
    return 0
}

# ---------------------------------------------------------------------------
# TLS certificate generation
# ---------------------------------------------------------------------------
generate_certs() {
    local force=false
    for arg in "$@"; do
        case "$arg" in
            --force) force=true ;;
        esac
    done

    mkdir -p "$CERTS_DIR"

    # Ensure the current user can write to the certs directory
    if [ ! -w "$CERTS_DIR" ]; then
        red "ERROR: Cannot write to $CERTS_DIR (owned by $(stat -c '%U' "$CERTS_DIR" 2>/dev/null || stat -f '%Su' "$CERTS_DIR"))."
        red "Fix with: sudo chown -R \$(whoami) $CERTS_DIR"
        return 1
    fi

    if [ -f "$CERTS_DIR/tls.crt" ] && [ -f "$CERTS_DIR/tls.key" ] && [ "$force" = false ]; then
        green "TLS certificates already exist at docker/certs/. Skipping."
        return 0
    fi

    bold "Generating self-signed TLS certificate..."

    # Try with -addext first (OpenSSL 1.1.1+), fall back without it for
    # older versions that do not support the flag.
    if ! openssl req -x509 -newkey rsa:2048 -nodes \
        -keyout "$CERTS_DIR/tls.key" \
        -out "$CERTS_DIR/tls.crt" \
        -days 365 \
        -subj "/CN=bioaf-local" \
        -addext "subjectAltName=DNS:localhost,IP:127.0.0.1" \
        2>&1; then

        yellow "Retrying without -addext (older OpenSSL)..."
        openssl req -x509 -newkey rsa:2048 -nodes \
            -keyout "$CERTS_DIR/tls.key" \
            -out "$CERTS_DIR/tls.crt" \
            -days 365 \
            -subj "/CN=bioaf-local" \
            2>&1
    fi

    # Verify the files were actually created
    if [ ! -f "$CERTS_DIR/tls.crt" ] || [ ! -f "$CERTS_DIR/tls.key" ]; then
        red "ERROR: Certificate generation failed. Check openssl output above."
        return 1
    fi

    chmod 600 "$CERTS_DIR/tls.key"
    chmod 644 "$CERTS_DIR/tls.crt"

    green "Self-signed certificate generated at docker/certs/"
    yellow "Browsers will show a security warning for self-signed certificates."
    yellow "For trusted certificates, replace with Let's Encrypt or your CA's cert."
    return 0
}

# ---------------------------------------------------------------------------
# .env generation (idempotent -- preserves existing values)
# ---------------------------------------------------------------------------
generate_env() {
    local non_interactive=false
    local force=false

    for arg in "$@"; do
        case "$arg" in
            --non-interactive) non_interactive=true ;;
            --force)           force=true ;;
        esac
    done

    # Replacing secrets ends with a python3-backed check for the old database volume; check python3
    # first, so a host without it keeps its secrets instead of losing that warning.
    if [ "$force" = true ]; then
        host_python_require || return 1
    fi

    mkdir -p "$(dirname "$ENV_FILE")"

    # Read existing values (empty string if not set)
    local existing_pg_user existing_pg_password existing_pg_db
    local existing_secret_key existing_environment existing_encryption_keys
    existing_pg_user=$(read_env_value "POSTGRES_USER")
    existing_pg_password=$(read_env_value "POSTGRES_PASSWORD")
    existing_pg_db=$(read_env_value "POSTGRES_DB")
    existing_secret_key=$(read_env_value "SECRET_KEY")
    existing_environment=$(read_env_value "BIOAF_ENVIRONMENT")
    existing_encryption_keys=$(read_env_value "BIOAF_ENCRYPTION_KEYS")
    # Optional bootstrap cloud identity staged from the setup prefill (installer/cloud_identity.sh): kept as is.
    local existing_cloud_provider existing_aws_account_id existing_aws_region identity_section=""
    existing_cloud_provider=$(read_env_value "BIOAF_CLOUD_PROVIDER")
    existing_aws_account_id=$(read_env_value "BIOAF_AWS_ACCOUNT_ID")
    existing_aws_region=$(read_env_value "BIOAF_AWS_REGION")
    if [ -n "$existing_cloud_provider$existing_aws_account_id$existing_aws_region" ]; then
        identity_section=$'\n# Cloud identity (optional; staged from the setup prefill, the stored configuration stays authoritative)'
        [ -n "$existing_cloud_provider" ] && identity_section+=$'\n'"BIOAF_CLOUD_PROVIDER=$existing_cloud_provider"
        [ -n "$existing_aws_account_id" ] && identity_section+=$'\n'"BIOAF_AWS_ACCOUNT_ID=$existing_aws_account_id"
        [ -n "$existing_aws_region" ] && identity_section+=$'\n'"BIOAF_AWS_REGION=$existing_aws_region"
    fi

    # Every other setting in the existing file (BIOAF_LOG_DELIVERY, the BIOAF_IMAGE_TAG pin, anything the operator
    # added) is kept verbatim, exactly as written (review round 12, finding 2): a refresh never changes the delivery
    # route, normalizes or discards a value the backend or ./bioaf still has to judge, or drops the image pin.
    local kept_section="" kept_line kept_key
    if [ -f "$ENV_FILE" ]; then
        while IFS= read -r kept_line || [ -n "$kept_line" ]; do
            case "$kept_line" in '' | '#'*) continue ;; esac
            kept_key="${kept_line%%=*}"; kept_key="${kept_key#export }"; kept_key="${kept_key//[[:space:]]/}"
            case "$kept_key" in
                POSTGRES_USER | POSTGRES_PASSWORD | POSTGRES_DB | DATABASE_URL | SECRET_KEY | BIOAF_ENCRYPTION_KEYS \
                    | BIOAF_EDGE_TOKEN | BIOAF_ENVIRONMENT | BIOAF_CLOUD_PROVIDER | BIOAF_AWS_ACCOUNT_ID | BIOAF_AWS_REGION) ;;
                *) kept_section+=$'\n'"$kept_line" ;;
            esac
        done < "$ENV_FILE"
        [ -z "$kept_section" ] || kept_section=$'\n# Kept from the previous docker/.env'"$kept_section"
    fi

    # Determine values: keep existing unless --force or missing
    local pg_user pg_password pg_db secret_key environment encryption_keys

    # Fernet key = urlsafe-base64(32 random bytes). Same primitive as
    # cryptography.Fernet.generate_key(), implemented with openssl so the
    # installer needs no third-party Python package (python3-cryptography or
    # any other). The host python3 itself is a prerequisite (check_prereqs,
    # installer/host_prereqs.sh): ./bioaf and the update agent use it, and
    # --force uses it for the stale-volume warning below.
    local fernet_gen='openssl rand -base64 32 | tr "+/" "-_" | tr -d "\n"'

    # The keyring comes from the shared bootstrap when python3 is here (keyring_file.py select): the persisted
    # ring, a new one only for a fresh file (no docker/.env yet) or a replacement under --force, and otherwise an
    # empty entry that backend-init fills only with database evidence; it refuses a missing entry on an
    # installation that had a keyring. Without python3 (a standalone install.sh), the same rules via openssl.
    local select_keys=false
    if command -v python3 >/dev/null 2>&1 && [ -f "$KEYRING_HELPER" ]; then
        select_keys=true
    fi
    if [ "$select_keys" = false ] && [ "$force" = false ] && [ -z "$existing_encryption_keys" ] \
        && [ -e "$KEYRING_STATE_DIR/initialized" ]; then
        red "BIOAF_ENCRYPTION_KEYS is missing from $ENV_FILE, but this installation has had a keyring."
        red "Restore it from your key backup, or rerun with --force to replace every secret deliberately."
        return 1
    fi

    if [ "$force" = true ]; then
        pg_password=$(openssl rand -hex 16)
        secret_key=$(openssl rand -hex 32)
        if [ "$select_keys" = true ]; then
            encryption_keys=$(python3 -I "$KEYRING_HELPER" select --env-file "$ENV_FILE" --force) || return 1
        else
            encryption_keys=$(eval "$fernet_gen")
        fi
        yellow "Regenerated secrets. If the database volume still has the old"
        yellow "password, you must remove it before starting."
        yellow "BIOAF_ENCRYPTION_KEYS was also regenerated. Encrypted columns"
        yellow "in the existing DB will no longer be readable. Restore from a"
        yellow "backup that matches the new key, or wipe the volume."
    else
        pg_password="${existing_pg_password:-$(openssl rand -hex 16)}"
        secret_key="${existing_secret_key:-$(openssl rand -hex 32)}"
        if [ "$select_keys" = true ]; then
            encryption_keys=$(python3 -I "$KEYRING_HELPER" select --env-file "$ENV_FILE") || return 1
        elif [ -n "$existing_encryption_keys" ]; then
            encryption_keys="$existing_encryption_keys"
        elif [ -e "$ENV_FILE" ]; then
            # An existing configuration without a keyring: left empty for backend-init's database check, as above.
            encryption_keys=""
            yellow "BIOAF_ENCRYPTION_KEYS is not set in the existing $ENV_FILE; it is left empty for backend-init."
        else
            encryption_keys=$(eval "$fernet_gen")
        fi
    fi

    environment="${existing_environment:-production}"

    if [ "$non_interactive" = true ]; then
        pg_user="${existing_pg_user:-bioaf}"
        pg_db="${existing_pg_db:-bioaf}"
    else
        if [ -n "$existing_pg_user" ] && [ "$force" = false ]; then
            # Existing config, not forcing -- preserve silently
            pg_user="$existing_pg_user"
            pg_db="${existing_pg_db:-bioaf}"
        else
            echo ""
            bold "Generating environment configuration..."
            echo ""
            echo "Press Enter to accept defaults."
            echo ""

            read -rp "PostgreSQL user [${existing_pg_user:-bioaf}]: " pg_user
            pg_user=${pg_user:-${existing_pg_user:-bioaf}}

            read -rp "PostgreSQL database [${existing_pg_db:-bioaf}]: " pg_db
            pg_db=${pg_db:-${existing_pg_db:-bioaf}}
        fi
    fi

    # Private to the operator (plan 05C): it holds the database password, the JWT secret and the keyring. chmod
    # also tightens a file an earlier release created more openly; cat > keeps the inode and owner.
    (umask 077 && : >> "$ENV_FILE") && chmod 600 "$ENV_FILE"
    cat > "$ENV_FILE" <<ENVEOF
# Generated by bioAF installer on $(date -u +"%Y-%m-%dT%H:%M:%SZ")
# PostgreSQL
POSTGRES_USER=$pg_user
POSTGRES_PASSWORD=$pg_password
POSTGRES_DB=$pg_db

# Backend
DATABASE_URL=postgresql+asyncpg://${pg_user}:${pg_password}@db:5432/${pg_db}
SECRET_KEY=$secret_key

# Data-at-rest encryption (Fernet). Comma-separated keys; the first key is
# the primary writer, all keys are accepted readers (so rotation can prepend
# a new key while the old one still reads legacy rows).
# LOSING THIS VALUE LOSES THE DATA -- back it up alongside the DB dump.
BIOAF_ENCRYPTION_KEYS=$encryption_keys

# Edge token: nginx adds it to API requests so the backend can trust the address nginx saw.
BIOAF_EDGE_TOKEN=$(openssl rand -hex 32)

# Environment
BIOAF_ENVIRONMENT=$environment
ENVEOF
    if [ -n "$identity_section" ]; then
        printf '%s\n' "$identity_section" >> "$ENV_FILE"
    fi
    if [ -n "$kept_section" ]; then
        printf '%s\n' "$kept_section" >> "$ENV_FILE"
    fi

    green "Environment file written to docker/.env"

    # Warn about stale database volume when regenerating secrets
    if [ "$force" = true ] && command -v docker &>/dev/null; then
        local compose_file="$SCRIPT_DIR/docker/docker-compose.yml"
        if [ -f "$compose_file" ]; then
            local dc="docker compose -f $compose_file --env-file $ENV_FILE"
            local vol_name
            vol_name=$($dc config --format json 2>/dev/null | python3 -c "
import sys, json
cfg = json.load(sys.stdin)
for v in cfg.get('volumes', {}).values():
    print(v.get('name', ''))
    break
" 2>/dev/null || echo "")

            if [ -n "$vol_name" ] && docker volume inspect "$vol_name" > /dev/null 2>&1; then
                echo ""
                yellow "WARNING: Database volume '$vol_name' exists from a previous install."
                yellow "The old volume has a different password baked in."
                yellow "Run './bioaf stop && docker volume rm $vol_name' before starting,"
                yellow "or use './bioaf setup' which handles this automatically."
            fi
        fi
    fi

    return 0
}

# ---------------------------------------------------------------------------
# The update hook (ensure-encryption-key): every updater since v0.13.1 runs this release's copy after checking
# out the target and before restarting anything. It validates docker/.env's keyring and leaves a missing one to
# backend-init (ensure_encryption_key_in_env below), prepares host log collection and the update agent, then has
# the target's backend-init project the keyring (prepare_backend_init_for_update).
# ---------------------------------------------------------------------------
prepare_host_log_collection() {
    # Every ./bioaf update since v0.13.1 runs this release's `install.sh ensure-encryption-key`
    # after checking out the release and before restarting the services, and stops the update if
    # it fails. It is the one point where an older updater runs this release's code before the new
    # services start, so it is where an older updater's update installs this release's host log
    # collection (plan 22, plan step 12). An updater that reconciles collection itself declares it in
    # BIOAF_HOST_LOG_COLLECTION (caller-v2; see older_log_caller_in_progress for "caller").
    # Off a verified cloud host, and in direct delivery, ./bioaf installs nothing.
    case "${BIOAF_HOST_LOG_COLLECTION:-}" in
        caller | caller-v2) return 0 ;;
    esac
    [ -f "$SCRIPT_DIR/bioaf" ] || return 0
    bash "$SCRIPT_DIR/bioaf" ensure-cloud-logging
}

older_log_caller_in_progress() {
    # True when a gate-aware updater from before plan step 12 (it declares BIOAF_HOST_LOG_COLLECTION=caller;
    # v2026.12.36 and earlier) runs this hook on a host whose stdout delivery needs this release's managed
    # collection. Such an updater reconciles with the code it started with and restarts with its own fixed
    # Compose files, so it can apply neither the collector nor the services' logging override. Direct delivery
    # and hosts without managed collection are compatible and continue.
    [ "${BIOAF_HOST_LOG_COLLECTION:-}" = caller ] || return 1
    [ -f "$SCRIPT_DIR/bioaf" ] || return 1
    local mode
    if ! mode=$(bash "$SCRIPT_DIR/bioaf" host-log-collection-mode); then
        # Unverifiable: stop the older updater the same way, so nothing changes; the retry reports why.
        return 0
    fi
    case "$mode" in gce\ * | ec2\ *) return 0 ;; esac
    return 1
}

prepare_update_agent() {
    # The same hook point delivers this release's update-agent unit and agent code (plan 23), for any
    # updater: ./bioaf reconciles the unit and restarts the agent, deferring the restart until the
    # agent is idle when the agent itself is running this update. The services do not depend on the
    # agent, so a failure is reported and the update continues.
    [ -f "$SCRIPT_DIR/bioaf" ] || return 0
    if ! bash "$SCRIPT_DIR/bioaf" ensure-update-agent; then
        yellow "The update agent could not be brought to this release; the update continues."
        yellow "Run ./bioaf start on the host to see why and retry."
    fi
    return 0
}

prepare_host_maintenance() {
    # The same hook point brings this release's host maintenance (dec-sec step 00) to any updater past the
    # first-update gate: automatic security-update policy where bioAF owns it, and a fresh host status for
    # the backend. It never upgrades the operating system or reboots. Serving does not depend on it, so a
    # failure is reported and the update continues.
    [ -f "$SCRIPT_DIR/bioaf" ] || return 0
    if ! bash "$SCRIPT_DIR/bioaf" ensure-host-maintenance; then
        yellow "Host maintenance could not be brought to this release; the update continues."
        yellow "bioAF shows what is missing under Settings > Host Maintenance."
    fi
    return 0
}

# ---------------------------------------------------------------------------
# One-time updater preparation (plan 03A first-update gate).
#
# Every supported updater since v0.13.0 checks out the target release, records step
# ensure_encryption_key in update-status/current.json, and runs this release's
# `install.sh ensure-encryption-key` before it pins or restarts anything. An older updater cannot
# check whether Work Nodes launched by the running backend would lose their in-memory sync keys, so
# it must not replace that backend. When the caller has not declared the gate-aware contract
# (BIOAF_UPDATE_GATE=caller, set by this release's ./bioaf update), this hook prepares only the host
# update agent, records the host-owned outcome in host-state/, and refuses before the environment
# file, image pin or containers change. The operator retries; the retry runs the new updater.
# ---------------------------------------------------------------------------
PREPARED_UPDATE_MESSAGE="The update helper is ready. bioAF and your work nodes are still running. Retry the update to continue."

older_updater_in_progress() {
    # True when an update that has not declared the gate-aware contract is running this hook.
    [ "${BIOAF_UPDATE_GATE:-}" = caller ] && return 1
    [ -f "$SCRIPT_DIR/bioaf" ] && [ -f "$SCRIPT_DIR/scripts/update_host_io.py" ] || return 1
    local fields status step
    fields=$(python3 -I "$SCRIPT_DIR/scripts/update_host_io.py" read-status-fields "$SCRIPT_DIR" 2>/dev/null) || return 1
    IFS=$'\t' read -r status step _ _ <<< "$fields"
    [ "$status" = in_progress ] && [ "$step" = ensure_encryption_key ]
}

prepare_for_gated_update() {
    # Prepare only the host update agent, record the outcome, then refuse. Never returns success.
    # $1, when given, says why this pass only prepares (default: the Work Node gate).
    local fields from target host_io="$SCRIPT_DIR/scripts/update_host_io.py"
    local reason="${1:-This release checks running work nodes before it replaces bioAF.}"
    fields=$(python3 -I "$host_io" read-status-fields "$SCRIPT_DIR" 2>/dev/null) || fields=""
    IFS=$'\t' read -r _ _ from target <<< "$fields"
    [ "$from" = - ] && from=""
    [ "$target" = - ] && target=""
    yellow "$reason Preparing the update helper first;"
    yellow "nothing else is changed on this pass."
    if bash "$SCRIPT_DIR/bioaf" ensure-update-agent; then
        if [ -n "$from" ] && [ -n "$target" ]; then
            python3 -I "$host_io" record-preparation "$SCRIPT_DIR" "$target" "$from" prepared \
                || yellow "The preparation could not be recorded; the update page may show the older updater's message."
        fi
        green "$PREPARED_UPDATE_MESSAGE"
        exit 3
    fi
    if [ -n "$from" ] && [ -n "$target" ]; then
        python3 -I "$host_io" record-preparation "$SCRIPT_DIR" "$target" "$from" failed || true
    fi
    red "The update helper could not be prepared. bioAF and your work nodes are still running unchanged."
    red "Run ./bioaf start on the host to see why, then retry the update."
    exit 1
}

KEYRING_HELPER="$SCRIPT_DIR/backend/app/platform/keyring_file.py"
KEYRING_STATE_DIR="$SCRIPT_DIR/docker/.bioaf-keyring"

ensure_encryption_key_in_env() {
    # The host side of the shared keyring bootstrap (backend/app/platform/keyring_file.py). It never generates a
    # key for an existing docker/.env: a missing entry is left to backend-init, which generates one only for a
    # fresh installation or a verified upgrade from before encryption (database evidence), and which refuses an
    # installation that had a keyring. A present keyring is validated and the installation recorded as keyed.
    if [ ! -f "$ENV_FILE" ]; then
        # Nothing to amend; generate-env hasn't been run. Not an error.
        return 0
    fi

    local existing
    existing=$(read_env_value "BIOAF_ENCRYPTION_KEYS")
    if [ -z "$existing" ]; then
        if [ -e "$KEYRING_STATE_DIR/initialized" ]; then
            red "BIOAF_ENCRYPTION_KEYS is missing from $ENV_FILE, but this installation has had a keyring."
            red "A new key would make existing encrypted data unreadable. Restore the entry from your key backup"
            red "(decisions/ADR-047-data-at-rest-encryption.md), then retry."
            return 1
        fi
        yellow "BIOAF_ENCRYPTION_KEYS is not set in $ENV_FILE yet. backend-init generates it on the next start only"
        yellow "for a fresh installation or an upgrade from before encryption keys existed."
        return 0
    fi
    if command -v python3 >/dev/null 2>&1 && [ -f "$KEYRING_HELPER" ]; then
        python3 -I "$KEYRING_HELPER" check --env-file "$ENV_FILE" || return 1
    fi
    return 0
}

prepare_backend_init_for_update() {
    # During an update (every updater runs this hook after checking out the target and before its one-off
    # backend checks), project the keyring with the target's backend-init, so those checks and the new backend
    # read it. Outside an update this does nothing: ./bioaf start prepares before it starts services.
    # This release's updater (caller-v2) prepares the keyring itself, inside its own verified operation, so the
    # host log route and installation it verified are the ones preparation uses (review round 13, finding 1); an
    # older updater still gets its preparation here.
    [ "${BIOAF_HOST_LOG_COLLECTION:-}" = caller-v2 ] && return 0
    [ -f "$SCRIPT_DIR/bioaf" ] && [ -f "$SCRIPT_DIR/scripts/update_host_io.py" ] || return 0
    local fields status step target
    fields=$(python3 -I "$SCRIPT_DIR/scripts/update_host_io.py" read-status-fields "$SCRIPT_DIR" 2>/dev/null) || return 0
    IFS=$'\t' read -r status step _ target <<< "$fields"
    [ "$status" = in_progress ] && [ "$step" = ensure_encryption_key ] && [ -n "$target" ] && [ "$target" != - ] || return 0
    bash "$SCRIPT_DIR/bioaf" prepare-backend-init "v${target#v}"
}

ensure_edge_token_in_env() {
    # Plan 03B: the token nginx adds to API requests so the backend can trust the peer address nginx
    # observed (Use this computer's address). Appended once, never rewritten; no token means the
    # backend simply never trusts an address.
    [ -f "$ENV_FILE" ] || return 0
    [ -n "$(read_env_value "BIOAF_EDGE_TOKEN")" ] && return 0
    command -v openssl >/dev/null 2>&1 || { yellow "openssl is not available; the edge token was not added."; return 0; }
    local token
    token=$(openssl rand -hex 32)
    if grep -qE "^BIOAF_EDGE_TOKEN=" "$ENV_FILE"; then
        sed -i.bak "s|^BIOAF_EDGE_TOKEN=.*$|BIOAF_EDGE_TOKEN=${token}|" "$ENV_FILE"
        rm -f "${ENV_FILE}.bak"
    else
        if [ -s "$ENV_FILE" ] && [ "$(tail -c 1 "$ENV_FILE" | wc -l | tr -d ' ')" = "0" ]; then
            printf '\n' >> "$ENV_FILE"
        fi
        printf '\n# Edge token (added by an update; plan 03B).\nBIOAF_EDGE_TOKEN=%s\n' "$token" >> "$ENV_FILE"
    fi
}

# ---------------------------------------------------------------------------
# Let's Encrypt prerequisites (certbot + webroot dir)
# ---------------------------------------------------------------------------
# Idempotent: skips work if both certbot and the webroot are already present.
# The webroot dir is mounted into the nginx container by docker-compose so
# nginx can serve /.well-known/acme-challenge/ over HTTP. install-gcp.sh's
# VM startup script runs the same steps; this function exists for operators
# who installed bioAF on an existing Linux server.
prepare_letsencrypt() {
    local missing_certbot=false
    local missing_webroot=false

    if ! command -v certbot &>/dev/null; then
        missing_certbot=true
    fi

    if [ ! -d "/var/www/letsencrypt" ]; then
        missing_webroot=true
    fi

    if [ "$missing_certbot" = false ] && [ "$missing_webroot" = false ]; then
        green "Let's Encrypt prerequisites already in place (certbot + /var/www/letsencrypt)."
        return 0
    fi

    bold "Preparing Let's Encrypt prerequisites..."

    if [ "$missing_certbot" = true ]; then
        if ! command -v apt-get &>/dev/null; then
            yellow "  certbot is missing and this is not a Debian/Ubuntu host."
            yellow "  Install certbot for your distribution before running the cert flow."
        else
            echo "  Installing certbot via apt-get (requires sudo)..."
            if ! sudo apt-get update -qq || ! sudo apt-get install -y -qq certbot; then
                red "  Failed to install certbot. Install it manually, then re-run."
                return 1
            fi
            green "  certbot installed."
        fi
    fi

    if [ "$missing_webroot" = true ]; then
        echo "  Creating /var/www/letsencrypt (requires sudo)..."
        if ! sudo mkdir -p /var/www/letsencrypt || ! sudo chmod 755 /var/www /var/www/letsencrypt; then
            red "  Failed to create /var/www/letsencrypt. Create it manually, then re-run."
            return 1
        fi
        green "  Webroot /var/www/letsencrypt created."
    fi

    return 0
}

# ---------------------------------------------------------------------------
# Full install
# ---------------------------------------------------------------------------
full_install() {
    local non_interactive=false
    local force=false
    local quiet=false

    for arg in "$@"; do
        case "$arg" in
            --non-interactive) non_interactive=true ;;
            --force)           force=true ;;
            --quiet)           quiet=true ;;
        esac
    done

    bold "=== bioAF Installer ==="
    echo ""

    # Step 1: Prerequisites (includes OS check)
    check_prereqs || exit 1
    echo ""

    # Step 2: Generate .env (idempotent)
    local env_args=()
    [ "$non_interactive" = true ] && env_args+=(--non-interactive)
    [ "$force" = true ] && env_args+=(--force)
    generate_env "${env_args[@]}" || exit 1
    echo ""

    # Step 3: Generate TLS certs (idempotent)
    generate_certs || exit 1
    echo ""

    # Step 4: Prepare Let's Encrypt prerequisites on the host so the
    # Settings -> Networking cert flow works without manual setup later.
    # Best-effort: failures here do not abort the install.
    prepare_letsencrypt || yellow "Skipping Let's Encrypt prep; you can run './install.sh prepare-letsencrypt' later."
    echo ""

    # Step 5: Show next steps (skip when called from ./bioaf setup)
    if [ "$quiet" = false ]; then
        bold "=== Installation Complete ==="
        echo ""
        echo "Next steps:"
        echo "  1. Review docker/.env and adjust if needed"
        echo "  2. Run './bioaf setup' to build, migrate, and create your admin account"
        echo ""
        echo "Or run individual commands:"
        echo "  ./bioaf build      Build container images"
        echo "  ./bioaf start      Start all services"
        echo "  ./bioaf migrate    Run database migrations"
        echo "  ./bioaf status     Check service status"
        echo "  ./bioaf help       Show all commands"
        echo ""
    fi
}

# ---------------------------------------------------------------------------
# Dispatch
# ---------------------------------------------------------------------------
command="${1:-}"

case "$command" in
    check-prereqs)
        shift
        check_prereqs
        ;;
    generate-env)
        shift
        generate_env "$@"
        ;;
    generate-certs)
        shift
        generate_certs "$@"
        ;;
    prepare-letsencrypt)
        shift
        prepare_letsencrypt "$@"
        ;;
    ensure-encryption-key)
        shift
        # The ./bioaf host hooks below run python3; check it before the env file changes.
        if [ -f "$SCRIPT_DIR/bioaf" ]; then
            host_python_require || exit 1
        fi
        # An older, ungated updater gets the one-time preparation pass and stops here, before the
        # environment file changes (see prepare_for_gated_update).
        if older_updater_in_progress; then
            prepare_for_gated_update
        fi
        # A gate-aware updater from before host log collection gets the same one-time pass where that collection
        # applies, also before the environment file changes; the retry runs this release's updater.
        if older_log_caller_in_progress; then
            prepare_for_gated_update "This release collects this host's logs with its own updater."
        fi
        ensure_encryption_key_in_env "$@" || exit 1
        # This release's updater also brings an older env file the edge token (plan 03B).
        [ "${BIOAF_UPDATE_GATE:-}" = caller ] && ensure_edge_token_in_env
        prepare_host_log_collection
        prepare_update_agent
        prepare_host_maintenance
        # Last: the keyring projection for the target's backend-init (plan 05C). A failure stops the update
        # before the updater's checks, pin or restart; the running services are unchanged.
        prepare_backend_init_for_update || { red "backend-init could not prepare the target release (above)."; exit 1; }
        ;;
    --help|-h)
        usage
        ;;
    "")
        shift 2>/dev/null || true
        full_install "$@"
        ;;
    *)
        # Pass-through flags for full install (e.g., --non-interactive)
        full_install "$@"
        ;;
esac
