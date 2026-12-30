"""What a Work Node launch sends: the exact image, the exact shape and a user data payload that fits
(step 11, stages 2, 3 and 5). The real adapters run against the cloud doubles."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.adapters.work_nodes.ec2 import Ec2WorkNodeProvider
from app.exceptions import ValidationError
from app.settings_contract import ComputeMode
from tests.support.mode_adapters import build_mode_adapter
from tests.support.work_node_clouds import FakeEc2, adapter_double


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
        "native_machine_type": "m5.xlarge",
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
    with patch.object(provider, "_client", return_value=ec2):
        return await provider.launch_vm(spec)


# -- Image identity --------------------------------------------------------------------------------


@pytest.mark.asyncio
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
        image_id="ami-0123456789abcdef0",
        image_verified=True,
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
async def test_ec2_user_data_for_fifty_inputs_fits_the_provider_limit():
    import gzip

    from app.adapters.work_nodes.ec2 import _build_ec2_startup_script
    from app.platform.work_node_inventory import Placement

    ec2 = FakeEc2(images=[{"ImageId": "ami-0123456789abcdef0", "Name": "x"}])
    spec = _realistic_spec(50)
    provider = _ec2_provider()
    with patch.object(provider, "_client", return_value=ec2):
        outcome = await provider.send_request(
            spec, Placement(zone="us-west-1a", subnet_id="subnet-a"), idempotency="a-0"
        )
    assert outcome.kind == "created"
    sent = ec2.requests()[0]["UserData"]
    assert isinstance(sent, bytes) and len(sent) <= 16 * 1024  # bytes actually sent, before base64
    # cloud-init decodes a gzip payload to the exact script, which keeps every input.
    assert gzip.decompress(sent).decode() == _build_ec2_startup_script(spec)


@pytest.mark.asyncio
async def test_ec2_user_data_that_cannot_fit_is_refused_before_anything_is_sent():
    import os

    from app.platform.work_node_inventory import Placement

    spec = _realistic_spec(1)
    # Incompressible content (random names) far past what any encoding fits in 16 KB.
    spec["input_files"] = [
        {"file_id": i, "gcs_uri": f"s3://bioaf-raw/{os.urandom(24).hex()}", "relative_path": os.urandom(24).hex()}
        for i in range(400)
    ]
    ec2 = FakeEc2()
    provider = _ec2_provider()
    with patch.object(provider, "_client", return_value=ec2), pytest.raises(ValidationError, match="too many"):
        await provider.send_request(spec, Placement(zone="us-west-1a", subnet_id="subnet-a"), idempotency="a-0")
    assert not ec2.requests()


def test_a_payload_exactly_at_the_limit_is_sent_and_one_byte_over_is_not():
    from app.adapters.work_nodes.ec2 import EC2_USER_DATA_LIMIT, encode_user_data

    assert EC2_USER_DATA_LIMIT == 16 * 1024
    with patch("app.adapters.work_nodes.ec2.gzip.compress", side_effect=lambda b, **k: b"x" * EC2_USER_DATA_LIMIT):
        assert len(encode_user_data("script")) == EC2_USER_DATA_LIMIT
    with patch(
        "app.adapters.work_nodes.ec2.gzip.compress", side_effect=lambda b, **k: b"x" * (EC2_USER_DATA_LIMIT + 1)
    ):
        with pytest.raises(ValidationError):
            encode_user_data("script")


def test_the_baseline_payload_for_fifty_inputs_is_over_the_limit():
    """Recorded at stage 1: the raw script is about 20 KB (the plan's measured reproduction)."""
    from app.adapters.work_nodes.ec2 import _build_ec2_startup_script

    script = _build_ec2_startup_script(_realistic_spec(50))
    assert len(script.encode()) > 16 * 1024


# -- The service pins the image before provisioning (both clouds) ----------------------------------

from tests import test_work_nodes as _work_node_suite  # noqa: E402

seed_environment = _work_node_suite.seed_environment
seed_platform_config = _work_node_suite.seed_platform_config
seed_project = _work_node_suite.seed_project
seed_session_credentials = _work_node_suite.seed_session_credentials


def _facts(image_id: str, *, owned=True, private=True, available=True):
    from app.platform.vm_image_policy import VmImageFacts

    return VmImageFacts(image_id=image_id, name="n", owned=owned, private=private, available=available)


async def _service_launch(client, token, project_id, version_id):
    return await client.post(
        "/api/v1/work-nodes/sessions",
        json={"project_id": project_id, "environment_version_id": version_id, "machine_type": "n2-standard-4"},
        headers={"Authorization": f"Bearer {token}"},
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "recorded,found,sends",
    [
        ({"state": "verified", "image_id": "img-1", "image_name": "n"}, [_facts("img-1")], "img-1"),
        ({"state": "verified", "image_id": "img-1", "image_name": "n"}, [_facts("img-2")], None),  # replaced
        (None, [_facts("img-9")], "img-9"),  # a legacy version with one owned build match is pinned
        (None, [_facts("img-8"), _facts("img-9")], None),  # never the newest of two namesakes
        (None, [_facts("img-7", owned=False)], None),
        (None, [], None),
        (None, None, None),  # unreadable: never launched unverified
    ],
)
async def test_a_launch_boots_only_the_recorded_or_uniquely_verified_owned_image(
    client,
    session,
    comp_bio_token,
    comp_bio_user,
    seed_environment,
    seed_project,
    seed_session_credentials,
    seed_platform_config,
    recorded,
    found,
    sends,
):
    from app.adapters.models import ServiceState, VmInfo

    version = seed_environment["ready_version"]
    version.vm_image = recorded
    await session.commit()
    adapter = adapter_double()
    adapter.inspect_image = AsyncMock(return_value=found)
    adapter.launch_vm = AsyncMock(return_value=VmInfo(instance_name="vm", zone="z", status=ServiceState.STARTING))
    with patch("app.services.work_node_service.get_work_node_adapter", return_value=adapter):
        response = await _service_launch(client, comp_bio_token, seed_project.id, version.id)
    if sends is None:
        adapter.launch_vm.assert_not_awaited()
        assert response.json()["status"] == "failed"
        assert "image" in (response.json()["failure_message"] or "").lower()
    else:
        assert adapter.launch_vm.await_args.args[0]["image_id"] == sends


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "uri,reply,expected",
    [
        ("projects/proj/global/images/bioaf-worknode-a", "ready", [("4242", True, True)]),
        ("projects/other/global/images/bioaf-worknode-a", "ready", [("4242", False, True)]),
        ("projects/proj/global/images/bioaf-worknode-a", "pending", [("4242", True, False)]),
        ("projects/proj/global/images/bioaf-worknode-a", "missing", []),
        ("projects/proj/global/images/bioaf-worknode-a", "error", None),
        ("bioaf-worknode-a", "ready", []),  # not a GCE image reference
    ],
)
async def test_gce_inspect_image_reports_the_named_image_as_neutral_facts(uri, reply, expected):
    from google.api_core.exceptions import NotFound, ServiceUnavailable
    from google.cloud import compute_v1

    from app.adapters.work_nodes.gce import GCEWorkNodeProvider

    provider = build_mode_adapter(GCEWorkNodeProvider, mode=ComputeMode.KUBERNETES)
    provider._gcp_config = {"gcp_project_id": "proj", "gcp_zone": "us-central1-b"}
    images = MagicMock()
    images.get_iam_policy.return_value = compute_v1.Policy()  # not shared
    if reply == "missing":
        images.get.side_effect = NotFound("no")
    elif reply == "error":
        images.get.side_effect = ServiceUnavailable("later")
    else:
        image = compute_v1.Image()
        image.id = 4242
        image.name = "bioaf-worknode-a"
        image.status = "READY" if reply == "ready" else "PENDING"
        images.get.return_value = image
    with (
        patch("google.cloud.compute_v1.ImagesClient", return_value=images),
        patch.object(provider, "_get_gcp_credentials", return_value=MagicMock()),
    ):
        found = await provider.inspect_image({"image_uri": uri})
    if expected is None:
        assert found is None
    else:
        assert [(f.image_id, f.owned, f.available) for f in found] == expected


