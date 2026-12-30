"""Work Node placement, failover and settlement through the real adapters (step 11, stages 1 and 4).

Both adapters run against the cloud doubles in tests/support/work_node_clouds.py. The rule they
must share: advance to another zone only after a verified capacity refusal of this request; any
uncertain answer keeps the outstanding request and is reconciled, never replayed.
"""

import contextlib
from unittest.mock import AsyncMock, patch

import pytest

from app.platform.work_node_journal import coerce_requests

from app.adapters.work_nodes.ec2 import Ec2WorkNodeProvider
from app.adapters.work_nodes.gce import GCEWorkNodeProvider
from app.settings_contract import ComputeMode
from tests.support.mode_adapters import build_mode_adapter
from tests.support.work_node_clouds import FakeEc2, FakeGce, client_error, patch_gce, reserve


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
        "native_machine_type": "n2-standard-4",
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


# -- Settlement of recorded requests (stage 1 reproductions, fixed in stage 4) ---------------------
#
# The stage 1 failover and stockout reproductions moved to the service (test_work_node_lifecycle.py):
# the placement loop is the service's, and each adapter sends exactly one request (send_request).


async def _unguarded_run(self, sequence):
    """These cases exercise placement with records mocked (no row): the read's sequence runs, unprotected."""
    from app.services.work_node_lifecycle import ReadResult

    value, _finished = await sequence(self)
    return ReadResult(value=value)


@pytest.mark.asyncio
async def test_ec2_an_empty_listing_after_a_created_reply_is_not_proof_of_no_vm():
    ec2 = FakeEc2()
    provider = _ec2_provider()
    with patch.object(provider, "_client", return_value=ec2):
        outcome = await provider.send_request(
            _spec(native_machine_type="m5.xlarge"), _placement("us-west-1a", "subnet-a"), idempotency="attempt-1-0"
        )
        ec2.hidden.add(outcome.instance.name)  # DescribeInstances lags the create
        requests = [
            {"key": "subnet-a", "state": "created", "idempotency": "attempt-1-0", "instance_id": outcome.instance.name}
        ]
        settled = await provider.settle_launch(requests, session_id=7)
    assert settled.state == "unknown"


@pytest.mark.asyncio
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
            coerce_requests([{"key": "attempt-1", "state": "requested", "client_token": "attempt-1"}]), session_id=7
        )
    assert outcome.state == "unknown"


@pytest.mark.asyncio
async def test_ec2_a_lost_reply_stays_unresolved_and_settles_to_its_instance():
    from botocore.exceptions import ReadTimeoutError

    ec2 = FakeEc2(run_behaviors=[("lost", ReadTimeoutError(endpoint_url="https://ec2"))])
    provider = _ec2_provider()
    with patch.object(provider, "_client", return_value=ec2):
        sent = await provider.send_request(
            _spec(native_machine_type="m5.xlarge"), _placement("us-west-1a", "subnet-a"), idempotency="attempt-1-0"
        )
        assert sent.kind == "uncertain"
        settled = await provider.settle_launch(
            coerce_requests(
                [{"key": "subnet-a", "state": "requested", "idempotency": "attempt-1-0", "region": "us-west-1"}]
            ),
            session_id=7,
        )
    assert settled.state == "created"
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


def _regions_client(*zones: str, fails: bool = False):
    """A RegionsClient double: the region's current zones, as GCE lists them (zone URLs)."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    client = MagicMock()
    if fails:
        client.get.side_effect = RuntimeError("regions.get unavailable")
    else:
        client.get.return_value = SimpleNamespace(
            zones=[f"https://www.googleapis.com/compute/v1/projects/proj/zones/{z}" for z in zones]
        )
    return client


async def _gce_target(regions, zone: str = "europe-west4-a"):
    provider = _gce_provider()
    with (
        patch.object(provider, "load_gcp_config", new=AsyncMock(return_value=provider._gcp_config)),
        patch.object(provider, "_get_gcp_credentials", return_value=object()),
        patch("google.cloud.compute_v1.RegionsClient", return_value=regions),
    ):
        return await provider.launch_target(_spec(gcp_zone=zone))


@pytest.mark.asyncio
async def test_gce_candidates_are_the_configured_regions_zones_in_the_existing_order():
    regions = _regions_client("europe-west4-a", "europe-west4-b", "europe-west4-c", "europe-west4-f")
    target = await _gce_target(regions)
    assert [p.zone for p in target.placements] == [
        "europe-west4-b",
        "europe-west4-c",
        "europe-west4-f",
        "europe-west4-a",
    ]
    assert (target.provider, target.location, target.region) == ("gce", "proj", "europe-west4")
    assert (regions.get.call_args.kwargs["project"], regions.get.call_args.kwargs["region"]) == ("proj", "europe-west4")


@pytest.mark.asyncio
async def test_gce_candidates_leave_out_zones_the_region_does_not_have():
    """Live (us-east1 has b, c and d): a suffix the region lacks is no candidate, so no read or insert is
    judged against a zone that does not exist; the established order is kept and no zone is added."""
    target = await _gce_target(_regions_client("us-east1-b", "us-east1-c", "us-east1-d"), zone="us-east1-b")
    assert [p.zone for p in target.placements] == ["us-east1-b", "us-east1-c"]


@pytest.mark.asyncio
async def test_gce_candidates_are_only_the_configured_zone_when_the_region_cannot_be_read():
    """A guessed zone is never a candidate: with the region unreadable, only the zone the deployment was configured
    with (and used) is offered, so no read or insert is judged against a zone that may not exist."""
    target = await _gce_target(_regions_client(fails=True), zone="europe-west4-c")
    assert [p.zone for p in target.placements] == ["europe-west4-c"]


@pytest.mark.asyncio
async def test_gce_region_read_is_one_bounded_attempt():
    """The SDK's default retry runs for up to 600 s; the region read makes one attempt with its own 30 s bound."""
    regions = _regions_client("europe-west4-a", "europe-west4-b")
    await _gce_target(regions)
    assert regions.get.call_count == 1
    assert regions.get.call_args.kwargs["timeout"] == 30
    assert regions.get.call_args.kwargs["retry"] is None


