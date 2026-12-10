#!/usr/bin/env bats
# installer/host_os_policy.sh (dec-sec step 00): the one authority for the supported Ubuntu host
# release, the adjacent in-place upgrade path, the supported architecture, standard-support end dates,
# and the provider image lookups the installers use. Sourcing it defines values and functions only.

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"

setup() {
    # shellcheck source=installer/host_os_policy.sh
    source "$REPO/installer/host_os_policy.sh"
}

@test "the target is Ubuntu 26.04 LTS on amd64" {
    [ "$BIOAF_HOST_OS_TARGET" = "26.04" ]
    [ "$BIOAF_HOST_OS_ARCH" = "amd64" ]
    [ "$(host_os_label "$BIOAF_HOST_OS_TARGET")" = "Ubuntu 26.04 LTS" ]
}

@test "each supported release names its adjacent next LTS, and the target has none" {
    [ "$(host_os_next_target 22.04)" = "24.04" ]
    [ "$(host_os_next_target 24.04)" = "26.04" ]
    run host_os_next_target 26.04
    [ "$status" -eq 0 ]
    [ -z "$output" ]
}

@test "unsupported, interim and malformed releases have no upgrade path" {
    for release in 20.04 23.10 25.10 26.10 28.04 "" "22.04; rm" "../22.04"; do
        run host_os_next_target "$release"
        [ "$status" -eq 1 ]
        [ -z "$output" ]
    done
}

@test "only 22.04, 24.04 and 26.04 are supported releases" {
    host_os_release_supported 22.04
    host_os_release_supported 24.04
    host_os_release_supported 26.04
    local release
    for release in 20.04 25.10 ""; do
        run host_os_release_supported "$release"
        [ "$status" -ne 0 ]
    done
}

@test "standard support ends on Canonical's published month for each supported release" {
    [ "$(host_os_support_end 22.04)" = "2027-05-31" ]
    [ "$(host_os_support_end 24.04)" = "2029-05-31" ]
    [ "$(host_os_support_end 26.04)" = "2031-05-31" ]
    run host_os_support_end 20.04
    [ "$status" -eq 1 ]
}

@test "the provider image lookups are 26.04 amd64 and Canonical-owned" {
    [ "$BIOAF_GCP_IMAGE_PROJECT" = "ubuntu-os-cloud" ]
    [ "$BIOAF_GCP_IMAGE_FAMILY" = "ubuntu-2604-lts-amd64" ]
    [ "$BIOAF_AWS_UBUNTU_SSM_PARAM" = "/aws/service/canonical/ubuntu/server/26.04/stable/current/amd64/hvm/ebs-gp3/ami-id" ]
    [ "$BIOAF_AWS_CANONICAL_OWNER" = "099720109477" ]
    [ "$BIOAF_AWS_IMAGE_ARCH" = "x86_64" ]
}

@test "runtime packages held back from automatic updates cover Docker's and Ubuntu's runtimes" {
    local pkg
    for pkg in docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin \
        docker-ce-rootless-extras docker.io containerd runc; do
        [[ " $BIOAF_HOST_DEFERRED_PACKAGES " == *" $pkg "* ]]
    done
}

@test "sourcing defines values only: it runs no commands and writes nothing" {
    local dir
    dir="$(mktemp -d)"
    run env -i PATH="$dir" HOME="$dir" /bin/bash -c "cd '$dir' && source '$REPO/installer/host_os_policy.sh' && echo ok"
    [ "$status" -eq 0 ]
    [ "$output" = "ok" ]
    [ -z "$(ls -A "$dir")" ]
    rm -rf "$dir"
}

@test "the helper is valid in Bash 3.2 syntax used by the macOS installers" {
    run /bin/bash -n "$REPO/installer/host_os_policy.sh"
    [ "$status" -eq 0 ]
}

@test "the policy is available as JSON for host programs, with the same values" {
    run host_os_policy_json
    [ "$status" -eq 0 ]
    printf '%s' "$output" | python3 -c '
import json, sys
d = json.load(sys.stdin)
assert d["schema"] == 1
assert d["target"] == "26.04" and d["architecture"] == "amd64"
assert d["releases"] == {
    "22.04": {"next": "24.04", "support_end": "2027-05-31"},
    "24.04": {"next": "26.04", "support_end": "2029-05-31"},
    "26.04": {"next": None, "support_end": "2031-05-31"},
}, d["releases"]
assert "docker-ce" in d["deferred_packages"] and "runc" in d["deferred_packages"]
'
}
