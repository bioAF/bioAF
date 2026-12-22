"""Independent host verification for a Work Node, with the application down (step 11, stage 5.3).

Two outages: the database readable (the documented projection query is the trusted record) and the
database down too (the provider's own record of the original creation establishes the immutable ID).
Either way the current instance must agree on identity and its published fingerprint; anything
missing, altered, ambiguous or denied refuses verification. Nothing here acts on a node.
"""

import json
from unittest.mock import MagicMock

import pytest
from sqlalchemy import text

from app.adapters.work_nodes.node_ssh import generate_node_identity
from app.models.notebook_session import ComputeSession
from app.services.session_credential_service import SessionCredentialService
from app.services.work_node_host_verification import (
    BINDING_QUERY,
    binding_from_database,
    verify_ec2,
    verify_gce,
)

IDENTITY = generate_node_identity()
FINGERPRINT = SessionCredentialService.key_fingerprint(IDENTITY.host_public_key)
INSTALLATION = "111122223333-us-west-1"
LAUNCHER = "arn:aws:iam::111122223333:role/bioaf-backend"
GCE_LAUNCHER = "bioaf-backend@proj.iam.gserviceaccount.com"
CREATED = "2026-12-21T10:00:00Z"


def _ec2_instance(**over):
    tags = {
        "bioaf-session": "7",
        "bioaf-user": "3",
        "bioaf-launch": "attempt-1",
        "bioaf:installation": INSTALLATION,
        "bioaf-host-key-sha256": FINGERPRINT,
    }
    tags.update(over.pop("tags", {}))
    inst = {
        "InstanceId": "i-0abc",
        "Placement": {"AvailabilityZone": "us-west-1a"},
        "State": {"Name": "running"},
        "PublicIpAddress": "34.0.0.9",
        "NetworkInterfaces": [{"Attachment": {"DeviceIndex": 0, "AttachTime": "2026-12-21T10:00:20+00:00"}}],
        "Tags": [{"Key": k, "Value": v} for k, v in tags.items() if v is not None],
    }
    inst.update(over)
    return inst


def _ec2(instance=None, events=None, describe_error=None, trail_error=None):
    ec2, trail = MagicMock(), MagicMock()
    if describe_error:
        ec2.describe_instances.side_effect = describe_error
    else:
        ec2.describe_instances.return_value = {
            "Reservations": [{"OwnerId": "111122223333", "Instances": [instance or _ec2_instance()]}]
        }
    if trail_error:
        trail.lookup_events.side_effect = trail_error
    else:
        trail.lookup_events.return_value = {"Events": events if events is not None else []}
    return ec2, trail


def _run_instances_event(instance_id="i-0abc", tags=None, error=None, by=LAUNCHER, at=CREATED):
    tags = tags or {
        "bioaf-session": "7",
        "bioaf-user": "3",
        "bioaf-launch": "attempt-1",
        "bioaf-host-key-sha256": FINGERPRINT,
        "bioaf:installation": INSTALLATION,  # RunInstances carries the ownership tag
    }
    detail = {
        "eventName": "RunInstances",
        "eventTime": at,
        "userIdentity": {"type": "AssumedRole", "sessionContext": {"sessionIssuer": {"arn": by}}},
        "requestParameters": {
            "tagSpecificationSet": {
                "items": [{"resourceType": "instance", "tags": [{"key": k, "value": v} for k, v in tags.items()]}]
            }
        },
        "responseElements": None if error else {"instancesSet": {"items": [{"instanceId": instance_id}]}},
    }
    if error:
        detail["errorCode"] = error
    return {"EventName": "RunInstances", "CloudTrailEvent": json.dumps(detail)}


BINDING = {
    "instance_name": "i-0abc",
    "zone": "us-west-1a",
    "location": "111122223333",
    "provider_instance_id": "i-0abc",
    "launch_attempt_id": "attempt-1",
    "session_id": 7,
    "user_id": 3,
    "host_public_key": IDENTITY.host_public_key,
}


def test_ec2_verification_from_the_recorded_binding():
    ec2, trail = _ec2()
    result = verify_ec2(ec2, trail, instance_id="i-0abc", installation=INSTALLATION, binding=BINDING)
    assert result.verified and result.fingerprint == FINGERPRINT and result.address == "34.0.0.9"
    trail.lookup_events.assert_not_called()


