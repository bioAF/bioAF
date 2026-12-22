"""What a Work Node launch sends: the exact image, the exact shape and a user data payload that fits
(step 11, stages 2, 3 and 5). The real adapters run against the cloud doubles."""

from unittest.mock import AsyncMock, patch

import pytest

from app.adapters.work_nodes.ec2 import Ec2WorkNodeProvider
from app.exceptions import ValidationError
from app.settings_contract import ComputeMode
from tests.support.mode_adapters import build_mode_adapter
from tests.support.work_node_clouds import FakeEc2


def _ec2_provider() -> Ec2WorkNodeProvider:
    p = build_mode_adapter(Ec2WorkNodeProvider, mode=ComputeMode.KUBERNETES)
    p._aws_config = {
        "aws_region": "us-west-1",
        "aws_account_id": "111122223333",
        "working_bucket_name": "bioaf-working",
        "aws_work_node_subnet_id": "subnet-a",
        "aws_work_node_security_group_id": "sg-1",
        "aws_work_node_instance_profile": "bioaf-work-node",
    }
    return p


def _spec(**over) -> dict:
    spec = {
        "session_id": 7,
        "organization_id": 1,
        "user_id": 3,
        "machine_type": "n2-standard-4",
        "ec2_instance_type": "m5.xlarge",
        "image_uri": "bioaf-worknode-bench-v1-1",
        "launch_attempt_id": "attempt-1",
        "session_credentials": {"username": "scientist", "password_hash": "$2b$12$" + "x" * 53},
        "input_files": [],
        "github_repos": [],
        "working_bucket": "bioaf-working",
    }
    spec.update(over)
    return spec


async def _send(provider, ec2, spec):
    with patch.object(provider, "_client", return_value=ec2), patch.object(provider, "_poll_vm_ready", new=AsyncMock()):
        return await provider.launch_vm(spec)


# -- Image identity --------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.xfail(strict=True, reason="stage 2: a legacy image name launches the newest namesake")
async def test_a_legacy_image_name_with_two_namesakes_is_refused_not_resolved_to_the_newest():
    ec2 = FakeEc2(
        images=[
            {"ImageId": "ami-built", "Name": "bioaf-worknode-bench-v1-1", "CreationDate": "2026-12-01T00:00:00Z"},
            {"ImageId": "ami-later", "Name": "bioaf-worknode-bench-v1-1", "CreationDate": "2026-12-20T00:00:00Z"},
        ]
    )
    with pytest.raises(ValidationError):
        await _send(_ec2_provider(), ec2, _spec())
    assert not ec2.requests()


@pytest.mark.asyncio
@pytest.mark.xfail(strict=True, reason="stage 2: a raw AMI id is passed through without an ownership check")
async def test_a_raw_image_id_that_is_not_an_owned_build_is_refused():
    ec2 = FakeEc2(images=[])
    with pytest.raises(ValidationError):
        await _send(_ec2_provider(), ec2, _spec(image_uri="ami-0123456789abcdef0"))
    assert not ec2.requests()


# -- User data size ---------------------------------------------------------------------------------


def _realistic_spec(input_count: int) -> dict:
    from app.adapters.work_nodes.node_ssh import generate_node_identity
    from app.services.session_credential_service import SessionCredentialService

    identity = generate_node_identity()
    private_pem, public_openssh = SessionCredentialService.generate_ssh_keypair("scientist@example.org")
    login_private, login_public = SessionCredentialService.generate_ssh_keypair("scientist@example.org")
    return _spec(
        image_uri="ami-0123456789abcdef0",
        ssh_private_key=private_pem,
        ssh_public_key=public_openssh,
        login_public_key=login_public,
        sync_public_key=identity.sync_public_key,
        host_private_key=identity.host_private_key,
        host_public_key=identity.host_public_key,
        ssh_policy={"revision": 2, "ranges": ["203.0.113.0/24"]},
        heartbeat_token="t" * 43,
        input_files=[
            {
                "file_id": i,
                "gcs_uri": f"s3://bioaf-raw/sample_{i:03d}.fastq.gz",
                "relative_path": f"sample_{i:03d}.fastq.gz",
            }
            for i in range(input_count)
        ],
    )


@pytest.mark.asyncio
@pytest.mark.xfail(strict=True, reason="stage 5: raw EC2 user data exceeds 16 KB with ordinary inputs")
async def test_ec2_user_data_for_fifty_inputs_fits_the_provider_limit():
    ec2 = FakeEc2(images=[{"ImageId": "ami-0123456789abcdef0", "Name": "x"}])
    await _send(_ec2_provider(), ec2, _realistic_spec(50))
    sent = ec2.requests()[0]["UserData"]
    raw = sent if isinstance(sent, bytes) else sent.encode()
    assert len(raw) <= 16 * 1024


def test_the_baseline_payload_for_fifty_inputs_is_over_the_limit():
    """Recorded at stage 1: the raw script is about 20 KB (the plan's measured reproduction)."""
    from app.adapters.work_nodes.ec2 import _build_ec2_startup_script

    script = _build_ec2_startup_script(_realistic_spec(50))
    assert len(script.encode()) > 16 * 1024
