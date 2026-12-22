"""Work Node placement, failover and settlement through the real adapters (step 11, stages 1 and 4).

Both adapters run against the cloud doubles in tests/support/work_node_clouds.py. The rule they
must share: advance to another zone only after a verified capacity refusal of this request; any
uncertain answer keeps the outstanding request and is reconciled, never replayed.
"""

from unittest.mock import AsyncMock, patch

import pytest

from app.adapters.work_nodes.ec2 import Ec2WorkNodeProvider
from app.adapters.work_nodes.gce import GCEWorkNodeProvider
from app.settings_contract import ComputeMode
from tests.support.mode_adapters import build_mode_adapter
from tests.support.work_node_clouds import FakeEc2, FakeGce, client_error, patch_gce


def _ec2_provider(subnets: list[tuple[str, str]] | None = None) -> Ec2WorkNodeProvider:
    p = build_mode_adapter(Ec2WorkNodeProvider, mode=ComputeMode.KUBERNETES)
    p._aws_config = {
        "aws_region": "us-west-1",
        "aws_account_id": "111122223333",
        "working_bucket_name": "bioaf-working",
        "aws_work_node_subnet_id": "subnet-a",
        "aws_work_node_security_group_id": "sg-1",
        "aws_work_node_instance_profile": "bioaf-work-node",
    }
    if subnets is not None:
        import json

        p._aws_config["aws_work_node_subnets"] = json.dumps(
            {
                "version": 1,
                "vpc_id": "vpc-1",
                "subnets": [{"id": s, "availability_zone": z} for s, z in subnets],
            }
        )
    return p


def _gce_provider() -> GCEWorkNodeProvider:
    p = build_mode_adapter(GCEWorkNodeProvider, mode=ComputeMode.KUBERNETES)
    p._gcp_config = {
        "gcp_project_id": "proj",
        "gcp_zone": "us-central1-b",
        "notebook_runner_sa_email": "runner@proj.iam.gserviceaccount.com",
    }
    return p


def _spec(**over) -> dict:
    spec = {
        "session_id": 7,
        "organization_id": 1,
        "user_id": 3,
        "machine_type": "n2-standard-4",
        "gce_machine_type": "n2-standard-4",
        "ec2_instance_type": "m5.xlarge",
        "image_uri": "ami-0123456789abcdef0",
        "image_id": "ami-0123456789abcdef0",
        "image_verified": True,
        "gcp_project_id": "proj",
        "gcp_zone": "us-central1-b",
        "launch_attempt_id": "attempt-1",
        "session_credentials": {"username": "scientist", "password_hash": "$2b$x"},
        "input_files": [],
        "github_repos": [],
    }
    spec.update(over)
    return spec


async def _journal_recorder(entries: list):
    async def record(entry):
        entries[:] = [e for e in entries if e.get("key") != entry.get("key")] + [entry]

    return record


# -- Reproductions recorded at stage 1 (expected to fail on the baseline) ---------------------------


@pytest.mark.asyncio
@pytest.mark.xfail(strict=True, reason="stage 4: EC2 sends one request and never fails over")
async def test_ec2_capacity_refusal_in_the_first_zone_fails_over_to_the_next_deployed_subnet():
    ec2 = FakeEc2(run_behaviors=[client_error("InsufficientInstanceCapacity", 500)])
    provider = _ec2_provider(subnets=[("subnet-a", "us-west-1a"), ("subnet-b", "us-west-1c")])
    entries: list = []
    spec = _spec(record_launch_request=await _journal_recorder(entries))
    with patch.object(provider, "_client", return_value=ec2), patch.object(provider, "_poll_vm_ready", new=AsyncMock()):
        info = await provider.launch_vm(spec)
    sent = [r["NetworkInterfaces"][0]["SubnetId"] for r in ec2.requests()]
    assert sent == ["subnet-a", "subnet-b"]
    assert info.zone == "us-west-1c"


