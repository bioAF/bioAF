#!/usr/bin/env bash
# shellcheck shell=bash
# Optional bootstrap cloud identity for the host configuration (docker/.env). Sourced by ./bioaf.
#
# The installers write a setup prefill (flat "key: value" YAML). `./bioaf setup` copies its non-secret cloud
# identity into docker/.env before the backend first starts, so the backend knows its cloud before the database
# is available, even when instance metadata is not:
#
#   cloud_provider  -> BIOAF_CLOUD_PROVIDER   (gcp | aws)
#   aws_account_id  -> BIOAF_AWS_ACCOUNT_ID   (12 digits)
#   aws_region      -> BIOAF_AWS_REGION       (for example us-east-1)
#
# These are optional mirrors: an installation without them keeps its stored cloud (or the GCP default). The stored
# platform_config values stay authoritative once the database is available, and the prefill's own upsert into
# platform_config is unchanged. Values are validated by pattern and never evaluated or printed; an invalid value
# is skipped with a warning naming the key only. Only these three keys are read from the prefill.
#
#   cloud_identity_from_prefill <prefill>         print "NAME=value" lines for the valid identity fields
#   cloud_identity_stage <prefill> <env_file>     set those names in <env_file>, replacing earlier values

_cloud_identity_valid() {
    local key="$1" value="$2"
    case "$key" in
        cloud_provider) [[ "$value" =~ ^(gcp|aws)$ ]] ;;
        aws_account_id) [[ "$value" =~ ^[0-9]{12}$ ]] ;;
        aws_region) [[ "$value" =~ ^[a-z]{2}(-[a-z]+)+-[0-9]{1,2}$ ]] ;;
        *) return 1 ;;
    esac
}

_cloud_identity_setting() {
    case "$1" in
        cloud_provider) echo BIOAF_CLOUD_PROVIDER ;;
        aws_account_id) echo BIOAF_AWS_ACCOUNT_ID ;;
        aws_region) echo BIOAF_AWS_REGION ;;
    esac
}

cloud_identity_from_prefill() {
    local prefill="$1" line key value
    [ -f "$prefill" ] || return 0
    while IFS= read -r line || [ -n "$line" ]; do
        [[ "$line" =~ ^(cloud_provider|aws_account_id|aws_region):[[:space:]]*(.*)$ ]] || continue
        key="${BASH_REMATCH[1]}"
        value="${BASH_REMATCH[2]}"
        value="${value%%#*}"                            # trailing comment
        value="${value%"${value##*[![:space:]]}"}"      # trailing whitespace
        if [[ "$value" =~ ^\"(.*)\"$ ]] || [[ "$value" =~ ^\'(.*)\'$ ]]; then
            value="${BASH_REMATCH[1]}"
        fi
        if [ "$key" = cloud_provider ]; then
            value="$(printf '%s' "$value" | tr '[:upper:]' '[:lower:]')"
        fi
        [ -n "$value" ] || continue
        if _cloud_identity_valid "$key" "$value"; then
            printf '%s=%s\n' "$(_cloud_identity_setting "$key")" "$value"
        else
            echo "WARNING: the prefill's ${key} is not valid and was not copied to the host configuration." >&2
        fi
    done < "$prefill"
}

cloud_identity_stage() {
    local prefill="$1" env_file="$2" staged tmp name
    staged="$(cloud_identity_from_prefill "$prefill")" || return 1
    [ -n "$staged" ] || return 0
    [ -f "$env_file" ] || { (umask 077 && : > "$env_file") || return 1; }
    tmp="$(mktemp "${env_file}.identity.XXXXXX")" || return 1
    # Every line of the file except the names being set, then the new values (a later prefill write wins, as it
    # does for platform_config).
    local names
    names="$(printf '%s\n' "$staged" | cut -d= -f1 | paste -sd'|' -)"
    if ! { grep -Ev "^(${names})=" "$env_file" || true; } > "$tmp"; then
        rm -f "$tmp"
        return 1
    fi
    if [ -s "$tmp" ] && [ "$(tail -c 1 "$tmp" | wc -l)" -eq 0 ]; then
        echo "" >> "$tmp"
    fi
    printf '%s\n' "$staged" >> "$tmp"
    # Keep the file's inode, owner and private mode: rewrite in place rather than moving the temp file over it.
    if ! cat "$tmp" > "$env_file"; then
        rm -f "$tmp"
        return 1
    fi
    rm -f "$tmp"
    chmod 600 "$env_file"
    for name in $(printf '%s\n' "$staged" | cut -d= -f1); do
        echo "Staged ${name} from the setup prefill."
    done
}