@pytest.mark.asyncio
async def test_gce_launch_target_uses_the_discovery_read_before_the_launch_locks():
    """A launch reads the region before it locks anything and hands the result to launch_target, which then makes
    no cloud request of its own (and still checks the discovery against the configuration it reads)."""
    provider = _gce_provider()
    regions = _regions_client("us-east1-b", "us-east1-c", "us-east1-d")
    with (
        patch.object(provider, "load_gcp_config", new=AsyncMock(return_value=provider._gcp_config)),
        patch.object(provider, "_get_gcp_credentials", return_value=object()),
        patch("google.cloud.compute_v1.RegionsClient", return_value=regions),
    ):
        discovery = await provider.launch_discovery(_spec(gcp_zone="us-east1-b"))
        assert regions.get.call_count == 1
        target = await provider.launch_target(_spec(gcp_zone="us-east1-b"), discovery=discovery)
        assert regions.get.call_count == 1
        assert [p.zone for p in target.placements] == ["us-east1-b", "us-east1-c"]
        # A discovery of another region (the configuration changed in between) is not applied to this one.
        moved = await provider.launch_target(_spec(gcp_zone="europe-west4-c"), discovery=discovery)
        assert regions.get.call_count == 1
        assert [p.zone for p in moved.placements] == ["europe-west4-c"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_gce_unreadable_region_still_launches_in_a_real_zone_with_image_compatibility_checked(fail):
    """Live (us-east1 has b, c and d): with the region unreadable, the old guessed list put us-east1-f in the
    target, its machine read failed and image compatibility came back unverifiable, refusing every launch."""
    from dataclasses import replace
    from types import SimpleNamespace

    from google.api_core.exceptions import BadRequest
    from google.cloud import compute_v1

    from app.services import machine_types

    provider = _gce_provider()
    spec = _spec(gcp_zone="us-east1-b", image_uri="projects/proj/global/images/my-image", image_id="1234")
    target = await _gce_target(
        _regions_client("us-east1-b", "us-east1-c", "us-east1-d", fails=fail), zone=spec["gcp_zone"]
    )
    reads: list = []

    def machine(**kw):
        reads.append(kw["zone"])
        if kw["zone"] not in ["us-east1-b", "us-east1-c", "us-east1-d"]:
            raise BadRequest("zone does not exist")
        return SimpleNamespace(architecture="X86_64")

    with (
        patch.object(provider, "_get_gcp_credentials", return_value=object()),
        patch.object(compute_v1, "ImagesClient") as images,
        patch.object(compute_v1, "MachineTypesClient") as machines,
    ):
        images.return_value.get.return_value = SimpleNamespace(id="1234", architecture="X86_64", guest_os_features=[])
        machines.return_value.get.side_effect = machine
        eligible = await machine_types.eligible_placements(provider, None, target, spec=spec, fresh=True)
        reason = await provider.incompatible_image(spec, replace(target, placements=eligible.placements))
    assert reason is None
    assert set(reads) <= {"us-east1-b", "us-east1-c", "us-east1-d"}


@pytest.mark.asyncio
async def test_gce_refuses_a_region_with_none_of_the_established_zones():
    from app.exceptions import ValidationError

    with pytest.raises(ValidationError):
        await _gce_target(_regions_client("europe-west4-d", "europe-west4-e"))


# -- One candidate request, one typed outcome (stage 4) --------------------------------------------


def _placement(zone, subnet=None):
    from app.platform.work_node_inventory import Placement

    return Placement(zone=zone, subnet_id=subnet)


async def _ec2_send(ec2, placement=None, token="attempt-1-a"):
    provider = _ec2_provider()
    with patch.object(provider, "_client", return_value=ec2):
        return await provider.send_request(
            _spec(native_machine_type="m5.xlarge"), placement or _placement("us-west-1a", "subnet-a"), idempotency=token
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error,kind,reason",
    [
        (client_error("InsufficientInstanceCapacity", 500), "refused", "capacity"),
        (client_error("InsufficientHostCapacity", 500), "refused", "rejected"),
        (client_error("VcpuLimitExceeded", 400), "refused", "quota"),
        (client_error("InstanceLimitExceeded", 400), "refused", "quota"),
        (client_error("UnauthorizedOperation", 403), "refused", "permission"),
        (client_error("InvalidSubnetID.NotFound", 400), "refused", "invalid_configuration"),
        (client_error("Unsupported", 400), "refused", "invalid_configuration"),
        (client_error("InternalError", 500), "uncertain", None),
        (client_error("RequestLimitExceeded", 503), "uncertain", None),
        (client_error("Unavailable", 503), "uncertain", None),
    ],
)
async def test_ec2_classifies_each_refusal_and_keeps_anything_else_uncertain(error, kind, reason):
    ec2 = FakeEc2(run_behaviors=[error])
    outcome = await _ec2_send(ec2)
    assert (outcome.kind, outcome.reason) == (kind, reason)
    assert outcome.instance is None


@pytest.mark.asyncio
async def test_ec2_a_transport_loss_is_uncertain_even_when_the_instance_was_made():
    from botocore.exceptions import ReadTimeoutError

    ec2 = FakeEc2(run_behaviors=[("lost", ReadTimeoutError(endpoint_url="https://ec2"))])
    outcome = await _ec2_send(ec2)
    assert outcome.kind == "uncertain"
    assert len(ec2.instances) == 1


@pytest.mark.asyncio
async def test_ec2_a_created_reply_carries_the_instance_its_zone_type_and_image():
    ec2 = FakeEc2()
    outcome = await _ec2_send(ec2, _placement("us-west-1c", "subnet-b"), token="attempt-1-b")
    assert outcome.kind == "created"
    (sent,) = ec2.requests()
    assert sent["NetworkInterfaces"][0]["SubnetId"] == "subnet-b"
    assert sent["ClientToken"] == "attempt-1-b"
    assert outcome.instance.zone == "us-west-1c"
    assert outcome.instance.provider_instance_id == outcome.instance.name
    assert (outcome.instance.native_type, outcome.instance.image_id) == ("m5.xlarge", "ami-0123456789abcdef0")


async def _gce_send(gce, zone="us-central1-b"):
    provider = _gce_provider()
    patches = patch_gce(gce, provider)
    with contextlib.ExitStack() as stack:
        for applied in patches:
            stack.enter_context(applied)
        return await provider.send_request(_spec(), _placement(zone), idempotency="attempt-1-" + zone)


@pytest.mark.asyncio
async def test_gce_a_finished_stockout_is_a_capacity_refusal():
    outcome = await _gce_send(FakeGce(zone_behaviors={"us-central1-b": "stockout"}))
    assert (outcome.kind, outcome.reason) == ("refused", "capacity")


@pytest.mark.asyncio
@pytest.mark.parametrize("behavior", ["running", "made", "unavailable"])
async def test_gce_an_unanswered_insert_is_uncertain_whatever_its_message_says(behavior):
    from google.api_core.exceptions import DeadlineExceeded, ServiceUnavailable

    mapping = {
        "running": "running",
        "made": ("made", DeadlineExceeded("ZONE_RESOURCE_POOL_EXHAUSTED")),
        "unavailable": ServiceUnavailable("ZONE_RESOURCE_POOL_EXHAUSTED"),
    }
    outcome = await _gce_send(FakeGce(zone_behaviors={"us-central1-b": mapping[behavior]}))
    assert outcome.kind == "uncertain"


@pytest.mark.asyncio
async def test_gce_a_synchronous_rejection_is_a_terminal_refusal():
    from google.api_core.exceptions import Forbidden

    outcome = await _gce_send(FakeGce(zone_behaviors={"us-central1-b": Forbidden("denied")}))
    assert (outcome.kind, outcome.reason) == ("refused", "permission")


@pytest.mark.asyncio
async def test_gce_a_created_insert_carries_the_instance_id_zone_and_type():
    gce = FakeGce()
    outcome = await _gce_send(gce, "us-central1-c")
    assert outcome.kind == "created"
    assert outcome.instance.zone == "us-central1-c"
    assert outcome.instance.provider_instance_id == str(gce.instances[("us-central1-c", "bioaf-worknode-7")].id)
    assert outcome.instance.native_type == "n2-standard-4"
    assert outcome.operation


# -- Observing a bound instance (stage 4 readiness) ------------------------------------------------


def _binding(name, zone, **over):
    binding = {
        "instance_name": name,
        "zone": zone,
        "location": "proj",
        "provider_instance_id": None,
        "launch_attempt_id": "attempt-1",
        "session_id": 7,
        "user_id": 3,
        "sync_route": "public",
    }
    binding.update(over)
    return binding


@pytest.mark.asyncio
async def test_ec2_a_terminated_instance_is_still_the_recorded_target_without_its_network_attachment():
    """Live (AWS throwaway): EC2 reports a terminated instance with no subnet, VPC, groups or profile, so a Stop's
    confirmation read must judge it by what it still reports (ID, tags, installation, zone); otherwise every Stop
    of an EC2 launch recorded by subnet ends delete_unconfirmed with the instance already gone."""
    from app.platform.work_node_evidence import DELETION_DELETED

    ec2 = FakeEc2()
    outcome = await _ec2_send(ec2)
    iid = outcome.instance.name
    provider = _ec2_provider()
    recorded = _binding(
        iid,
        "us-west-1a",
        provider_instance_id=iid,
        provider="ec2",
        subnets=["subnet-a"],
        pairs=[(None, "subnet-a")],
        network="vpc-1",
    )
    with patch.object(provider, "_client", return_value=ec2):
        ec2.boot(iid, "34.0.0.9")
        running = await provider.observe_instance(recorded)
        ec2.terminate_instances(InstanceIds=[iid])
        gone = await provider.observe_instance(recorded)
        elsewhere = await provider.observe_instance({**recorded, "zone": "us-west-1c"})
        other_launch = await provider.observe_instance({**recorded, "launch_attempt_id": "attempt-2"})
    assert running.identity_matches
    assert (gone.state, gone.deletion, gone.identity_matches) == ("terminated", DELETION_DELETED, True)
    # What the instance still reports is still judged.
    assert not elsewhere.identity_matches and not other_launch.identity_matches


@pytest.mark.asyncio
async def test_ec2_a_live_instance_without_its_recorded_subnet_is_not_the_target():
    ec2 = FakeEc2()
    outcome = await _ec2_send(ec2)
    iid = outcome.instance.name
    provider = _ec2_provider()
    recorded = _binding(
        iid, "us-west-1a", provider_instance_id=iid, provider="ec2", subnets=["subnet-a"], pairs=[(None, "subnet-a")]
    )
    with patch.object(provider, "_client", return_value=ec2):
        ec2.boot(iid, "34.0.0.9")
        ec2.instances[iid].pop("SubnetId")
        missing = await provider.observe_instance(recorded)
    assert not missing.identity_matches


@pytest.mark.asyncio
async def test_ec2_observation_reports_state_addresses_type_and_identity():
    ec2 = FakeEc2()
    outcome = await _ec2_send(ec2)
    iid = outcome.instance.name
    provider = _ec2_provider()
    with patch.object(provider, "_client", return_value=ec2):
        pending = await provider.observe_instance(_binding(iid, "us-west-1a", provider_instance_id=iid))
        ec2.boot(iid, "34.0.0.9")
        running = await provider.observe_instance(_binding(iid, "us-west-1a", provider_instance_id=iid))
        other = await provider.observe_instance(_binding(iid, "us-west-1a", launch_attempt_id="attempt-2"))
        ec2.describe_failures = 1
        unreadable = await provider.observe_instance(_binding(iid, "us-west-1a"))
        gone = await provider.observe_instance(_binding("i-0000000000000dead", "us-west-1a"))
    assert pending.state == "pending"
    assert (running.state, running.external_address, running.native_type, running.instance_id) == (
        "running",
        "34.0.0.9",
        "m5.xlarge",
        iid,
    )
    assert running.identity_matches and not other.identity_matches
    assert unreadable.state == "unknown"
    assert gone.state == "absent"


@pytest.mark.asyncio
async def test_gce_observation_reports_state_addresses_type_gpu_and_identity():
    gce = FakeGce()
    await _gce_send(gce)
    provider = _gce_provider()
    real_id = str(gce.instances[("us-central1-b", "bioaf-worknode-7")].id)
    patches = patch_gce(gce, provider)
    with contextlib.ExitStack() as stack:
        for applied in patches:
            stack.enter_context(applied)
        pending = await provider.observe_instance(_binding("bioaf-worknode-7", "us-central1-b"))
        gce.boot("us-central1-b", "bioaf-worknode-7", "34.1.2.3")
        running = await provider.observe_instance(
            _binding("bioaf-worknode-7", "us-central1-b", provider_instance_id=real_id)
        )
        replaced = await provider.observe_instance(
            _binding("bioaf-worknode-7", "us-central1-b", provider_instance_id="1")
        )
        gce.get_failures = 1
        unreadable = await provider.observe_instance(_binding("bioaf-worknode-7", "us-central1-b"))
        gone = await provider.observe_instance(_binding("bioaf-worknode-9", "us-central1-b"))
    assert pending.state == "pending"
    assert (running.state, running.external_address, running.native_type, running.gpu_count) == (
        "running",
        "34.1.2.3",
        "n2-standard-4",
        0,
    )
    assert running.identity_matches and not replaced.identity_matches
    assert unreadable.state == "unknown"
    assert gone.state == "absent"


# -- Review round 2: the whole deployment is validated, and settlement is this attempt's own --------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"subnets": [("subnet-a", "us-east-1a")]},
        {"subnets": [("subnet-a", "us-west-1a"), ("subnet-b", "us-east-1b")]},
        {"drop": "aws_work_node_instance_profile"},
        {"drop": "aws_account_id"},
        {"drop": "aws_region"},
    ],
)
async def test_ec2_never_launches_on_part_of_a_deployment_or_outside_its_region(change):
    from app.exceptions import ValidationError

    provider = _ec2_provider(change.get("subnets", [("subnet-a", "us-west-1a")]))
    if "drop" in change:
        provider._aws_config.pop(change["drop"])
    with (
        patch.object(provider, "load_config", AsyncMock(return_value=provider._aws_config)),
        pytest.raises(ValidationError),
    ):
        await provider.launch_target(_spec())


