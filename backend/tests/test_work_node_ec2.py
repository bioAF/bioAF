"""EC2 work-node provider tests (cleanup item 8b-launch).

The AWS analog of the GCE work-node adapter: launch an EC2 instance from a built
AMI (resolved by name), into the compute VPC's subnet + work-node SG with the
work-node instance profile, with a user-data startup script that stages inputs /
syncs outputs via ``aws s3``. boto3 is mocked at the provider ``_client`` seam, so
these are DB-free and run locally per the repo conventions.
"""

import gzip
from unittest.mock import MagicMock, patch

import pytest

from app.adapters.base import WorkNodeProvider

from app.platform.work_node_journal import coerce_requests

from app.settings_contract import ComputeMode
from tests.support.mode_adapters import build_mode_adapter
from app.adapters.work_nodes.ec2 import Ec2VmInstance, Ec2WorkNodeProvider, _build_ec2_startup_script
from app.exceptions import ValidationError
from app.platform.work_node_inventory import Placement


def _aws_provider(cls=Ec2VmInstance):
    """An EC2 provider in real (non-local) mode with networking config preloaded."""
    p = build_mode_adapter(cls, mode=ComputeMode.KUBERNETES)
    p._aws_config = {
        "aws_region": "us-west-1",
        "aws_account_id": "111122223333",
        "working_bucket_name": "bioaf-working-5f6286",
        "aws_work_node_subnet_id": "subnet-abc",
        "aws_work_node_security_group_id": "sg-xyz",
        "aws_work_node_instance_profile": "bioaf-work-node-887a06",
    }
    return p


def _vm_spec(**over) -> dict:
    spec = {
        "session_id": 7,
        "user_id": 3,
        "machine_type": "n2-standard-4",
        "native_machine_type": "m5.xlarge",
        "image_uri": "bioaf-worknode-bench-env-v1-1",
        # The service pins the verified image before the adapter is called (step 11).
        "image_id": "ami-new",
        "image_verified": True,
        "input_files": [{"file_id": 1, "gcs_uri": "s3://bioaf-raw-5f6286/a.fastq.gz", "relative_path": "a.fastq.gz"}],
        "heartbeat_token": "tok",
        "session_credentials": {"username": "scientist", "password_hash": "$2b$xx"},
        "ssh_public_key": "",
        "ssh_private_key": "",
        "github_repos": [],
        "conda_env_name": "bioaf-work",
        "environment_label": "Bench Env v1",
        "working_bucket": "bioaf-working-5f6286",
        "boot_disk_gb": 100,
    }
    spec.update(over)
    return spec


@pytest.mark.asyncio
async def test_ec2_launch_runs_instance_with_resolved_ami_and_networking():
    p = _aws_provider()
    ec2 = MagicMock()
    ec2.describe_images.return_value = {
        "Images": [
            {"ImageId": "ami-old", "CreationDate": "2026-06-01T00:00:00Z"},
            {"ImageId": "ami-new", "CreationDate": "2026-06-18T00:00:00Z"},
        ]
    }
    ec2.run_instances.return_value = {
        "Instances": [{"InstanceId": "i-0abc", "Placement": {"AvailabilityZone": "us-west-1a"}}]
    }

    with (
        patch.object(p, "_client", return_value=ec2),
    ):
        info = await p.provision(_vm_spec())

    assert info.instance_name == "i-0abc"
    assert info.zone == "us-west-1a"
    assert info.status.value == "starting"

    kwargs = ec2.run_instances.call_args.kwargs
    assert kwargs["ImageId"] == "ami-new"  # the image the service pinned, never a name lookup
    ec2.describe_images.assert_not_called()
    assert kwargs["InstanceType"] == "m5.xlarge"
    ni = kwargs["NetworkInterfaces"][0]
    assert ni["SubnetId"] == "subnet-abc"
    assert ni["Groups"] == ["sg-xyz"]
    assert ni["AssociatePublicIpAddress"] is True
    assert kwargs["IamInstanceProfile"] == {"Name": "bioaf-work-node-887a06"}
    assert kwargs["BlockDeviceMappings"][0]["Ebs"]["VolumeType"] == "gp3"
    tags = {t["Key"]: t["Value"] for t in kwargs["TagSpecifications"][0]["Tags"]}
    assert tags["bioaf-managed"] == "true"
    assert tags["bioaf-session"] == "7"
    # User-data is the startup script (staged via aws s3, not gsutil), sent gzip-compressed (step 11).
    user_data = gzip.decompress(kwargs["UserData"]).decode()
    assert "aws s3 cp" in user_data
    assert "gsutil" not in user_data


@pytest.mark.asyncio
async def test_ec2_launch_requires_networking():
    p = _aws_provider()
    assert p._aws_config is not None
    p._aws_config["aws_work_node_subnet_id"] = ""
    with patch.object(p, "_client", return_value=MagicMock()):
        with pytest.raises(ValidationError, match="networking is not deployed"):
            await p.provision(_vm_spec())