@pytest.mark.parametrize(
    "instance,why",
    [
        (_ec2_instance(tags={"bioaf-host-key-sha256": "SHA256:forged"}), "fingerprint"),
        (_ec2_instance(tags={"bioaf-host-key-sha256": None}), "fingerprint"),  # legacy: nothing published
        (_ec2_instance(tags={"bioaf-launch": "attempt-2"}), "identity"),
        (_ec2_instance(InstanceId="i-0other"), "identity"),
        (_ec2_instance(tags={"bioaf:installation": "999999999999-us-west-1"}), "identity"),
    ],
)
def test_ec2_verification_refuses_altered_missing_or_foreign_evidence(instance, why):
    ec2, trail = _ec2(instance)
    result = verify_ec2(ec2, trail, instance_id="i-0abc", installation=INSTALLATION, binding=BINDING)
    assert not result.verified and why in result.reason


def test_ec2_verification_with_the_database_down_uses_the_original_creation_event():
    ec2, trail = _ec2(events=[_run_instances_event()])
    result = verify_ec2(
        ec2,
        trail,
        instance_id="i-0abc",
        installation=INSTALLATION,
        binding=None,
        session_id=7,
        user_id=3,
        launcher=LAUNCHER,
    )
    assert result.verified and result.fingerprint == FINGERPRINT
    kwargs = trail.lookup_events.call_args.kwargs
    assert kwargs["LookupAttributes"] == [{"AttributeKey": "ResourceName", "AttributeValue": "i-0abc"}]


@pytest.mark.parametrize(
    "events,trail_error",
    [
        ([], None),  # expired or never recorded
        ([_run_instances_event(), _run_instances_event()], None),  # ambiguous
        (
            [
                _run_instances_event(
                    tags={
                        "bioaf-session": "8",
                        "bioaf-user": "3",
                        "bioaf-launch": "a",
                        "bioaf-host-key-sha256": FINGERPRINT,
                    }
                )
            ],
            None,
        ),
        (
            [
                _run_instances_event(
                    tags={
                        "bioaf-session": "7",
                        "bioaf-user": "3",
                        "bioaf-launch": "attempt-1",
                        "bioaf-host-key-sha256": "SHA256:other",
                    }
                )
            ],
            None,
        ),
        ([_run_instances_event(error="Client.UnauthorizedOperation")], None),
        (None, RuntimeError("AccessDenied")),
    ],
)
def test_ec2_provider_only_verification_refuses_missing_ambiguous_or_conflicting_history(events, trail_error):
    ec2, trail = _ec2(events=events, trail_error=trail_error)
    result = verify_ec2(
        ec2,
        trail,
        instance_id="i-0abc",
        installation=INSTALLATION,
        binding=None,
        session_id=7,
        user_id=3,
        launcher=LAUNCHER,
    )
    assert not result.verified


def _gce_instance(instance_id=4242, host_key=IDENTITY.host_public_key, launch="attempt-1"):
    from google.cloud import compute_v1

    inst = compute_v1.Instance()
    inst.name = "bioaf-worknode-7"
    inst.id = instance_id
    inst.status = "RUNNING"
    inst.labels = {"bioaf-session": "7", "bioaf-user": "3", "bioaf-launch": launch, "bioaf-managed": "true"}
    inst.creation_timestamp = "2026-12-21T02:00:05.123-08:00"
    metadata = compute_v1.Metadata()
    metadata.items = [compute_v1.Items(key="startup-script", value="#!/bin/bash secret")]
    if host_key:
        metadata.items.append(compute_v1.Items(key="bioaf-host-public-key", value=host_key))
    inst.metadata = metadata
    iface = compute_v1.NetworkInterface()
    access = compute_v1.AccessConfig()
    access.nat_i_p = "34.1.2.3"
    iface.access_configs = [access]
    inst.network_interfaces = [iface]
    return inst


def _gce(instance=None, operations=None):
    instances, ops = MagicMock(), MagicMock()
    instances.get.return_value = instance or _gce_instance()
    ops.list.return_value = iter(operations if operations is not None else [])
    return instances, ops