@pytest.mark.asyncio
async def test_gce_settlement_never_takes_another_attempts_vm_under_the_fixed_name():
    from google.cloud import compute_v1

    gce = FakeGce()
    resource = compute_v1.Instance()
    resource.name = "bioaf-worknode-7"
    resource.labels = {"bioaf-session": "7", "bioaf-launch": "attempt-old", "bioaf-managed": "true"}
    gce._make("us-central1-b", resource)
    provider = _gce_provider()
    requests = [{"key": "us-central1-b", "zone": "us-central1-b", "project": "proj", "state": "requested"}]
    patches = patch_gce(gce, provider)
    with contextlib.ExitStack() as stack:
        for applied in patches:
            stack.enter_context(applied)
        outcome = await provider.settle_launch(requests, session_id=7, attempt_id="attempt-1")
    assert outcome.state == "unknown"


@pytest.mark.asyncio
async def test_gce_settlement_reads_the_recorded_operation_and_ignores_older_inserts():
    from datetime import datetime, timedelta, timezone
    from unittest.mock import MagicMock

    provider = _gce_provider()
    sent = datetime.now(timezone.utc)
    link = "https://www.googleapis.com/compute/v1/projects/proj/zones/us-central1-b/instances/bioaf-worknode-7"
    from google.cloud import compute_v1

    failed = {"errors": [{"code": "ZONE_RESOURCE_POOL_EXHAUSTED", "message": "failed"}]}
    # As the SDK reports them (``compute_v1.Operation``): a failed insert names no VM.
    older_failed = compute_v1.Operation(
        status=compute_v1.Operation.Status.DONE,
        error=failed,
        insert_time=(sent - timedelta(hours=1)).isoformat(),
        operation_type="insert",
        target_link=link,
    )
    zone_ops = MagicMock()
    zone_ops.list.return_value = [older_failed]
    instances = MagicMock()
    from google.api_core.exceptions import NotFound

    instances.get.side_effect = NotFound("gone")
    unanswered = {
        "key": "us-central1-b",
        "zone": "us-central1-b",
        "location": "proj",
        "state": "requested",
        "sent_at": sent.isoformat(),
    }
    with (
        patch("google.cloud.compute_v1.ZoneOperationsClient", return_value=zone_ops),
        patch("google.cloud.compute_v1.InstancesClient", return_value=instances),
        patch.object(provider, "_get_gcp_credentials", return_value=MagicMock()),
    ):
        # An earlier attempt's failed insert is not this request's answer: still unknown, never "none".
        assert (await provider.settle_launch(coerce_requests([unanswered]), session_id=7)).state == "unknown"
        # As GCE returns an operation read by its reference: that operation, dated after the send.
        zone_ops.get.return_value = compute_v1.Operation(
            name="operation-77",
            status=compute_v1.Operation.Status.DONE,
            error=failed,
            operation_type="insert",
            target_link=link,
            insert_time=(sent + timedelta(seconds=5)).isoformat(),
        )
        recorded = {**unanswered, "operation": "operation-77"}
        assert (await provider.settle_launch(coerce_requests([recorded]), session_id=7)).state == "none"
    assert zone_ops.get.call_args.kwargs["operation"] == "operation-77"