@pytest.mark.asyncio
async def test_ec2_launch_requires_image_uri():
    p = _aws_provider()
    with patch.object(p, "_client", return_value=MagicMock()):
        with pytest.raises(ValidationError, match="image_uri"):
            await p.provision(_vm_spec(image_uri=""))


@pytest.mark.asyncio
async def test_inspect_image_reports_every_owned_namesake_and_reads_a_pinned_image_by_id():
    p = _aws_provider()
    assert p._aws_config is not None
    p._aws_config["aws_account_id"] = "123456789012"
    ec2 = MagicMock()
    ec2.describe_images.return_value = {
        "Images": [
            {"ImageId": "ami-a", "Name": "n", "OwnerId": "123456789012", "Public": False, "State": "available"},
            {"ImageId": "ami-b", "Name": "n", "OwnerId": "123456789012", "Public": False, "State": "available"},
        ]
    }
    with patch.object(p, "_client", return_value=ec2):
        by_name = await p.inspect_image({"image_uri": "bioaf-worknode-x-v1-1"})
        assert [f.image_id for f in by_name] == ["ami-a", "ami-b"]
        assert ec2.describe_images.call_args.kwargs == {
            "Owners": ["self"],
            "Filters": [{"Name": "name", "Values": ["bioaf-worknode-x-v1-1"]}],
        }
        await p.inspect_image({"image_uri": "bioaf-worknode-x-v1-1", "image_id": "ami-a"})
        assert ec2.describe_images.call_args.kwargs == {"ImageIds": ["ami-a"], "Owners": ["self"]}


@pytest.mark.asyncio
async def test_inspect_image_distinguishes_absent_from_unreadable():
    from tests.support.work_node_clouds import client_error

    p = _aws_provider()
    ec2 = MagicMock()
    ec2.describe_images.side_effect = client_error("InvalidAMIID.NotFound", 400, "DescribeImages")
    with patch.object(p, "_client", return_value=ec2):
        assert await p.inspect_image({"image_uri": "ami-0123"}) == []
    ec2.describe_images.side_effect = client_error("RequestLimitExceeded", 503, "DescribeImages")
    with patch.object(p, "_client", return_value=ec2):
        assert await p.inspect_image({"image_uri": "ami-0123"}) is None


def test_ec2_startup_script_uses_aws_s3_not_gsutil():
    script = _build_ec2_startup_script(_vm_spec())
    assert "aws s3 cp" in script  # input staging
    assert (
        "aws s3 sync --no-follow-symlinks --metadata bioaf-capture=shutdown,bioaf-capture-session=7 /outputs s3://bioaf-working-5f6286/sessions/7/outputs/"
        in script
    )  # shutdown sync
    assert "gsutil" not in script
    assert "gs://" not in script
    assert "conda activate bioaf-work" in script
    # Heartbeat + PAM user are cloud-agnostic and preserved.
    assert "useradd -m -d /home/scientist" in script


def test_ec2_startup_script_enables_password_auth():
    """Work nodes are reached via PAM/password SSH (session credentials) when no Work Node range is set.

    Owner-approved change (2026-11-24, plan 03B): instead of a global PasswordAuthentication override
    (which an AWS cloudimg default beats and which cannot express a range), the scientist's password
    login comes from an account-scoped Match rule that sshd validates before it is reloaded."""
    script = _build_ec2_startup_script(_vm_spec())
    assert "Match User scientist" in script
    assert "    PasswordAuthentication yes" in script
    assert "/usr/sbin/sshd -t" in script
    assert "systemctl reload ssh" in script
    # No global override is written, and an older one is removed.
    assert "printf 'PasswordAuthentication yes\\n' > /etc/ssh/sshd_config.d/99-bioaf-password-auth.conf" not in script
    assert "rm -f /etc/ssh/sshd_config.d/99-bioaf-password-auth.conf" in script


def _instance(state="running", ip="1.2.3.4", session="7", attempt="attempt-1"):
    tags = [{"Key": "bioaf-session", "Value": session}, {"Key": "bioaf-launch", "Value": attempt}]
    inst = {"InstanceId": "i-0abc", "State": {"Name": state}, "Tags": tags}
    if ip:
        inst["PublicIpAddress"] = ip
    return {"Reservations": [{"Instances": [inst]}]}


def _clients(ec2, s3=None):
    s3 = s3 or MagicMock()
    s3.get_paginator.return_value.paginate.return_value = [
        {"Contents": [{"Key": "sessions/7/outputs/result.csv", "Size": 12}]}
    ]

    def client(service):
        return s3 if service == "s3" else ec2

    return client


