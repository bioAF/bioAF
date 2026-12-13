"""Reading a managed node group's root volume through its Auto Scaling group (adapter, faked boto3).

The type a legacy pipelines group runs with lives in EKS's own launch template, at the exact version
the group's Auto Scaling group uses, or failing that in the AMI. No running node is needed.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

from app.adapters.eks_control_plane import aws

TEMPLATE = "lt-0eks0generated000"


class _Eks:
    def describe_nodegroup(self, clusterName, nodegroupName):
        assert (clusterName, nodegroupName) == ("bioaf-acme-c0ffee", "bioaf-pipelines")
        return {"nodegroup": {"resources": {"autoScalingGroups": [{"name": "eks-bioaf-pipelines-asg"}]}}}


class _AutoScaling:
    def __init__(self, group):
        self.group = group

    def describe_auto_scaling_groups(self, AutoScalingGroupNames):
        assert AutoScalingGroupNames == ["eks-bioaf-pipelines-asg"]
        return {"AutoScalingGroups": [self.group]}


class _Ec2:
    def __init__(self, mappings, image_type="gp3", image_id="ami-0eks"):
        self.mappings = mappings
        self.image_type = image_type
        self.image_id = image_id
        self.versions_asked = None
        self.metadata = None

    def describe_launch_template_versions(self, LaunchTemplateId, Versions):
        assert LaunchTemplateId == TEMPLATE
        self.versions_asked = Versions
        data = {"BlockDeviceMappings": self.mappings}
        if self.image_id:
            data["ImageId"] = self.image_id
        if self.metadata:
            data["MetadataOptions"] = self.metadata
        return {"LaunchTemplateVersions": [{"LaunchTemplateData": data}]}

    def describe_images(self, ImageIds):
        return {
            "Images": [
                {
                    "RootDeviceName": "/dev/xvda",
                    "BlockDeviceMappings": [{"DeviceName": "/dev/xvda", "Ebs": {"VolumeType": self.image_type}}],
                }
            ]
        }


def _clients(group, ec2):
    clients = {"eks": _Eks(), "autoscaling": _AutoScaling(group), "ec2": ec2}
    return patch.object(aws, "_client", side_effect=lambda service, region: clients[service])


def test_the_exact_version_the_spot_groups_mixed_instances_policy_uses_is_read():
    group = {
        "MixedInstancesPolicy": {
            "LaunchTemplate": {"LaunchTemplateSpecification": {"LaunchTemplateId": TEMPLATE, "Version": "4"}}
        }
    }
    ec2 = _Ec2(
        [{"DeviceName": "/dev/xvda", "Ebs": {"VolumeSize": 100, "VolumeType": "gp2", "DeleteOnTermination": True}}]
    )
    with _clients(group, ec2):
        root = aws.node_group_root_volume("bioaf-acme-c0ffee", "bioaf-pipelines", "us-west-1")
    assert ec2.versions_asked == ["4"]
    assert (root["device_name"], root["volume_type"], root["volume_size"], root["source"]) == (
        "/dev/xvda",
        "gp2",
        100,
        "launch_template",
    )
    assert root["delete_on_termination"] is True and root["encrypted"] is None


def test_a_direct_template_reference_and_explicit_encryption_are_read():
    group = {"LaunchTemplate": {"LaunchTemplateId": TEMPLATE, "Version": "1"}}
    ec2 = _Ec2(
        [
            {
                "DeviceName": "/dev/xvda",
                "Ebs": {"VolumeSize": 100, "VolumeType": "gp3", "Encrypted": True, "KmsKeyId": "k"},
            }
        ]
    )
    with _clients(group, ec2):
        root = aws.node_group_root_volume("bioaf-acme-c0ffee", "bioaf-pipelines", None)
    assert (root["volume_type"], root["encrypted"], root["kms_key_id"]) == ("gp3", True, "k")


def test_a_type_the_template_leaves_unset_comes_from_the_ami():
    group = {"LaunchTemplate": {"LaunchTemplateId": TEMPLATE, "Version": "1"}}
    ec2 = _Ec2([{"DeviceName": "/dev/xvda", "Ebs": {"VolumeSize": 100}}], image_type="gp2")
    with _clients(group, ec2):
        root = aws.node_group_root_volume("bioaf-acme-c0ffee", "bioaf-pipelines", None)
    assert (root["volume_type"], root["source"]) == ("gp2", "ami")


def test_a_type_neither_defines_is_reported_unknown_not_guessed():
    group = {"LaunchTemplate": {"LaunchTemplateId": TEMPLATE, "Version": "1"}}
    ec2 = _Ec2([{"DeviceName": "/dev/xvda", "Ebs": {"VolumeSize": 100}}], image_id=None)
    with _clients(group, ec2):
        assert aws.node_group_root_volume("bioaf-acme-c0ffee", "bioaf-pipelines", None)["volume_type"] is None


def test_a_group_without_a_template_reference_is_an_error_not_a_guess():
    with _clients({}, _Ec2([])), pytest.raises(RuntimeError, match="no launch template"):
        aws.node_group_root_volume("bioaf-acme-c0ffee", "bioaf-pipelines", None)


def test_the_templates_instance_metadata_settings_are_read():
    group = {"LaunchTemplate": {"LaunchTemplateId": TEMPLATE, "Version": "1"}}
    ec2 = _Ec2([{"DeviceName": "/dev/xvda", "Ebs": {"VolumeSize": 100, "VolumeType": "gp3"}}])
    ec2.metadata = {"HttpTokens": "required", "HttpPutResponseHopLimit": 1, "InstanceMetadataTags": "disabled"}
    with _clients(group, ec2):
        root = aws.node_group_root_volume("bioaf-acme-c0ffee", "bioaf-pipelines", None)
    assert root["metadata_options"] == ec2.metadata