@pytest.mark.asyncio
async def test_an_uncertain_answer_keeps_its_operation_reference_for_settlement(session, comp_bio_user):
    from app.database import async_session_factory
    from app.models.notebook_session import ComputeSession
    from app.platform.work_node_inventory import RequestOutcome
    from app.platform.work_node_journal import LaunchRequest, read_journal
    from app.services import work_node_lifecycle, work_node_records

    node = ComputeSession(
        user_id=comp_bio_user.id,
        organization_id=comp_bio_user.organization_id,
        session_type="ssh",
        resource_profile="custom",
        machine_type="n2-standard-4",
        cpu_cores=4,
        memory_gb=16,
        status="starting",
        launch_attempt_id="attempt-1",
        provider_metadata={"launch_journal": {"version": 2, "requests": []}},
    )
    reserve(node)
    session.add(node)
    await session.commit()
    entry = LaunchRequest(key="us-central1-b", state="requested", zone="us-central1-b")
    await work_node_records.open_request(
        async_session_factory, node_id=node.id, org_id=node.organization_id, attempt_id="attempt-1", entry=entry
    )
    await work_node_lifecycle._record_answer(
        async_session_factory,
        node.id,
        node.organization_id,
        "attempt-1",
        entry,
        RequestOutcome("uncertain", operation="operation-us-central1-b-x"),
    )
    await session.refresh(node)
    (request,) = read_journal(node.provider_metadata).requests
    assert (request.state, request.operation) == ("requested", "operation-us-central1-b-x")