@pytest.mark.asyncio
@pytest.mark.xfail(strict=True, reason="stage 4: stockout text on an unanswered insert advances the zone loop")
async def test_gce_stockout_text_without_a_finished_operation_does_not_open_another_zone():
    from google.api_core.exceptions import DeadlineExceeded

    gce = FakeGce(zone_behaviors={"us-central1-b": ("made", DeadlineExceeded("ZONE_RESOURCE_POOL_EXHAUSTED"))})
    provider = _gce_provider()
    entries: list = []
    spec = _spec(record_launch_request=await _journal_recorder(entries))
    patches = patch_gce(gce, provider)
    with patches[0], patches[1], patches[2], patch.object(provider, "_poll_vm_ready", new=AsyncMock()):
        try:
            await provider.launch_vm(spec)
        except Exception:
            pass
    assert [c["zone"] for c in gce.inserts()] == ["us-central1-b"]
    assert len(gce.instances) == 1


@pytest.mark.asyncio
@pytest.mark.xfail(strict=True, reason="stage 4: an empty read after a created reply settles as no VM")
async def test_ec2_an_empty_listing_after_a_created_reply_is_not_proof_of_no_vm():
    ec2 = FakeEc2()
    provider = _ec2_provider()
    entries: list = []
    spec = _spec(record_launch_request=await _journal_recorder(entries))
    with patch.object(provider, "_client", return_value=ec2), patch.object(provider, "_poll_vm_ready", new=AsyncMock()):
        info = await provider.launch_vm(spec)
        ec2.hidden.add(info.instance_name)  # DescribeInstances lags the create
        outcome = await provider.settle_launch(entries, session_id=7)
    assert outcome.state == "unknown"


@pytest.mark.asyncio
@pytest.mark.xfail(strict=True, reason="stage 4: settlement takes the first of two matching instances")
async def test_ec2_two_instances_for_one_launch_are_a_conflict_not_a_binding():
    ec2 = FakeEc2()
    provider = _ec2_provider()
    with patch.object(provider, "_client", return_value=ec2):
        for subnet in ("subnet-a", "subnet-b"):
            ec2._make(
                {"TagSpecifications": [{"ResourceType": "instance", "Tags": [{"Key": "bioaf-session", "Value": "7"}]}]},
                "attempt-1",
                subnet,
            )
        outcome = await provider.settle_launch(
            [{"key": "attempt-1", "state": "requested", "client_token": "attempt-1"}], session_id=7
        )
    assert outcome.state == "unknown"


# -- Controls that pass on the baseline -----------------------------------------------------------


@pytest.mark.asyncio
async def test_gce_a_finished_stockout_advances_to_the_next_zone_with_the_same_request():
    gce = FakeGce(zone_behaviors={"us-central1-b": "stockout"})
    provider = _gce_provider()
    entries: list = []
    spec = _spec(record_launch_request=await _journal_recorder(entries))
    patches = patch_gce(gce, provider)
    with patches[0], patches[1], patches[2], patch.object(provider, "_poll_vm_ready", new=AsyncMock()):
        info = await provider.launch_vm(spec)
    inserts = gce.inserts()
    assert [c["zone"] for c in inserts] == ["us-central1-b", "us-central1-c"]
    first, second = (c["instance"] for c in inserts)
    assert first.machine_type.rsplit("/", 1)[-1] == second.machine_type.rsplit("/", 1)[-1] == "n2-standard-4"
    assert first.disks[0].initialize_params.source_image == second.disks[0].initialize_params.source_image
    assert info.zone == "us-central1-c"
    assert {e["zone"]: e["state"] for e in entries} == {"us-central1-b": "failed", "us-central1-c": "created"}