_CREDS = dict(
    session_id=7,
    working_bucket="bioaf-working-5f6286",
    sync_private_key="sync-private",
    host_public_key="ssh-ed25519 AAAAhost",
    launch_attempt_id="attempt-1",
)


@pytest.mark.asyncio
async def test_ec2_launch_installs_the_launch_host_key_and_tags_the_attempt():
    from app.adapters.work_nodes.node_ssh import generate_node_identity

    identity = generate_node_identity()
    p = _aws_provider()
    ec2 = MagicMock()
    ec2.describe_images.return_value = {"Images": [{"ImageId": "ami-1", "CreationDate": "2026"}]}
    ec2.run_instances.return_value = {
        "OwnerId": "123456789012",
        "Instances": [{"InstanceId": "i-0new", "Placement": {"AvailabilityZone": "us-west-1b"}}],
    }
    spec = _vm_spec(
        sync_public_key=identity.sync_public_key,
        host_private_key=identity.host_private_key,
        host_public_key=identity.host_public_key,
        launch_attempt_id="attempt-9",
    )
    with (
        patch.object(p, "_client", return_value=ec2),
    ):
        outcome = await p.send_request(
            spec, Placement(zone="us-west-1b", subnet_id="subnet-abc"), idempotency="attempt-9-0"
        )

    kwargs = ec2.run_instances.call_args.kwargs
    user_data = gzip.decompress(kwargs["UserData"]).decode()
    assert "/etc/ssh/bioaf_host_ed25519_key" in user_data
    assert identity.sync_public_key in user_data
    tags = {t["Key"]: t["Value"] for t in kwargs["TagSpecifications"][0]["Tags"]}
    assert tags["bioaf-launch"] == "attempt-9"
    assert kwargs["ClientToken"] == "attempt-9-0"
    assert outcome.instance.provider_instance_id == "i-0new"


@pytest.mark.asyncio
async def test_ec2_status_maps_running_state():
    p = _aws_provider()
    ec2 = MagicMock()
    ec2.describe_instances.return_value = {
        "Reservations": [
            {
                "Instances": [
                    {
                        "State": {"Name": "running"},
                        "PublicIpAddress": "1.2.3.4",
                        "Placement": {"AvailabilityZone": "us-west-1b"},
                    }
                ]
            }
        ]
    }
    with patch.object(p, "_client", return_value=ec2):
        status = await p.inspect("i-0abc", "us-west-1a")
    assert status.external_ip == "1.2.3.4"
    assert status.zone == "us-west-1b"
    assert status.status.value == "running"


def test_registry_creates_ec2_work_node_provider():
    from app.adapters.registry import _create_work_node_adapter
    from app.adapters.work_nodes.gce import GCEWorkNodeProvider

    ec2 = _create_work_node_adapter("ec2")
    assert isinstance(ec2, Ec2WorkNodeProvider)
    assert ec2.capabilities().work_nodes is True

    # GCP unchanged: the default backend still builds the GCE provider.
    gce = _create_work_node_adapter("gce")
    assert isinstance(gce, GCEWorkNodeProvider)


def test_every_machine_type_has_an_ec2_instance_type():
    from app.services.machine_types import MACHINE_TYPES

    for mt in MACHINE_TYPES:
        assert mt.get("ec2_instance_type"), f"{mt['name']} is missing ec2_instance_type"


# -- Recorded launch requests and their settled outcome (review 3, item 4) ----------------------


async def _ec2_settle(requests, reservations=(), error=None):
    from app.adapters.work_nodes.ec2 import Ec2WorkNodeProvider

    p = _aws_provider(Ec2WorkNodeProvider)  # settlement is a Work Node provider capability (the BAL's template)
    ec2 = MagicMock()
    # Settlement reads every page of the client-token listing (step 11).
    paginate = ec2.get_paginator.return_value.paginate
    if error:
        paginate.side_effect = error
    else:
        paginate.return_value = iter([{"Reservations": [{"Instances": list(reservations)}]}])
    ec2.describe_instances.return_value = {"Reservations": []}  # an answered ID read alone: not listed yet
    with patch.object(p, "_client", return_value=ec2):
        return await p.settle_launch(requests, session_id=7), ec2


EC2_REQ = {"client_token": "attempt9", "region": "us-west-1", "state": "requested"}
EC2_INSTANCE = {
    "InstanceId": "i-0new",
    "ClientToken": "attempt9",  # DescribeInstances returns the token the instance was launched with
    "State": {"Name": "pending"},
    "Placement": {"AvailabilityZone": "us-west-1b"},
}


@pytest.mark.asyncio
async def test_ec2_settlement_follows_the_recorded_answer():
    assert (await _ec2_settle([]))[0].state == "none"
    assert (await _ec2_settle([{**EC2_REQ, "state": "failed"}]))[0].state == "none"
    outcome, ec2 = await _ec2_settle([EC2_REQ], reservations=[EC2_INSTANCE])
    assert outcome.state == "created" and outcome.instance.name == "i-0new"
    assert {"Name": "client-token", "Values": ["attempt9"]} in ec2.get_paginator.return_value.paginate.call_args.kwargs[
        "Filters"
    ]


