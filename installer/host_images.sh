#!/usr/bin/env bash
# shellcheck shell=bash
# Resolve the Ubuntu image a new bioAF application VM boots (dec-sec step 00). Values come from
# installer/host_os_policy.sh, which the caller sources first. Each function resolves one exact image
# before launch and checks its architecture and publisher; there is no fallback to another release,
# variant or architecture. Sourced by install-gcp.sh and install-aws.sh; plain Bash 3.2.
#
# Output on success: one tab-separated line. Messages on failure go to stdout for the installer's step
# log and name what could not be resolved.

gcp_resolve_ubuntu_image() {
    # gcp_resolve_ubuntu_image <project>: prints name, self link, creation time, architecture.
    local project="$1" line name arch
    if ! line="$(gcloud compute images describe-from-family "$BIOAF_GCP_IMAGE_FAMILY" \
        --project="$BIOAF_GCP_IMAGE_PROJECT" \
        --format='value[separator="	"](name,selfLink,creationTimestamp,architecture)' 2>/dev/null)" \
        || [ -z "$line" ]; then
        echo "The $(host_os_label "$BIOAF_HOST_OS_TARGET") image family $BIOAF_GCP_IMAGE_FAMILY could not be found in $BIOAF_GCP_IMAGE_PROJECT (project $project)."
        return 1
    fi
    name="$(printf '%s\n' "$line" | cut -f1)"
    arch="$(printf '%s\n' "$line" | cut -f4)"
    if [ -z "$name" ]; then
        echo "The $BIOAF_GCP_IMAGE_FAMILY image family returned no image."
        return 1
    fi
    if [ "$arch" != "X86_64" ]; then
        echo "The resolved image $name has architecture ${arch:-unknown}; bioAF needs $BIOAF_HOST_OS_ARCH."
        return 1
    fi
    printf '%s\n' "$line"
}

aws_resolve_ubuntu_ami() {
    # aws_resolve_ubuntu_ami <region>: prints AMI ID, name, creation date.
    local region="$1" ami line owner arch name created
    ami="$(aws ssm get-parameters --region "$region" --names "$BIOAF_AWS_UBUNTU_SSM_PARAM" \
        --query 'Parameters[0].Value' --output text 2>/dev/null || true)"
    if [ -z "$ami" ] || [ "$ami" = "None" ]; then
        echo "Could not resolve the $(host_os_label "$BIOAF_HOST_OS_TARGET") AMI in ${region} from $BIOAF_AWS_UBUNTU_SSM_PARAM."
        return 1
    fi
    if ! [[ "$ami" =~ ^ami-[0-9a-f]{8,17}$ ]]; then
        echo "The Ubuntu image parameter in ${region} did not hold an AMI ID."
        return 1
    fi
    if ! line="$(aws ec2 describe-images --region "$region" --image-ids "$ami" \
        --query 'Images[0].[OwnerId,Architecture,Name,CreationDate]' --output text 2>/dev/null)" \
        || [ -z "$line" ]; then
        echo "The Ubuntu AMI $ami in ${region} could not be described."
        return 1
    fi
    owner="$(printf '%s\n' "$line" | cut -f1)"
    arch="$(printf '%s\n' "$line" | cut -f2)"
    name="$(printf '%s\n' "$line" | cut -f3)"
    created="$(printf '%s\n' "$line" | cut -f4)"
    if [ "$owner" != "$BIOAF_AWS_CANONICAL_OWNER" ]; then
        echo "The AMI $ami in ${region} is not published by Canonical (owner ${owner:-unknown})."
        return 1
    fi
    if [ "$arch" != "$BIOAF_AWS_IMAGE_ARCH" ]; then
        echo "The AMI $ami has architecture ${arch:-unknown}; bioAF needs $BIOAF_HOST_OS_ARCH."
        return 1
    fi
    printf '%s\t%s\t%s\n' "$ami" "$name" "$created"
}