GCE_BINDING = {
    **BINDING,
    "instance_name": "bioaf-worknode-7",
    "zone": "us-central1-b",
    "location": "proj",
    "provider_instance_id": "4242",
}


def _insert_op(target_id=4242, status="DONE", error=None, by=GCE_LAUNCHER, at="2026-12-21T02:00:00.000-08:00"):
    op = MagicMock()
    op.user = by
    op.insert_time = at
    op.operation_type = "insert"
    op.status = status
    op.error = error
    op.target_id = target_id
    op.target_link = (
        "https://www.googleapis.com/compute/v1/projects/proj/zones/us-central1-b/instances/bioaf-worknode-7"
    )
    return op


def test_gce_verification_from_the_recorded_binding_derives_the_fingerprint_locally():
    instances, ops = _gce()
    result = verify_gce(
        instances, ops, project="proj", zone="us-central1-b", name="bioaf-worknode-7", binding=GCE_BINDING
    )
    assert result.verified and result.fingerprint == FINGERPRINT and result.address == "34.1.2.3"
    assert "secret" not in repr(result)


@pytest.mark.parametrize(
    "instance,operations,binding",
    [
        (_gce_instance(host_key=generate_node_identity().host_public_key), [], GCE_BINDING),  # replaced key
        (_gce_instance(host_key=None), [], GCE_BINDING),  # legacy: no published key
        (_gce_instance(instance_id=1), [], GCE_BINDING),  # recreated under the name
        (_gce_instance(), [], None),  # database down and no operation history
        (_gce_instance(), [_insert_op(target_id=1)], None),  # history names another VM
        (_gce_instance(), [_insert_op(), _insert_op()], None),  # ambiguous
        (_gce_instance(), [_insert_op(error=MagicMock())], None),  # the insert failed
    ],
)
def test_gce_verification_refuses_unprotected_replaced_or_unproven_identity(instance, operations, binding):
    instances, ops = _gce(instance, operations)
    result = verify_gce(
        instances,
        ops,
        project="proj",
        zone="us-central1-b",
        name="bioaf-worknode-7",
        binding=binding,
        session_id=7,
        user_id=3,
        launcher=GCE_LAUNCHER,
    )
    assert not result.verified


def test_gce_verification_with_the_database_down_uses_the_insert_operation():
    instances, ops = _gce(operations=[_insert_op()])
    result = verify_gce(
        instances,
        ops,
        project="proj",
        zone="us-central1-b",
        name="bioaf-worknode-7",
        binding=None,
        session_id=7,
        user_id=3,
        launcher=GCE_LAUNCHER,
    )
    assert result.verified and result.fingerprint == FINGERPRINT


@pytest.mark.asyncio
async def test_the_documented_query_projects_only_the_binding_for_the_owner_in_the_organization(session, comp_bio_user):
    node = ComputeSession(
        user_id=comp_bio_user.id,
        organization_id=comp_bio_user.organization_id,
        session_type="ssh",
        resource_profile="custom",
        machine_type="n2-standard-4",
        cpu_cores=4,
        memory_gb=16,
        status="running",
        gce_instance_name="i-0abc",
        gce_zone="us-west-1a",
        gce_project_id="111122223333",
        provider_instance_id="i-0abc",
        launch_attempt_id="attempt-1",
        sync_private_key="sync-private",
        host_public_key=IDENTITY.host_public_key,
        heartbeat_token="hb",
        provider_metadata={
            "launch_journal": {"version": 2, "requests": []},
            "allocation": {"native_type": "m5.xlarge"},
        },
    )
    session.add(node)
    await session.commit()
    assert "sync_private_key" not in BINDING_QUERY and "heartbeat_token" not in BINDING_QUERY
    binding = await binding_from_database(
        session, organization_id=comp_bio_user.organization_id, session_id=node.id, owner_user_id=comp_bio_user.id
    )
    assert binding == {
        "instance_name": "i-0abc",
        "zone": "us-west-1a",
        "location": "111122223333",
        "provider_instance_id": "i-0abc",
        "launch_attempt_id": "attempt-1",
        "session_id": node.id,
        "user_id": comp_bio_user.id,
        "host_public_key": IDENTITY.host_public_key,
        "native_type": "m5.xlarge",
    }
    wrong_org = await binding_from_database(
        session, organization_id=comp_bio_user.organization_id + 999, session_id=node.id, owner_user_id=comp_bio_user.id
    )
    assert wrong_org is None
    wrong_owner = await binding_from_database(
        session, organization_id=comp_bio_user.organization_id, session_id=node.id, owner_user_id=comp_bio_user.id + 999
    )
    assert wrong_owner is None
    raw = (
        (
            await session.execute(
                text(BINDING_QUERY), {"org": comp_bio_user.organization_id, "id": node.id, "owner": comp_bio_user.id}
            )
        )
        .mappings()
        .one()
    )
    assert set(raw) == set(binding) and "provider_metadata" not in raw  # one projected field, never the document


