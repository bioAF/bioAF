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
    # Atomic: the new file is built and checked beside docker/.env, then renamed over it. Any failure (a full disk,
    # a failed filter, a failed rename) leaves the existing file byte-identical, so its secrets are never at risk.
    # The rename replaces the inode, as ./bioaf's image-tag pin does; setup recreates the services after staging.
    local prefill="$1" env_file="$2" staged tmp names name kept expected
    staged="$(cloud_identity_from_prefill "$prefill")" || return 1
    [ -n "$staged" ] || return 0
    [ -d "$(dirname "$env_file")" ] || return 1
    names="$(builtin printf '%s\n' "$staged" | cut -d= -f1 | paste -sd'|' -)" || return 1
    tmp="$(mktemp "${env_file}.identity.XXXXXX")" || return 1
    if [ -f "$env_file" ]; then
        # Every line except the names being set (a later prefill write wins, as it does for platform_config).
        if ! awk -v names="^(${names})=" '$0 !~ names { print }' "$env_file" > "$tmp"; then
            rm -f "$tmp"
            return 1
        fi
        expected="$(awk -v names="^(${names})=" '$0 !~ names { n++ } END { print n + 0 }' "$env_file")" || expected=-1
        kept="$(awk 'END { print NR }' "$tmp")" || kept=-2
        if [ "$kept" != "$expected" ]; then
            rm -f "$tmp"
            return 1
        fi
    fi
    if ! builtin printf '%s\n' "$staged" >> "$tmp" || ! chmod 600 "$tmp" || ! mv -f "$tmp" "$env_file"; then
        rm -f "$tmp"
        return 1
    fi
    for name in $(builtin printf '%s\n' "$staged" | cut -d= -f1); do
        echo "Staged ${name} from the setup prefill."
    done
}

# ---------------------------------------------------------------------------
# The verified host a managed log collector is bound to (plan step 12).
#
#   cloud_identity_host <env_file>    print "gce gcp-<project>", "ec2 aws-<account>-<region>" or "none"
#
# GCE is identified by its metadata project, EC2 by its IMDSv2 instance identity document; every metadata request
# is bounded (2 s). docker/.env's identity mirrors (BIOAF_CLOUD_PROVIDER, BIOAF_AWS_ACCOUNT_ID, BIOAF_AWS_REGION),
# when set, must agree with the host: a contradiction or an incomplete answer fails (reason on stderr) and
# authorizes no collection, and so does a host configured for a cloud whose metadata does not answer. A host that
# is neither, and configures no cloud, collects nothing. The application's own stored cloud is not
# read or changed here.
# ---------------------------------------------------------------------------
CLOUD_IDENTITY_METADATA="${CLOUD_IDENTITY_METADATA:-http://169.254.169.254}"

_cloud_identity_env() {  # _cloud_identity_env <env_file> <NAME>: the last value set, or empty
    [ -f "$1" ] || return 0
    awk -F= -v name="$2" '$1 == name { sub(/^[^=]*=/, ""); value = $0 } END { print value }' "$1"
}

cloud_identity_host() {
    local env_file="$1" configured account region project token document
    configured="$(_cloud_identity_env "$env_file" BIOAF_CLOUD_PROVIDER | tr '[:upper:]' '[:lower:]')"
    if project="$(curl -sf -m 2 -H "Metadata-Flavor: Google" \
        "${CLOUD_IDENTITY_METADATA}/computeMetadata/v1/project/project-id" 2>/dev/null)"; then
        if [ -n "$configured" ] && [ "$configured" != gcp ]; then
            echo "This host is a GCE VM, but BIOAF_CLOUD_PROVIDER in docker/.env is ${configured}." >&2
            return 1
        fi
        if ! [[ "$project" =~ ^[a-z][a-z0-9-]{4,61}[a-z0-9]$ ]]; then
            echo "The GCE metadata server returned no valid project id." >&2
            return 1
        fi
        printf 'gce gcp-%s\n' "$project"
        return 0
    fi
    if token="$(curl -sf -m 2 -X PUT -H "X-aws-ec2-metadata-token-ttl-seconds: 60" \
        "${CLOUD_IDENTITY_METADATA}/latest/api/token" 2>/dev/null)" && [ -n "$token" ]; then
        if [ -n "$configured" ] && [ "$configured" != aws ]; then
            echo "This host is an EC2 instance, but BIOAF_CLOUD_PROVIDER in docker/.env is ${configured}." >&2
            return 1
        fi
        if ! document="$(curl -sf -m 2 -H "X-aws-ec2-metadata-token: ${token}" \
            "${CLOUD_IDENTITY_METADATA}/latest/dynamic/instance-identity/document" 2>/dev/null)"; then
            echo "The EC2 instance identity document could not be read." >&2
            return 1
        fi
        account="$(printf '%s' "$document" | sed -n 's/.*"accountId"[[:space:]]*:[[:space:]]*"\([0-9]*\)".*/\1/p' | head -1)"
        region="$(printf '%s' "$document" | sed -n 's/.*"region"[[:space:]]*:[[:space:]]*"\([a-z0-9-]*\)".*/\1/p' | head -1)"
        if ! _cloud_identity_valid aws_account_id "$account" || ! _cloud_identity_valid aws_region "$region"; then
            echo "The EC2 instance identity document has no valid account and region." >&2
            return 1
        fi
        configured="$(_cloud_identity_env "$env_file" BIOAF_AWS_ACCOUNT_ID)"
        if [ -n "$configured" ] && [ "$configured" != "$account" ]; then
            echo "This instance's account differs from BIOAF_AWS_ACCOUNT_ID in docker/.env." >&2
            return 1
        fi
        configured="$(_cloud_identity_env "$env_file" BIOAF_AWS_REGION)"
        if [ -n "$configured" ] && [ "$configured" != "$region" ]; then
            echo "This instance's region differs from BIOAF_AWS_REGION in docker/.env." >&2
            return 1
        fi
        printf 'ec2 aws-%s-%s\n' "$account" "$region"
        return 0
    fi
    # Neither metadata service answered. A host whose docker/.env names a cloud is a managed host that cannot be
    # verified right now (a timeout, a blocked route), never a local one: nothing is authorized or skipped.
    if [ -n "$configured$(_cloud_identity_env "$env_file" BIOAF_AWS_ACCOUNT_ID)$(_cloud_identity_env "$env_file" BIOAF_AWS_REGION)" ]; then
        echo "docker/.env configures a cloud host, but its metadata service did not answer, so this host could not be verified." >&2
        return 1
    fi
    echo none
}