# -- Review round 2: machine parity (offerings, image compatibility, GPU model) ----------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "image,shape,why",
    [
        (
            {"Architecture": "arm64"},
            {"ProcessorInfo": {"SupportedArchitectures": ["x86_64"]}, "SupportedBootModes": ["legacy-bios", "uefi"]},
            "architecture",
        ),
        (
            {"Architecture": "x86_64", "BootMode": "uefi"},
            {"ProcessorInfo": {"SupportedArchitectures": ["x86_64"]}, "SupportedBootModes": ["legacy-bios"]},
            "boot_mode",
        ),
        (
            {"Architecture": "x86_64"},
            {"ProcessorInfo": {"SupportedArchitectures": ["x86_64"]}, "SupportedBootModes": ["legacy-bios", "uefi"]},
            None,
        ),
        ({"Architecture": "x86_64"}, {"ProcessorInfo": {"SupportedArchitectures": ["x86_64"]}}, "unverifiable"),
    ],
)
async def test_ec2_refuses_an_image_that_cannot_boot_on_the_instance_type(image, shape, why):
    from unittest.mock import MagicMock

    provider = _ec2_provider()
    ec2 = MagicMock()
    ec2.describe_images.return_value = {"Images": [image]}
    ec2.describe_instance_types.return_value = {"InstanceTypes": [shape]}
    with patch.object(provider, "_client", return_value=ec2):
        got = await provider.incompatible_image({"native_machine_type": "m5.xlarge", "image_id": "ami-1"}, None)
    assert got == why


@pytest.mark.asyncio
async def test_gce_offers_only_zones_with_the_machine_and_its_accelerator():
    from unittest.mock import MagicMock

    from google.api_core.exceptions import NotFound

    from app.platform.work_node_inventory import LaunchTarget, Placement

    provider = _gce_provider()
    machines, accelerators = MagicMock(), MagicMock()
    machines.get.side_effect = lambda project, zone, machine_type: (
        (_ for _ in ()).throw(NotFound("x")) if zone == "us-central1-c" else MagicMock()
    )
    accelerators.get.side_effect = lambda project, zone, accelerator_type: (
        (_ for _ in ()).throw(NotFound("x")) if zone == "us-central1-f" else MagicMock()
    )
    target = LaunchTarget(
        "gce",
        "proj",
        "us-central1",
        tuple(Placement(zone=z) for z in ("us-central1-b", "us-central1-c", "us-central1-f")),
    )
    with (
        patch("google.cloud.compute_v1.MachineTypesClient", return_value=machines),
        patch("google.cloud.compute_v1.AcceleratorTypesClient", return_value=accelerators),
        patch.object(provider, "_get_gcp_credentials", return_value=MagicMock()),
    ):
        offered = await provider.offered_zones(
            {"native_machine_type": "n1-standard-8", "accelerator_type": "nvidia-tesla-t4"}, target
        )
    assert offered == {"us-central1-b"}


@pytest.mark.asyncio
async def test_gce_refuses_an_image_of_another_architecture():
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from app.platform.work_node_inventory import LaunchTarget, Placement

    provider = _gce_provider()
    images, machines = MagicMock(), MagicMock()
    images.get.return_value = SimpleNamespace(architecture="ARM64")
    machines.get.return_value = SimpleNamespace(architecture="")
    target = LaunchTarget("gce", "proj", "us-central1", (Placement(zone="us-central1-b"),))
    with (
        patch("google.cloud.compute_v1.ImagesClient", return_value=images),
        patch("google.cloud.compute_v1.MachineTypesClient", return_value=machines),
        patch.object(provider, "_get_gcp_credentials", return_value=MagicMock()),
    ):
        why = await provider.incompatible_image(
            {"native_machine_type": "n2-standard-4", "image_uri": "projects/proj/global/images/img"}, target
        )
    assert why == "architecture"


def test_a_vm_with_the_right_gpu_count_but_another_model_is_a_mismatch():
    from app.services.work_node_lifecycle import mismatch

    allocation = {"native_type": "n1-standard-8", "gpu_count": 1, "accelerator_type": "nvidia-tesla-t4"}
    assert mismatch("n1-standard-8", allocation, 1, "nvidia-tesla-v100")
    assert not mismatch("n1-standard-8", allocation, 1, "nvidia-tesla-t4")


