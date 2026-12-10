#!/usr/bin/env bats
# installer/host_images.sh (dec-sec step 00): how the installers resolve the Ubuntu image a new
# application VM boots. The image comes from installer/host_os_policy.sh, is resolved to one exact
# image before launch, and must be the supported architecture from the expected publisher. There is
# no fallback to an older release or another variant. gcloud and aws are stubs; nothing reaches a cloud.

REPO="$(cd "$BATS_TEST_DIRNAME/../.." && pwd)"

setup() {
    TEST_DIR="$(mktemp -d)"
    export CALL_LOG="$TEST_DIR/calls.log"
    : > "$CALL_LOG"
    mkdir -p "$TEST_DIR/bin"
    PATH="$TEST_DIR/bin:$PATH"

    cat > "$TEST_DIR/bin/gcloud" <<'STUB'
#!/usr/bin/env bash
echo "gcloud $*" >> "$CALL_LOG"
case "$*" in
    *"images describe-from-family"*)
        [ "${FAKE_GCP_IMAGE_STATUS:-0}" = 0 ] || exit "$FAKE_GCP_IMAGE_STATUS"
        printf '%s\n' "${FAKE_GCP_IMAGE-ubuntu-2604-resolute-amd64-v20261201	https://www.googleapis.com/compute/v1/projects/ubuntu-os-cloud/global/images/ubuntu-2604-resolute-amd64-v20261201	2026-12-01T10:00:00.000-08:00	X86_64}" ;;
esac
STUB

    cat > "$TEST_DIR/bin/aws" <<'STUB'
#!/usr/bin/env bash
echo "aws $*" >> "$CALL_LOG"
case "$*" in
    *"ssm get-parameters"*) printf '%s\n' "${FAKE_SSM-ami-0abc12345def67890}" ;;
    *"ec2 describe-images"*)
        [ "${FAKE_DESCRIBE_STATUS:-0}" = 0 ] || exit "$FAKE_DESCRIBE_STATUS"
        printf '%s\n' "${FAKE_IMAGE-099720109477	x86_64	ubuntu/images/hvm-ssd-gp3/ubuntu-resolute-26.04-amd64-server-20261201	2026-12-01T00:00:00.000Z}" ;;
esac
STUB
    chmod +x "$TEST_DIR/bin/"*

    # shellcheck source=installer/host_os_policy.sh
    source "$REPO/installer/host_os_policy.sh"
    # shellcheck source=installer/host_images.sh
    source "$REPO/installer/host_images.sh"
}

teardown() {
    rm -rf "$TEST_DIR"
}

@test "GCP: the policy family and publisher resolve to one exact image with its identity" {
    run gcp_resolve_ubuntu_image my-project
    [ "$status" -eq 0 ]
    [ "$(printf '%s\n' "$output" | cut -f1)" = "ubuntu-2604-resolute-amd64-v20261201" ]
    [ "$(printf '%s\n' "$output" | cut -f4)" = "X86_64" ]
    grep -q -- "--project=ubuntu-os-cloud" "$CALL_LOG"
    grep -q "describe-from-family ubuntu-2604-lts-amd64" "$CALL_LOG"
}

@test "GCP: a missing family stops with the family named, and tries nothing else" {
    FAKE_GCP_IMAGE_STATUS=1 run gcp_resolve_ubuntu_image my-project
    [ "$status" -ne 0 ]
    [[ "$output" == *"ubuntu-2604-lts-amd64"* ]]
    [ "$(grep -c 'describe-from-family' "$CALL_LOG")" -eq 1 ]
    run grep -q '2204\|2404' "$CALL_LOG"
    [ "$status" -ne 0 ]
}

@test "GCP: an image of another architecture or an empty answer is refused" {
    FAKE_GCP_IMAGE=$'img\tlink\t2026-12-01\tARM64' run gcp_resolve_ubuntu_image my-project
    [ "$status" -ne 0 ]
    [[ "$output" == *"architecture"* ]]
    FAKE_GCP_IMAGE="" run gcp_resolve_ubuntu_image my-project
    [ "$status" -ne 0 ]
}

@test "AWS: the policy parameter resolves to a Canonical x86_64 AMI with its identity" {
    run aws_resolve_ubuntu_ami us-east-2
    [ "$status" -eq 0 ]
    [ "$(printf '%s\n' "$output" | cut -f1)" = "ami-0abc12345def67890" ]
    [[ "$(printf '%s\n' "$output" | cut -f2)" == *"26.04"* ]]
    grep -q -- "--names /aws/service/canonical/ubuntu/server/26.04/stable/current/amd64/hvm/ebs-gp3/ami-id" "$CALL_LOG"
    grep -q -- "--region us-east-2" "$CALL_LOG"
    run grep -q 'ebs-gp2\|22.04' "$CALL_LOG"
    [ "$status" -ne 0 ]
}

@test "AWS: a missing parameter stops with the region named; no other parameter is tried" {
    for answer in "" None; do
        : > "$CALL_LOG"
        FAKE_SSM="$answer" run aws_resolve_ubuntu_ami us-west-1
        [ "$status" -ne 0 ]
        [[ "$output" == *"us-west-1"* ]]
        [ "$(grep -c 'ssm get-parameters' "$CALL_LOG")" -eq 1 ]
        run grep -q 'describe-images' "$CALL_LOG"
        [ "$status" -ne 0 ]
    done
}

@test "AWS: an AMI not owned by Canonical, of another architecture, or not describable is refused" {
    FAKE_IMAGE=$'111122223333\tx86_64\tname\t2026' run aws_resolve_ubuntu_ami us-east-1
    [ "$status" -ne 0 ]
    [[ "$output" == *"Canonical"* ]]
    FAKE_IMAGE=$'099720109477\tarm64\tname\t2026' run aws_resolve_ubuntu_ami us-east-1
    [ "$status" -ne 0 ]
    [[ "$output" == *"architecture"* ]]
    FAKE_DESCRIBE_STATUS=255 run aws_resolve_ubuntu_ami us-east-1
    [ "$status" -ne 0 ]
}

@test "AWS: a parameter value that is not an AMI ID is refused before it is used" {
    FAKE_SSM='ami-1; rm -rf /' run aws_resolve_ubuntu_ami us-east-1
    [ "$status" -ne 0 ]
    run grep -q 'describe-images' "$CALL_LOG"
    [ "$status" -ne 0 ]
}