def test_the_cli_prints_only_the_verified_target_and_exits_by_outcome(capsys):
    from app.cli import verify_work_node_host as cli

    args = cli._parser().parse_args(
        [
            "--provider",
            "ec2",
            "--session",
            "7",
            "--owner",
            "3",
            "--instance-id",
            "i-0abc",
            "--installation",
            INSTALLATION,
            "--launcher",
            LAUNCHER,
        ]
    )
    ec2, trail = _ec2(events=[_run_instances_event()])
    result = cli.run(args, ec2=ec2, trail=trail)
    assert result.verified
    with __import__("unittest.mock", fromlist=["patch"]).patch.object(cli, "run", return_value=result):
        code = cli.main(
            [
                "--provider",
                "ec2",
                "--session",
                "7",
                "--owner",
                "3",
                "--instance-id",
                "i-0abc",
                "--installation",
                INSTALLATION,
            ]
        )
    out = json.loads(capsys.readouterr().out)
    assert (
        code == 0
        and out["fingerprint"] == FINGERPRINT
        and set(out) == {"verified", "reason", "fingerprint", "address", "instance_id"}
    )


def _ec2_down(ec2, trail, **kw):
    args = dict(instance_id="i-0abc", installation=INSTALLATION, binding=None, session_id=7, user_id=3)
    args.update(kw)
    return verify_ec2(ec2, trail, **args)


def test_ec2_provider_only_verification_reads_every_page_of_the_history():
    ec2, trail = _ec2()
    pages = [
        {"Events": [{"EventName": "CreateTags"}], "NextToken": "t1"},
        {"Events": [_run_instances_event()]},
    ]
    trail.lookup_events.side_effect = pages
    assert _ec2_down(ec2, trail, launcher=LAUNCHER).verified
    assert trail.lookup_events.call_args_list[1].kwargs["NextToken"] == "t1"


@pytest.mark.parametrize(
    "event,instance,launcher",
    [
        (_run_instances_event(by="arn:aws:iam::111122223333:role/someone-else"), None, LAUNCHER),
        (_run_instances_event(), None, None),  # the backend's identity was not given
        (_run_instances_event(at="2026-12-20T10:00:00Z"), None, LAUNCHER),  # another moment
        (_run_instances_event(), _ec2_instance(NetworkInterfaces=[]), LAUNCHER),
    ],
)
def test_ec2_provider_only_verification_requires_the_backend_launcher_and_the_creation_moment(
    event, instance, launcher
):
    ec2, trail = _ec2(instance, events=[event])
    assert not _ec2_down(ec2, trail, launcher=launcher).verified


@pytest.mark.parametrize(
    "op,instance,user_id,launcher",
    [
        (_insert_op(by="someone@proj.iam.gserviceaccount.com"), None, 3, GCE_LAUNCHER),
        (_insert_op(), None, 3, None),
        (_insert_op(at="2026-12-20T02:00:00.000-08:00"), None, 3, GCE_LAUNCHER),
        (_insert_op(), None, 4, GCE_LAUNCHER),  # another owner
        (_insert_op(), None, None, GCE_LAUNCHER),  # the owner is required
        (_insert_op(), _gce_instance(launch=""), 3, GCE_LAUNCHER),  # no launch label
    ],
)
def test_gce_provider_only_verification_requires_the_owner_launcher_launch_and_creation_moment(
    op, instance, user_id, launcher
):
    instances, ops = _gce(instance, [op])
    result = verify_gce(
        instances,
        ops,
        project="proj",
        zone="us-central1-b",
        name="bioaf-worknode-7",
        binding=None,
        session_id=7,
        user_id=user_id,
        launcher=launcher,
    )
    assert not result.verified