@pytest.mark.asyncio
async def test_an_incompatible_image_sends_nothing():
    from unittest.mock import MagicMock

    from app.platform.work_node_inventory import LaunchTarget, Placement
    from app.services import work_node_lifecycle

    adapter = MagicMock()
    adapter.offered_zones = AsyncMock(return_value=None)
    adapter.incompatible_image = AsyncMock(return_value="architecture")
    adapter.send_request = AsyncMock()
    placed = await work_node_lifecycle.place(
        adapter,
        None,
        node_id=1,
        org_id=1,
        attempt_id="a",
        vm_spec={},
        target=LaunchTarget("gce", "proj", "us-central1", (Placement(zone="us-central1-b"),)),
        expected_launch={
            "target": LaunchTarget("gce", "proj", "us-central1", (Placement(zone="us-central1-b"),)).to_dict()
        },
    )
    assert (placed.kind, placed.reason) == ("refused", "invalid_configuration")
    adapter.send_request.assert_not_awaited()


@pytest.mark.asyncio
async def test_ec2_never_launches_from_a_torn_down_compute_deployments_leftover_keys():
    """Compute teardown keeps the networking keys (only cluster identity is cleared): a launch refuses them."""
    from app.exceptions import ValidationError

    provider = _ec2_provider([("subnet-a", "us-west-1a")])
    config = {**(provider._aws_config or {}), "compute_deployed": "false"}
    with (
        patch.object(provider, "load_config", AsyncMock(return_value=config)),
        pytest.raises(ValidationError),
    ):
        await provider.launch_target(_spec())


def test_a_refusal_after_sdk_retries_stays_uncertain():
    """Review round 3: an earlier send of the same request may have been accepted; never fail over on it."""
    from app.adapters.work_nodes.ec2 import classify_run_instances_error

    exc = client_error("InsufficientInstanceCapacity", 500)
    assert classify_run_instances_error(exc) == ("refused", "capacity")
    exc.response["ResponseMetadata"]["RetryAttempts"] = 2
    assert classify_run_instances_error(exc) == ("uncertain", None)


@pytest.mark.asyncio
async def test_unreadable_compatibility_facts_are_never_taken_as_compatible():
    from unittest.mock import MagicMock

    provider = _ec2_provider()
    ec2 = MagicMock()
    ec2.describe_images.side_effect = RuntimeError("denied")
    with patch.object(provider, "_client", return_value=ec2):
        why = await provider.incompatible_image({"native_machine_type": "m5.xlarge", "image_id": "ami-1"}, None)
    assert why == "unverifiable"


@pytest.mark.asyncio
async def test_gce_refuses_an_image_without_the_boot_features_its_machine_family_needs():
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from app.platform.work_node_inventory import LaunchTarget, Placement

    provider = _gce_provider()
    images, machines = MagicMock(), MagicMock()
    images.get.return_value = SimpleNamespace(
        architecture="X86_64", guest_os_features=[SimpleNamespace(type_="UEFI_COMPATIBLE")]
    )
    machines.get.return_value = SimpleNamespace(architecture="X86_64")
    target = LaunchTarget(
        "gce", "proj", "us-central1", (Placement(zone="us-central1-b"), Placement(zone="us-central1-c"))
    )
    with (
        patch("google.cloud.compute_v1.ImagesClient", return_value=images),
        patch("google.cloud.compute_v1.MachineTypesClient", return_value=machines),
        patch.object(provider, "_get_gcp_credentials", return_value=MagicMock()),
    ):
        spec = {"native_machine_type": "c3-standard-8", "image_uri": "projects/proj/global/images/img"}
        assert await provider.incompatible_image(spec, target) == "boot_features"
        assert machines.get.call_count == 2  # every candidate zone is checked
        spec["native_machine_type"] = "n2-standard-4"
        assert await provider.incompatible_image(spec, target) is None


@pytest.mark.asyncio
async def test_listing_and_launch_share_one_availability_decision():
    from unittest.mock import MagicMock

    from app.platform.work_node_inventory import LaunchTarget, Placement
    from app.services.machine_types import availability_on, resolve_machine

    adapter = MagicMock()
    adapter.offered_zones = AsyncMock(return_value=set())
    target = LaunchTarget("gce", "proj", "us-central1", (Placement(zone="us-central1-b"),))
    resolved = resolve_machine("n2-standard-4", "gcp")
    assert await availability_on(adapter, resolved, target) == (False, "not_offered")
    await availability_on(adapter, resolved, target)
    assert adapter.offered_zones.await_count == 1  # cached for this exact target


@pytest.mark.asyncio
async def test_ec2_requests_use_the_targets_deployment_snapshot_not_a_later_configuration():
    """Review round 4: subnet, security group and profile always come from one deployment read."""
    from unittest.mock import AsyncMock

    from app.services import work_node_lifecycle

    ec2 = FakeEc2()
    provider = _ec2_provider([("subnet-a", "us-west-1a")])
    with patch.object(provider, "load_config", AsyncMock(return_value=provider._aws_config)):
        target = await provider.launch_target(_spec())
    provider._aws_config = {**provider._aws_config, "aws_work_node_security_group_id": "sg-refreshed"}
    with (
        patch.object(provider, "_client", return_value=ec2),
        patch.object(work_node_lifecycle.records, "open_request", AsyncMock(return_value=True)),
        patch.object(work_node_lifecycle._DurableRead, "run", _unguarded_run),
        patch.object(work_node_lifecycle.records, "update_journal", AsyncMock(return_value=None)),
        patch.object(provider, "incompatible_image", AsyncMock(return_value=None)),
        patch.object(provider, "offered_zones", AsyncMock(return_value=None)),
    ):
        await work_node_lifecycle.place(
            provider,
            None,
            node_id=7,
            org_id=1,
            attempt_id="attempt-1",
            vm_spec=_spec(native_machine_type="m5.xlarge"),
            target=target,
            expected_launch={"target": target.to_dict()},
        )
    (request,) = ec2.requests()
    assert request["NetworkInterfaces"][0]["Groups"][0] == "sg-1"


