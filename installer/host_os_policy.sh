#!/usr/bin/env bash
# shellcheck shell=bash
# The supported Ubuntu host policy (dec-sec step 00): the one authority for the release bioAF installs,
# the adjacent in-place upgrade path from older supported releases, the architecture, standard-support
# end dates, the provider image lookups, and the runtime packages held back from automatic updates.
#
# Sourced by install-gcp.sh, install-aws.sh (through bioaf_load_helper, possibly downloaded, so it must
# stay plain Bash 3.2 and define values and functions only), ./bioaf and the host maintenance agent.
# Sourcing runs no command and writes nothing.

# shellcheck disable=SC2034  # values are read by the scripts that source this file
BIOAF_HOST_OS_TARGET="26.04"
# shellcheck disable=SC2034
BIOAF_HOST_OS_ARCH="amd64"

# Provider image lookups for the target. Resolution failure stops the installer; there is no fallback.
# shellcheck disable=SC2034
BIOAF_GCP_IMAGE_PROJECT="ubuntu-os-cloud"
# shellcheck disable=SC2034
BIOAF_GCP_IMAGE_FAMILY="ubuntu-2604-lts-amd64"
# shellcheck disable=SC2034
BIOAF_AWS_UBUNTU_SSM_PARAM="/aws/service/canonical/ubuntu/server/26.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
# shellcheck disable=SC2034
BIOAF_AWS_CANONICAL_OWNER="099720109477"
# shellcheck disable=SC2034
BIOAF_AWS_IMAGE_ARCH="x86_64"

# Runtime packages that automatic security updates never install: their upgrade restarts Docker or
# containerd and with them every bioAF container. They are applied through browser-started maintenance.
# shellcheck disable=SC2034
BIOAF_HOST_DEFERRED_PACKAGES="docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin docker-ce-rootless-extras docker.io containerd runc"

host_os_release_supported() {
    # host_os_release_supported <version>: succeeds for a release bioAF runs on (source or target).
    case "$1" in
        22.04 | 24.04 | 26.04) return 0 ;;
        *) return 1 ;;
    esac
}

host_os_next_target() {
    # host_os_next_target <version>: prints the adjacent LTS an in-place upgrade moves to. Prints nothing
    # (status 0) for the target itself; fails for anything that is not a supported release.
    case "$1" in
        22.04) echo "24.04" ;;
        24.04) echo "26.04" ;;
        26.04) ;;
        *) return 1 ;;
    esac
}

host_os_support_end() {
    # host_os_support_end <version>: the last day of Canonical standard support (YYYY-MM-DD), from
    # https://ubuntu.com/about/release-cycle (checked 2026-12-06; Canonical publishes the month).
    case "$1" in
        22.04) echo "2027-05-31" ;;
        24.04) echo "2029-05-31" ;;
        26.04) echo "2031-05-31" ;;
        *) return 1 ;;
    esac
}

host_os_label() {
    # host_os_label <version>: the release as operators read it.
    printf 'Ubuntu %s LTS\n' "$1"
}

host_os_policy_json() {
    # host_os_policy_json: the same policy as one JSON object (schema 1) for host Python programs.
    local release next first=1 pkg pkgs=""
    printf '{"schema": 1, "target": "%s", "architecture": "%s", "releases": {' \
        "$BIOAF_HOST_OS_TARGET" "$BIOAF_HOST_OS_ARCH"
    for release in 22.04 24.04 26.04; do
        next="$(host_os_next_target "$release")"
        [ "$first" = 1 ] || printf ', '
        first=0
        if [ -n "$next" ]; then next="\"$next\""; else next=null; fi
        printf '"%s": {"next": %s, "support_end": "%s"}' "$release" "$next" "$(host_os_support_end "$release")"
    done
    for pkg in $BIOAF_HOST_DEFERRED_PACKAGES; do
        pkgs="${pkgs:+$pkgs, }\"$pkg\""
    done
    printf '}, "deferred_packages": [%s]}\n' "$pkgs"
}