def test_gce_verification_from_the_binding_refuses_another_owner():
    instances, ops = _gce()
    result = verify_gce(
        instances,
        ops,
        project="proj",
        zone="us-central1-b",
        name="bioaf-worknode-7",
        binding={**GCE_BINDING, "user_id": 4},
    )
    assert not result.verified and "owner" in result.reason


# -- Review round 2: a recorded binding must be complete and agree with itself --------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"provider_instance_id": None},
        {"instance_name": "i-0other"},
        {"launch_attempt_id": None},
    ],
)
def test_ec2_verification_refuses_an_incomplete_or_conflicting_recorded_binding(change):
    ec2, trail = _ec2()
    result = verify_ec2(ec2, trail, instance_id="i-0abc", installation=INSTALLATION, binding={**BINDING, **change})
    assert not result.verified


@pytest.mark.parametrize(
    "change",
    [
        {"instance_name": "bioaf-worknode-other"},
        {"launch_attempt_id": None},
    ],
)
def test_gce_verification_refuses_an_incomplete_or_conflicting_recorded_binding(change):
    instances, ops = _gce()
    result = verify_gce(
        instances,
        ops,
        project="proj",
        zone="us-central1-b",
        name="bioaf-worknode-7",
        binding={**GCE_BINDING, **change},
    )
    assert not result.verified


# -- Review round 3: the database binding, the requested deployment and the provider must all agree ---------


@pytest.mark.parametrize(
    "change",
    [{"instance_name": None}, {"location": "999999999999"}, {"zone": "us-west-1c"}],
)
def test_ec2_verification_refuses_a_binding_that_disagrees_with_the_deployment(change):
    ec2, trail = _ec2()
    result = verify_ec2(ec2, trail, instance_id="i-0abc", installation=INSTALLATION, binding={**BINDING, **change})
    assert not result.verified


@pytest.mark.parametrize(
    "change",
    [{"instance_name": None}, {"location": "another-project"}, {"zone": "us-central1-c"}],
)
def test_gce_verification_refuses_a_binding_that_disagrees_with_the_deployment(change):
    instances, ops = _gce()
    result = verify_gce(
        instances,
        ops,
        project="proj",
        zone="us-central1-b",
        name="bioaf-worknode-7",
        binding={**GCE_BINDING, **change},
    )
    assert not result.verified


@pytest.mark.parametrize("missing", ["location", "zone"])
def test_both_verifiers_refuse_a_binding_without_its_recorded_deployment(missing):
    """Review round 4: a recorded binding missing its location or zone is incomplete, on both clouds."""
    ec2, trail = _ec2()
    assert not verify_ec2(
        ec2, trail, instance_id="i-0abc", installation=INSTALLATION, binding={**BINDING, missing: None}
    ).verified
    instances, ops = _gce()
    assert not verify_gce(
        instances,
        ops,
        project="proj",
        zone="us-central1-b",
        name="bioaf-worknode-7",
        binding={**GCE_BINDING, missing: None},
    ).verified


def test_ec2_verification_refuses_an_instance_owned_by_another_account():
    """Review round 5: the reservation owner is ownership evidence in both verification modes."""
    ec2, trail = _ec2()
    ec2.describe_instances.return_value["Reservations"][0]["OwnerId"] = "999999999999"
    assert not verify_ec2(ec2, trail, instance_id="i-0abc", installation=INSTALLATION, binding=BINDING).verified


def test_ec2_outage_verification_refuses_a_creation_for_another_installation():
    tags = {
        "bioaf-session": "7",
        "bioaf-user": "3",
        "bioaf-launch": "attempt-1",
        "bioaf-host-key-sha256": FINGERPRINT,
        "bioaf:installation": "999999999999-us-west-1",
    }
    ec2, trail = _ec2(events=[_run_instances_event(tags=tags)])
    result = verify_ec2(
        ec2,
        trail,
        instance_id="i-0abc",
        installation=INSTALLATION,
        binding=None,
        session_id=7,
        user_id=3,
        launcher=LAUNCHER,
    )
    assert not result.verified