def test_an_instance_without_zone_evidence_is_not_the_recorded_target():
    from app.platform.work_node_inventory import target_mismatch

    binding = {
        "provider_instance_id": "i-1",
        "session_id": 7,
        "user_id": 3,
        "launch_attempt_id": "a",
        "zone": "us-west-1a",
    }
    labels = {"bioaf-managed": "true", "bioaf-session": "7", "bioaf-user": "3", "bioaf-launch": "a"}
    assert target_mismatch(binding, instance_id="i-1", labels=labels, zone=None) == "deployment"
    assert target_mismatch(binding, instance_id="i-1", labels=labels, zone="us-west-1a") is None


@pytest.mark.asyncio
async def test_gce_a_zone_without_the_machine_never_blocks_a_launch_the_other_zones_offer():
    """Review round 4: compatibility is judged only where the machine is offered."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from google.api_core.exceptions import NotFound

    from app.platform.work_node_inventory import LaunchTarget, Placement

    provider = _gce_provider()
    images, machines = MagicMock(), MagicMock()
    images.get.return_value = SimpleNamespace(architecture="X86_64", guest_os_features=[])

    def machine(project, zone, machine_type):
        if zone == "us-central1-f":
            raise NotFound("not here")
        return SimpleNamespace(architecture="X86_64")

    machines.get.side_effect = machine
    zones = ("us-central1-b", "us-central1-c", "us-central1-f", "us-central1-a")
    target = LaunchTarget("gce", "proj", "us-central1", tuple(Placement(zone=z) for z in zones))
    with (
        patch("google.cloud.compute_v1.ImagesClient", return_value=images),
        patch("google.cloud.compute_v1.MachineTypesClient", return_value=machines),
        patch.object(provider, "_get_gcp_credentials", return_value=MagicMock()),
    ):
        spec = {"native_machine_type": "n2-standard-4", "image_uri": "projects/proj/global/images/img"}
        assert await provider.incompatible_image(spec, target) is None


@pytest.mark.asyncio
async def test_gce_refuses_a_launch_once_the_pinned_images_name_holds_another_image():
    """Review round 5: an observable replacement stops the launch before anything is sent."""
    from types import SimpleNamespace
    from unittest.mock import MagicMock

    from app.platform.work_node_inventory import LaunchTarget, Placement

    provider = _gce_provider()
    images, machines = MagicMock(), MagicMock()
    images.get.return_value = SimpleNamespace(id=999, architecture="X86_64", guest_os_features=[])
    machines.get.return_value = SimpleNamespace(architecture="X86_64")
    target = LaunchTarget("gce", "proj", "us-central1", (Placement(zone="us-central1-b"),))
    with (
        patch("google.cloud.compute_v1.ImagesClient", return_value=images),
        patch("google.cloud.compute_v1.MachineTypesClient", return_value=machines),
        patch.object(provider, "_get_gcp_credentials", return_value=MagicMock()),
    ):
        spec = {
            "native_machine_type": "n2-standard-4",
            "image_uri": "projects/proj/global/images/img",
            "image_id": "123",
        }
        assert await provider.incompatible_image(spec, target) == "image_replaced"


@pytest.mark.asyncio
async def test_ec2_inventory_never_lists_an_image_builder():
    from unittest.mock import MagicMock

    provider = _ec2_provider()
    ec2 = MagicMock()
    ec2.get_paginator.return_value.paginate.return_value = [
        {
            "Reservations": [
                {
                    "Instances": [
                        {
                            "InstanceId": "i-packer",
                            "Tags": [
                                {"Key": "bioaf-managed", "Value": "true"},
                                {"Key": "bioaf-role", "Value": "image-builder"},
                            ],
                        }
                    ]
                },
                # Review round 6: a managed instance with no session and no role is kept (unclassified).
                {"Instances": [{"InstanceId": "i-unknown", "Tags": [{"Key": "bioaf-managed", "Value": "true"}]}]},
                {
                    "Instances": [
                        {
                            "InstanceId": "i-node",
                            "Tags": [{"Key": "bioaf-managed", "Value": "true"}, {"Key": "bioaf-session", "Value": "7"}],
                        }
                    ]
                },
            ]
        }
    ]
    with patch.object(provider, "_client", return_value=ec2):
        listed = await provider.inventory_instances()
    assert [i.name for i in listed] == ["i-unknown", "i-node"]


@pytest.mark.asyncio
async def test_a_launch_revalidates_offerings_instead_of_reusing_the_listing_cache():
    from unittest.mock import MagicMock

    from app.platform.work_node_inventory import LaunchTarget, Placement
    from app.services import work_node_lifecycle
    from app.services.machine_types import availability_on, resolve_machine

    adapter = MagicMock()
    adapter.offered_zones = AsyncMock(return_value={"us-central1-b"})
    target = LaunchTarget("gce", "proj", "us-central1", (Placement(zone="us-central1-b"),))
    await availability_on(adapter, resolve_machine("n2-standard-4", "gcp"), target)  # the listing caches it
    adapter.offered_zones.return_value = set()  # withdrawn since the listing read it
    adapter.incompatible_image = AsyncMock(return_value=None)
    adapter.send_request = AsyncMock()
    spec = {"machine_type": "n2-standard-4", "native_machine_type": "n2-standard-4"}
    with patch("app.services.machine_types.work_node_provider", return_value="gcp"):
        placed = await work_node_lifecycle.place(
            adapter,
            None,
            node_id=1,
            org_id=1,
            attempt_id="a",
            vm_spec=spec,
            target=target,
            expected_launch={"target": target.to_dict()},
        )
    assert adapter.offered_zones.await_count == 2  # read again for the launch
    assert (placed.kind, placed.reason) == ("refused", "invalid_configuration")
    adapter.send_request.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("offered", [set(), {"us-central1-f"}, {"us-central1-b"}, None])
async def test_the_listing_and_a_launch_decide_availability_the_same_way(offered):
    """Review round 7: one owner (machine_types.eligible_placements) decides for the listing and for
    place(); for every provider answer they agree on whether the machine can launch here."""
    from unittest.mock import MagicMock

    from app.platform.work_node_inventory import LaunchTarget, Placement
    from app.services import machine_types, work_node_lifecycle

    target = LaunchTarget("gce", "proj", "us-central1", (Placement(zone="us-central1-b"),))
    adapter = MagicMock()
    adapter.offered_zones = AsyncMock(return_value=offered)
    adapter.incompatible_image = AsyncMock(return_value=None)
    adapter.send_request = AsyncMock(return_value=MagicMock(kind="refused", reason="rejected", detail=""))
    machine_types._OFFERINGS.clear()
    listed, _ = await machine_types.availability_on(
        adapter, machine_types.resolve_machine("n2-standard-4", "gcp"), target
    )
    spec = {"machine_type": "n2-standard-4", "native_machine_type": "n2-standard-4"}
    with (
        patch("app.services.machine_types.work_node_provider", return_value="gcp"),
        patch.object(work_node_lifecycle.records, "open_request", AsyncMock(return_value=True)),
        patch.object(work_node_lifecycle._DurableRead, "run", _unguarded_run),
        patch.object(work_node_lifecycle, "_record_answer", AsyncMock()),
    ):
        await work_node_lifecycle.place(
            adapter,
            None,
            node_id=1,
            org_id=1,
            attempt_id="a",
            vm_spec=spec,
            target=target,
            expected_launch={"target": target.to_dict()},
        )
    assert listed == bool(adapter.send_request.await_count)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "doc",
    [
        # One subnet listed under two zones: two candidates would share one journal entry.
        _subnets_doc(("subnet-a", "us-west-1a"), ("subnet-a", "us-west-1c")),
        _subnets_doc(("subnet-a", "us-west-1a"), ("", "us-west-1c")),  # a blank subnet
        _subnets_doc(("subnet-a", "us-west-1a"), ("  ", "us-west-1c")),
        _subnets_doc(("subnet-a", "us-west-1a"), ("subnet-b", "")),  # a blank zone
        _subnets_doc(("subnet-a", "us-west-1a"), vpc=""),  # no VPC to check every VM against
        _subnets_doc(("subnet-a", "us-west-1a"), vpc="  "),
    ],
)
async def test_a_candidate_document_that_cannot_identify_each_request_refuses_the_launch(doc):
    from app.exceptions import ValidationError

    with pytest.raises(ValidationError):
        await _ec2_target({"aws_work_node_subnets": doc})


@pytest.mark.asyncio
async def test_candidates_sharing_one_request_key_send_nothing_and_record_nothing():
    """Through place(): two candidates with one key would share one journal entry, so a paid VM's request
    could be overwritten by another's answer. Nothing is opened or sent."""
    from unittest.mock import MagicMock

    from app.platform.work_node_inventory import LaunchTarget, Placement
    from app.services import work_node_lifecycle

    adapter = MagicMock()
    adapter.offered_zones = AsyncMock(return_value=None)
    adapter.incompatible_image = AsyncMock(return_value=None)
    adapter.send_request = AsyncMock()
    opened = AsyncMock(return_value=True)
    target = LaunchTarget(
        "ec2",
        "111122223333",
        "us-west-1",
        (Placement(zone="us-west-1a", subnet_id="subnet-a"), Placement(zone="us-west-1c", subnet_id="subnet-a")),
        network="vpc-1",
    )
    with patch.object(work_node_lifecycle.records, "open_request", opened):
        placed = await work_node_lifecycle.place(
            adapter,
            None,
            node_id=1,
            org_id=1,
            attempt_id="a",
            vm_spec={},
            target=target,
            expected_launch={"target": target.to_dict()},
        )
    assert (placed.kind, placed.reason) == ("refused", "invalid_configuration")
    adapter.send_request.assert_not_awaited()
    opened.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "subnet,vpc", [(None, None), ("subnet-other", None), (None, "vpc-other"), ("subnet-a", "vpc-1")]
)
async def test_a_terminated_instance_may_omit_its_network_but_never_contradict_it(subnet, vpc):
    """EC2 drops a terminated instance's subnet and VPC, so their absence is accepted; a terminated instance that
    still reports a different subnet or VPC is not the recorded VM and gives no release proof."""
    from app.platform.work_node_inventory import release_proof

    ec2 = FakeEc2()
    reply = await _ec2_send(ec2)
    iid = reply.instance.name
    provider = _ec2_provider()
    recorded = _binding(
        iid,
        "us-west-1a",
        provider_instance_id=iid,
        provider="ec2",
        account="111122223333",
        region="us-west-1",
        subnets=["subnet-a"],
        pairs=[("us-west-1a", "subnet-a")],
        network="vpc-1",
    )
    with patch.object(provider, "_client", return_value=ec2):
        ec2.boot(iid)
        assert (await provider.observe_instance(recorded)).identity_matches
        ec2.terminate_instances(InstanceIds=[iid])
        assert (await provider.observe_instance(recorded)).state == "terminated"
        inst = ec2.instances[iid]
        inst["_terminate_reads"] = None
        if subnet:
            inst["SubnetId"] = subnet
        if vpc:
            inst["VpcId"] = vpc
        result = await provider.observe_instance(recorded)
    accepted = release_proof(recorded, result, at="2026-12-30T00:00:00+00:00") is not None
    assert accepted == (subnet in (None, "subnet-a") and vpc in (None, "vpc-1"))
