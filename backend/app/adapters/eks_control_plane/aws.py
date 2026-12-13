"""Read-only EKS, Auto Scaling, EC2, CloudWatch Logs and IAM lookups for the AWS deploy guardrails.

The endpoint policy needs the live cluster (identity and endpoint settings) and whether the
cluster's control-plane log group already exists; the role-path step needs whether a role or
instance profile recorded in state still exists. boto3 stays behind this adapter boundary, the
same way the other AWS adapters authenticate through the ambient instance profile. Nothing here
changes AWS state.
"""

from __future__ import annotations


def _client(service: str, region: str | None):
    """The single seam tests patch to inject fake clients."""
    import boto3

    return boto3.client(service, region_name=region or None)


def describe_cluster(name: str, region: str | None) -> dict:
    """The live ``DescribeCluster`` record (arn, createdAt, resourcesVpcConfig, ...)."""
    return _client("eks", region).describe_cluster(name=name)["cluster"]


def cluster_with_node_groups(name: str, region: str | None) -> dict:
    """``{"cluster": DescribeCluster record, "nodegroups": [DescribeNodegroup record, ...]}`` for the stack view."""
    eks = _client("eks", region)
    cluster = eks.describe_cluster(name=name)["cluster"]
    groups = []
    for page in eks.get_paginator("list_nodegroups").paginate(clusterName=name):
        for group in page.get("nodegroups") or []:
            groups.append(eks.describe_nodegroup(clusterName=name, nodegroupName=group)["nodegroup"])
    desired = _asg_desired_capacity(
        [asg["name"] for g in groups for asg in (g.get("resources") or {}).get("autoScalingGroups") or []], region
    )
    for g in groups:
        names = [asg["name"] for asg in (g.get("resources") or {}).get("autoScalingGroups") or []]
        values = [desired.get(n) for n in names]
        # The Cluster Autoscaler moves the Auto Scaling group, not the node group's own desiredSize; None if unread.
        g["asgDesiredCapacity"] = sum(values) if names and None not in values else None  # type: ignore[arg-type]
    return {"cluster": cluster, "nodegroups": groups}


def _asg_desired_capacity(names: list[str], region: str | None) -> dict[str, int]:
    """Desired capacity by Auto Scaling group name; empty when they could not be read."""
    if not names:
        return {}
    try:
        out: dict[str, int] = {}
        autoscaling = _client("autoscaling", region)
        for start in range(0, len(names), 50):
            response = autoscaling.describe_auto_scaling_groups(AutoScalingGroupNames=names[start : start + 50])
            for group in response.get("AutoScalingGroups") or []:
                out[group["AutoScalingGroupName"]] = group["DesiredCapacity"]
        return out
    except Exception:
        return {}


def log_group_exists(name: str, region: str | None) -> bool:
    """Whether a CloudWatch log group with exactly this name exists."""
    response = _client("logs", region).describe_log_groups(logGroupNamePrefix=name)
    return any(group.get("logGroupName") == name for group in response.get("logGroups") or [])


def _missing(exc: Exception) -> bool:
    return (getattr(exc, "response", None) or {}).get("Error", {}).get("Code") == "NoSuchEntity"


def role_exists(name: str) -> bool:
    """Whether the IAM role exists. Any error other than NoSuchEntity is raised, never guessed."""
    try:
        _client("iam", None).get_role(RoleName=name)
    except Exception as exc:
        if _missing(exc):
            return False
        raise
    return True


def instance_profile_exists(name: str) -> bool:
    """Whether the IAM instance profile exists. Errors other than NoSuchEntity are raised."""
    try:
        _client("iam", None).get_instance_profile(InstanceProfileName=name)
    except Exception as exc:
        if _missing(exc):
            return False
        raise
    return True


def role_arn(name: str) -> str | None:
    """The live ARN of the IAM role, or None when it does not exist. Other errors are raised."""
    try:
        return _client("iam", None).get_role(RoleName=name)["Role"]["Arn"]
    except Exception as exc:
        if _missing(exc):
            return None
        raise