@pytest.mark.asyncio
async def test_ec2_a_lost_reply_stays_requested_and_settles_to_its_instance():
    from botocore.exceptions import ReadTimeoutError

    ec2 = FakeEc2(run_behaviors=[("lost", ReadTimeoutError(endpoint_url="https://ec2"))])
    provider = _ec2_provider()
    entries: list = []
    spec = _spec(record_launch_request=await _journal_recorder(entries))
    with patch.object(provider, "_client", return_value=ec2), patch.object(provider, "_poll_vm_ready", new=AsyncMock()):
        with pytest.raises(ReadTimeoutError):
            await provider.launch_vm(spec)
        assert [e["state"] for e in entries] == ["requested"]
        outcome = await provider.settle_launch(entries, session_id=7)
    assert outcome.state == "created"
    assert len(ec2.requests()) == 1


# -- Launch target: one coherent deployment snapshot per launch (stage 3) -------------------------


def _subnets_doc(*subnets, version=1, vpc="vpc-1"):
    import json

    return json.dumps(
        {"version": version, "vpc_id": vpc, "subnets": [{"id": s, "availability_zone": z} for s, z in subnets]}
    )


async def _ec2_target(config_overrides: dict):
    provider = _ec2_provider()
    stored = {**provider._aws_config, **config_overrides}

    async def reload(force=False):
        provider._aws_config = dict(stored)
        return provider._aws_config

    with patch.object(provider, "load_config", side_effect=reload):
        return await provider.launch_target(_spec())


@pytest.mark.asyncio
async def test_a_legacy_deployment_has_its_one_subnet_as_the_only_candidate():
    target = await _ec2_target({"aws_work_node_subnets": "null"})
    assert [(p.subnet_id, p.zone) for p in target.placements] == [("subnet-a", None)]
    assert (target.provider, target.location, target.region) == ("ec2", "111122223333", "us-west-1")


@pytest.mark.asyncio
async def test_deployed_subnets_are_candidates_in_index_order_one_per_zone():
    doc = _subnets_doc(("subnet-a", "us-west-1a"), ("subnet-b", "us-west-1c"), ("subnet-c", "us-west-1a"))
    target = await _ec2_target({"aws_work_node_subnets": doc})
    assert [(p.subnet_id, p.zone) for p in target.placements] == [
        ("subnet-a", "us-west-1a"),
        ("subnet-b", "us-west-1c"),
    ]
    assert target.network == "vpc-1"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "doc",
    [
        "{not json",
        _subnets_doc(("subnet-a", "us-west-1a"), version=2),
        _subnets_doc(),
        _subnets_doc(("subnet-z", "us-west-1a"), ("subnet-a", "us-west-1c")),  # index zero is another subnet
        '{"version": 1, "vpc_id": "vpc-1", "subnets": [{"id": "subnet-a"}]}',
    ],
)
async def test_a_malformed_or_mixed_candidate_document_refuses_the_launch_without_falling_back(doc):
    from app.exceptions import ValidationError

    with pytest.raises(ValidationError):
        await _ec2_target({"aws_work_node_subnets": doc})


@pytest.mark.asyncio
async def test_each_launch_reads_a_fresh_snapshot_not_the_cached_configuration():
    provider = _ec2_provider()
    stored = {**provider._aws_config, "aws_work_node_subnets": "null"}
    calls = []

    async def reload(force=False):
        calls.append(force)
        provider._aws_config = dict(stored)
        return provider._aws_config

    with patch.object(provider, "load_config", side_effect=reload):
        await provider.launch_target(_spec())
        stored["aws_work_node_subnet_id"] = "subnet-new"
        target = await provider.launch_target(_spec())
    assert calls == [True, True]
    assert target.placements[0].subnet_id == "subnet-new"


@pytest.mark.asyncio
async def test_gce_candidates_are_the_configured_regions_zones_in_the_existing_order():
    provider = _gce_provider()
    with patch.object(provider, "load_gcp_config", new=AsyncMock(return_value=provider._gcp_config)):
        target = await provider.launch_target(_spec(gcp_zone="europe-west4-a"))
    assert [p.zone for p in target.placements] == [
        "europe-west4-b",
        "europe-west4-c",
        "europe-west4-f",
        "europe-west4-a",
    ]
    assert (target.provider, target.location, target.region) == ("gce", "proj", "europe-west4")