@pytest.mark.asyncio
async def test_ec2_publishes_only_the_host_key_fingerprint_and_requires_imdsv2():
    from app.adapters.work_nodes.node_ssh import generate_node_identity
    from app.platform.work_node_inventory import Placement
    from app.services.session_credential_service import SessionCredentialService

    identity = generate_node_identity()
    spec = _spec(
        image_id="ami-0123456789abcdef0",
        image_verified=True,
        host_private_key=identity.host_private_key,
        host_public_key=identity.host_public_key,
    )
    ec2 = FakeEc2()
    provider = _ec2_provider()
    with patch.object(provider, "_client", return_value=ec2):
        await provider.send_request(spec, Placement(zone="us-west-1a", subnet_id="subnet-a"), idempotency="a-0")
    sent = ec2.requests()[0]
    tags = {t["Key"]: t["Value"] for t in sent["TagSpecifications"][0]["Tags"]}
    assert tags["bioaf-host-key-sha256"] == SessionCredentialService.key_fingerprint(identity.host_public_key)
    assert identity.host_public_key.split()[1] not in str(sent["TagSpecifications"])
    assert sent["MetadataOptions"] == {
        "HttpTokens": "required",
        "HttpEndpoint": "enabled",
        "HttpPutResponseHopLimit": 1,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("member", ["allUsers", "allAuthenticatedUsers"])
async def test_gce_inspect_image_reports_a_publicly_shared_image_as_not_private(member):
    from google.cloud import compute_v1

    from app.adapters.work_nodes.gce import GCEWorkNodeProvider

    provider = build_mode_adapter(GCEWorkNodeProvider, mode=ComputeMode.KUBERNETES)
    provider._gcp_config = {"gcp_project_id": "proj", "gcp_zone": "us-central1-b"}
    image = compute_v1.Image()
    image.id, image.name, image.status = 4242, "bioaf-worknode-a", "READY"
    policy = compute_v1.Policy()
    policy.bindings = [compute_v1.Binding(role="roles/compute.imageUser", members=[member])]
    images = MagicMock()
    images.get.return_value = image
    images.get_iam_policy.return_value = policy
    with (
        patch("google.cloud.compute_v1.ImagesClient", return_value=images),
        patch.object(provider, "_get_gcp_credentials", return_value=MagicMock()),
    ):
        found = await provider.inspect_image({"image_uri": "projects/proj/global/images/bioaf-worknode-a"})
    assert found is not None
    (facts,) = found
    assert facts.private is False


@pytest.mark.asyncio
async def test_gce_inspect_image_is_unverifiable_when_its_policy_cannot_be_read():
    from google.api_core.exceptions import Forbidden
    from google.cloud import compute_v1

    from app.adapters.work_nodes.gce import GCEWorkNodeProvider

    provider = build_mode_adapter(GCEWorkNodeProvider, mode=ComputeMode.KUBERNETES)
    provider._gcp_config = {"gcp_project_id": "proj", "gcp_zone": "us-central1-b"}
    image = compute_v1.Image()
    image.id, image.name, image.status = 4242, "bioaf-worknode-a", "READY"
    images = MagicMock()
    images.get.return_value = image
    images.get_iam_policy.side_effect = Forbidden("no")
    with (
        patch("google.cloud.compute_v1.ImagesClient", return_value=images),
        patch.object(provider, "_get_gcp_credentials", return_value=MagicMock()),
    ):
        assert await provider.inspect_image({"image_uri": "projects/proj/global/images/bioaf-worknode-a"}) is None