def _asg_template_reference(group: dict) -> dict | None:
    """The launch template (id and the exact version string) an Auto Scaling group launches from."""
    direct = group.get("LaunchTemplate")
    if direct and direct.get("LaunchTemplateId"):
        return {"id": direct["LaunchTemplateId"], "version": str(direct.get("Version") or "$Default")}
    mixed = ((group.get("MixedInstancesPolicy") or {}).get("LaunchTemplate") or {}).get(
        "LaunchTemplateSpecification"
    ) or {}
    if mixed.get("LaunchTemplateId"):
        return {"id": mixed["LaunchTemplateId"], "version": str(mixed.get("Version") or "$Default")}
    return None


def node_group_root_volume(cluster: str, nodegroup: str, region: str | None) -> dict:
    """The root volume a managed node group's nodes launch with, as its Auto Scaling group defines it.

    Follows the group to its Auto Scaling group, then to the exact launch template version that group
    uses (directly or through a mixed-instances policy, never assuming the latest version), and reads
    that version's mapping for the root device. When the mapping leaves the type to the AMI, the AMI's
    own root mapping is read. Works for a group scaled to zero (no running node is needed).

    Returns ``{"device_name", "volume_type", "volume_size", "delete_on_termination", "encrypted",
    "kms_key_id", "source"}``; ``volume_type`` is None when neither defines it. Raises on any read
    failure rather than guessing.
    """
    eks = _client("eks", region)
    group = eks.describe_nodegroup(clusterName=cluster, nodegroupName=nodegroup)["nodegroup"]
    asg_names = [asg["name"] for asg in (group.get("resources") or {}).get("autoScalingGroups") or []]
    if not asg_names:
        raise RuntimeError(f"node group {nodegroup} reports no Auto Scaling group")
    groups = _client("autoscaling", region).describe_auto_scaling_groups(AutoScalingGroupNames=asg_names[:1])
    found = (groups.get("AutoScalingGroups") or [None])[0]
    return asg_root_volume(found or {}, lambda service: _client(service, region), nodegroup)


def asg_root_volume(auto_scaling_group: dict, clients, nodegroup: str) -> dict:
    """``node_group_root_volume`` from an Auto Scaling group record the caller already observed, so the
    group is not read again (``clients(service)`` supplies the SDK clients)."""
    reference = _asg_template_reference(auto_scaling_group)
    if reference is None:
        raise RuntimeError(f"the Auto Scaling group of {nodegroup} has no launch template")
    ec2 = clients("ec2")
    versions = (
        ec2.describe_launch_template_versions(LaunchTemplateId=reference["id"], Versions=[reference["version"]]).get(
            "LaunchTemplateVersions"
        )
        or []
    )
    if not versions:
        raise RuntimeError(f"launch template {reference['id']} version {reference['version']} was not found")
    data = versions[0].get("LaunchTemplateData") or {}
    image_id = data.get("ImageId")
    image = None
    root_device = None
    if image_id:
        images = ec2.describe_images(ImageIds=[image_id]).get("Images") or []
        image = images[0] if images else None
        root_device = (image or {}).get("RootDeviceName")
    mappings = data.get("BlockDeviceMappings") or []
    mapping = next((m for m in mappings if root_device and m.get("DeviceName") == root_device), None)
    if mapping is None and len(mappings) == 1:
        mapping = mappings[0]
    ebs = (mapping or {}).get("Ebs") or {}
    source = "launch_template"
    volume_type = ebs.get("VolumeType")
    if volume_type is None and image is not None:
        image_root = next(
            (m for m in image.get("BlockDeviceMappings") or [] if m.get("DeviceName") == root_device), None
        )
        volume_type = ((image_root or {}).get("Ebs") or {}).get("VolumeType")
        source = "ami" if volume_type else source
    return {
        "device_name": (mapping or {}).get("DeviceName") or root_device,
        "volume_type": volume_type,
        "volume_size": ebs.get("VolumeSize"),
        "delete_on_termination": ebs.get("DeleteOnTermination"),
        "encrypted": ebs.get("Encrypted"),
        "kms_key_id": ebs.get("KmsKeyId"),
        "source": source,
        "launch_template": reference,
        # The instance metadata settings nodes launch with (IMDS tokens, hop limit, tags).
        "metadata_options": data.get("MetadataOptions"),
    }