@pytest.mark.asyncio
async def test_ec2_an_unanswered_request_with_no_listed_instance_stays_unknown():
    """DescribeInstances is eventually consistent, so absence after an unanswered request is not proof."""
    assert (await _ec2_settle([EC2_REQ]))[0].state == "unknown"
    assert (await _ec2_settle([EC2_REQ], error=RuntimeError("denied")))[0].state == "unknown"


@pytest.mark.asyncio
async def test_ec2_launch_tags_the_instance_volume_and_interface_as_this_installations():
    """The narrowed app policy (plan 04B) lets RunInstances create only resources tagged with this
    installation, and later changes (terminate) need the same tag."""
    p = _aws_provider()
    assert p._aws_config is not None
    assert p._aws_config is not None
    p._aws_config["aws_account_id"] = "123456789012"
    ec2 = MagicMock()
    ec2.describe_images.return_value = {"Images": [{"ImageId": "ami-new", "CreationDate": "2026-06-18T00:00:00Z"}]}
    ec2.run_instances.return_value = {
        "Instances": [{"InstanceId": "i-0abc", "Placement": {"AvailabilityZone": "us-west-1a"}}]
    }
    with patch.object(p, "_client", return_value=ec2):
        await p.provision(_vm_spec())

    specs = {
        s["ResourceType"]: {t["Key"]: t["Value"] for t in s["Tags"]}
        for s in ec2.run_instances.call_args.kwargs["TagSpecifications"]
    }
    assert set(specs) == {"instance", "volume", "network-interface"}
    for resource_type, tags in specs.items():
        assert tags["bioaf:installation"] == "123456789012-us-west-1", resource_type
        assert tags["bioaf-managed"] == "true"
    assert specs["instance"]["bioaf-session"] == "7"


@pytest.mark.asyncio
async def test_ec2_one_listed_instance_never_settles_a_launch_with_another_request_unresolved():
    """Review round 3: the second request's instance may not be listed yet; two paid VMs are possible."""
    other = {"client_token": "attempt9-b", "region": "us-west-1", "state": "requested"}
    assert (await _ec2_settle([EC2_REQ, other], reservations=[EC2_INSTANCE]))[0].state == "unknown"


@pytest.mark.asyncio
async def test_ec2_a_listed_instance_that_is_not_the_recorded_answer_never_settles_the_launch():
    answered = {
        "key": "subnet-a",
        "state": "created",
        "idempotency": "attempt9",
        "location": "us-west-1",
        "instance_id": "i-0recorded",
    }
    assert (await _ec2_settle([answered], reservations=[EC2_INSTANCE]))[0].state == "unknown"


@pytest.mark.asyncio
async def test_ec2_a_legacy_created_answer_without_an_instance_id_never_settles_to_no_vm():
    """Review round 4: the journal `6fb57fff` wrote can record `created` with no ID; empty reads prove nothing."""
    created = {"client_token": "attempt9", "region": "us-west-1", "state": "created"}
    assert (await _ec2_settle([created]))[0].state == "unknown"


@pytest.mark.asyncio
async def test_ec2_settlement_reads_in_the_requests_recorded_region():
    p = _aws_provider()
    regions = []
    ec2 = MagicMock()
    ec2.get_paginator.return_value.paginate.return_value = iter([{"Reservations": []}])

    def client(service, region=None):
        regions.append(region)
        return ec2

    # Review round 5: the account is never read as the Region; the request's own Region is.
    request = {
        "key": "subnet-a",
        "state": "requested",
        "idempotency": "t",
        "location": "111122223333",
        "region": "eu-west-2",
    }
    with patch.object(p, "_client", side_effect=client):
        await WorkNodeProvider.settle_launch(p, coerce_requests([request]), session_id=7)
    assert regions == ["eu-west-2"]


@pytest.mark.asyncio
async def test_ec2_settlement_without_any_known_region_stays_unknown_and_never_reads_the_current_one():
    p = _aws_provider()
    request = {"key": "subnet-a", "state": "requested", "idempotency": "t", "location": "111122223333"}
    with patch.object(p, "_client", side_effect=AssertionError("read with the current configuration")):
        assert (await WorkNodeProvider.settle_launch(p, coerce_requests([request]), session_id=7)).state == "unknown"
    with patch.object(p, "_client", return_value=MagicMock()) as client:
        await WorkNodeProvider.settle_launch(
            p, coerce_requests([request]), session_id=7, deployment={"region": "us-west-1"}
        )
    assert client.call_args.kwargs["region"] == "us-west-1"
