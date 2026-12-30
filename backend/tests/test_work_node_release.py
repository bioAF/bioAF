"""Releasing a Work Node: one decision through both real adapters (step 11, stage 6.3-6.4).

``work_node_stop.release`` runs against the EC2 and GCE adapters on their cloud doubles. The save itself
is replaced here (it is proven file by file in test_work_node_save.py); what is decided here is when a
save runs, at which address, what is committed first, when deletion is requested and what confirms it.
"""

import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from app.adapters.work_nodes.ec2 import Ec2WorkNodeProvider
from app.adapters.work_nodes.gce import GCEWorkNodeProvider
from app.services import work_node_stop
from app.settings_contract import ComputeMode
from tests.support.mode_adapters import build_mode_adapter
from google.api_core.exceptions import Forbidden

from tests.support.work_node_clouds import FakeEc2, FakeGce, client_error, patch_gce, reserve


class Claim:
    def __init__(self):
        self.stored: list[dict] = []
        self.started_at = datetime.now(timezone.utc)
        self.lost = False
        self.takeover = False

    async def renew(self):
        return not self.lost

    async def store(self, state):
        if self.lost:
            raise work_node_stop.ClaimLost()
        self.stored.append(json.loads(json.dumps(state)))

    async def append_ranges(self, file_path, ranges, *, replace=False, identity=None):
        current = json.loads(json.dumps(self.stored[-1])) if self.stored else {}
        pages = [] if replace else list((current.get("ranges") or {}).get(file_path) or [])
        current.setdefault("ranges", {})[file_path] = [*pages, {**(identity or {}), "ranges": ranges}]
        self.stored.append(current)

    async def store_part(self, key, value, *, merge=False):
        """One part of the state, beside the rest (the record as the database would then hold it)."""
        if self.lost:
            raise work_node_stop.ClaimLost()
        current = json.loads(json.dumps(self.stored[-1])) if self.stored else {}
        current[key] = {**(current.get(key) or {}), **value} if merge else json.loads(json.dumps(value))
        self.stored.append(current)


class Storage:
    def build_uri(self, bucket, key):
        return f"gs://{bucket}/{key}"


def _node(cloud, instance, *, route="public", keys=True, metadata=None):
    return reserve(_bare_node(cloud, instance, route=route, keys=keys, metadata=metadata))


def _bare_node(cloud, instance, *, route="public", keys=True, metadata=None):
    return SimpleNamespace(
        id=7,
        organization_id=1,
        user_id=3,
        gce_instance_name=instance["name"],
        gce_zone=instance["zone"],
        gce_project_id="proj",
        provider_instance_id=instance["id"],
        launch_attempt_id="attempt-1",
        sync_route=route,
        sync_private_key="sync-private" if keys else None,
        host_public_key="ssh-ed25519 AAAAhost" if keys else None,
        provider_metadata=metadata or {},
        stop_attempts=0,
    )


def _ec2_cloud(state="running"):
    ec2 = FakeEc2()
    inst = ec2._make(
        {
            "TagSpecifications": [
                {
                    "ResourceType": "instance",
                    "Tags": [
                        {"Key": "bioaf-session", "Value": "7"},
                        {"Key": "bioaf-launch", "Value": "attempt-1"},
                        {"Key": "bioaf-user", "Value": "3"},
                        {"Key": "bioaf-managed", "Value": "true"},
                    ],
                }
            ],
            "InstanceType": "m5.xlarge",
        },
        "attempt-1-0",
        "subnet-a",
    )
    if state == "running":
        ec2.boot(inst["InstanceId"], "34.0.0.9")
    provider = build_mode_adapter(Ec2WorkNodeProvider, mode=ComputeMode.KUBERNETES)
    provider._aws_config = {"aws_region": "us-west-1", "aws_account_id": "111122223333"}
    return (
        provider,
        ec2,
        {"name": inst["InstanceId"], "zone": "us-west-1a", "id": inst["InstanceId"]},
        [patch.object(provider, "_client", return_value=ec2)],
    )


def _gce_cloud(state="running"):
    from google.cloud import compute_v1

    gce = FakeGce()
    resource = compute_v1.Instance()
    resource.name = "bioaf-worknode-7"
    resource.labels = {"bioaf-session": "7", "bioaf-launch": "attempt-1", "bioaf-user": "3", "bioaf-managed": "true"}
    resource.machine_type = "zones/us-central1-b/machineTypes/n2-standard-4"
    gce._make("us-central1-b", resource)
    if state == "running":
        gce.boot("us-central1-b", "bioaf-worknode-7", "34.1.2.3")
    provider = build_mode_adapter(GCEWorkNodeProvider, mode=ComputeMode.KUBERNETES)
    provider._gcp_config = {"gcp_project_id": "proj"}
    vm = gce.instances[("us-central1-b", "bioaf-worknode-7")]
    return (
        provider,
        gce,
        {"name": "bioaf-worknode-7", "zone": "us-central1-b", "id": str(vm.id)},
        patch_gce(gce, provider),
    )


CLOUDS = {"aws": _ec2_cloud, "gcp": _gce_cloud}


def _deletes(cloud, fake):
    return [c for c in fake.calls if c[0] in ("terminate_instances", "delete")]


def _journal_store(node):
    """The row's launch journal held on the in-memory node (these cases have no database row): every bound
    observation records its read marker and evidence through it, as it does through the row in production."""
    from app.platform.work_node_journal import read_journal
    from app.services import work_node_records as records

    async def update(session_factory, *, node_id, org_id, attempt_id, change, expected=None, **_):
        journal = read_journal(node.provider_metadata)
        if journal is None:
            return None
        updated = change(journal)
        if updated is None:
            return None
        node.provider_metadata = {**node.provider_metadata, "launch_journal": updated.to_dict()}
        return updated

    async def marker(session_factory, *, node_id, org_id, attempt_id, held, token, expected=None):
        journal = read_journal(node.provider_metadata)
        if journal is None or journal.open_read != held:
            return None
        doc = {k: v for k, v in node.provider_metadata["launch_journal"].items() if k != "open_read"}
        if token is not None:
            doc["open_read"] = token
        node.provider_metadata = {**node.provider_metadata, "launch_journal": doc}
        return read_journal(node.provider_metadata)

    import contextlib

    stack = contextlib.ExitStack()
    stack.enter_context(patch.object(records, "update_journal", side_effect=update))
    stack.enter_context(patch.object(records, "set_open_read", side_effect=marker))
    return stack


async def _release(provider, patches, node, *, save=None, claim=None, changed=None):
    save = save or work_node_stop.SaveResult(True)
    saver = AsyncMock(return_value=save)
    claim = claim or Claim()
    import contextlib

    with contextlib.ExitStack() as stack:
        for p in [
            *patches,
            _journal_store(node),
            patch.object(work_node_stop, "save_with_recovery", saver),
            patch.object(work_node_stop, "revalidate_save", AsyncMock(return_value=changed)),
            patch.object(work_node_stop, "DELETE_POLL_INTERVAL", 0),
            patch.object(work_node_stop, "DELETE_POLLS", 3),
        ]:
            stack.enter_context(p)
        result = await work_node_stop.release(
            reserve(node), adapter=provider, storage=Storage(), working_bucket="bioaf-working", claim=claim
        )
    return result, saver, claim


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_proven_save_is_committed_then_the_original_vm_is_deleted_and_confirmed_gone(cloud):
    provider, fake, instance, patches = CLOUDS[cloud]()
    files = (
        work_node_stop.SavedFile(
            "r.csv", "gs://bioaf-working/sessions/7/outputs/r.csv", 3, "v1", "a" * 32, "native_md5", "1:2:3:4"
        ),
    )
    result, saver, claim = await _release(
        provider, patches, _node(cloud, instance), save=work_node_stop.SaveResult(True, files=files)
    )
    assert result.stop_failure is None and result.files == files
    (call,) = saver.await_args_list
    assert call.kwargs["address"] in ("34.0.0.9", "34.1.2.3")
    assert call.kwargs["sync_private_key"] == "sync-private"
    assert call.kwargs["operations"].usual_prefix == "gs://bioaf-working/sessions/7/outputs/"
    # The save before deletion is requested, its acceptance, then the recorded proof this VM is gone.
    # The save, the deletion recorded as sent before the request, its acceptance, then the proof it is gone.
    # GCE also records the deletion's own operation the moment it exists (the evidence that settles it).
    states = [c for c in claim.stored if "delete_operation" not in c or c.get("delete") != "sent"]
    stored, sent, accepted, gone = (claim.stored[0], claim.stored[1], claim.stored[-2], claim.stored[-1])
    if cloud == "gcp":
        assert claim.stored[2]["delete_operation"].endswith("-delete")
    assert states and gone["gone"]["vm"] == instance["id"] and gone["gone"]["instance_id"] == instance["id"]
    assert sent["delete"] == "sent" and sent["delete_sent_at"]
    assert stored["save"]["files"][0]["path"] == "r.csv" and stored["delete"] == "requested"
    assert accepted["delete"] == "accepted"
    assert len(_deletes(cloud, fake)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_private_route_node_is_saved_over_its_internal_address(cloud):
    provider, fake, instance, patches = CLOUDS[cloud]()
    _, saver, _ = await _release(provider, patches, _node(cloud, instance, route="private-v1"))
    assert saver.await_args.kwargs["address"].startswith("10.")


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_an_unproven_save_keeps_the_vm_and_commits_nothing(cloud):
    provider, fake, instance, patches = CLOUDS[cloud]()
    result, _, claim = await _release(
        provider, patches, _node(cloud, instance), save=work_node_stop.SaveResult(False, "save_failed")
    )
    assert result.stop_failure == "save_failed"
    assert not claim.stored and not _deletes(cloud, fake)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_missing_credentials_or_address_are_an_owed_save_never_a_delete(cloud):
    provider, fake, instance, patches = CLOUDS[cloud]()
    result, saver, _ = await _release(provider, patches, _node(cloud, instance, keys=False))
    assert result.stop_failure == "save_failed"
    saver.assert_not_awaited()
    assert not _deletes(cloud, fake)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_vm_that_is_another_launch_or_another_vm_under_the_name_is_never_touched(cloud):
    provider, fake, instance, patches = CLOUDS[cloud]()
    node = _node(cloud, instance)
    node.launch_attempt_id = "attempt-other"
    result, saver, _ = await _release(provider, patches, node)
    assert result.stop_failure == "state_unknown"
    saver.assert_not_awaited()
    assert not _deletes(cloud, fake)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_an_unreadable_vm_is_an_unknown_state(cloud):
    provider, fake, instance, patches = CLOUDS[cloud]()
    if cloud == "aws":
        fake.describe_failures = 5
    else:
        fake.get_failures = 5
    result, saver, _ = await _release(provider, patches, _node(cloud, instance))
    assert result.stop_failure == "state_unknown"
    saver.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_delete_that_is_never_confirmed_is_reported_and_the_next_attempt_saves_again(cloud):
    provider, fake, instance, patches = CLOUDS[cloud]()
    if cloud == "aws":
        fake.terminate_error = client_error("UnauthorizedOperation", 403, "TerminateInstances")  # a refusal
    else:
        fake.delete_error = Forbidden("denied")  # a refusal
    result, saver, claim = await _release(provider, patches, _node(cloud, instance))
    assert result.stop_failure == "delete_unconfirmed"
    # The VM is still running and may have been used since: a retry saves again before deleting.
    node = _node(cloud, instance, metadata={"stop": claim.stored[-1]})
    again, saver2, _ = await _release(provider, patches, node)
    saver2.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_vm_already_gone_is_never_contacted_and_the_missing_save_is_recorded(cloud):
    provider, fake, instance, patches = CLOUDS[cloud]()
    if cloud == "aws":
        fake.instances[instance["id"]]["State"] = {"Name": "terminated"}
    else:
        fake.instances.clear()
    result, saver, claim = await _release(provider, patches, _node(cloud, instance))
    assert result.stop_failure is None and result.evidence_gap == "vm_removed_before_save"
    saver.assert_not_awaited()
    assert claim.stored[-1]["gone"]["evidence_gap"] == "vm_removed_before_save"
    assert not _deletes(cloud, fake)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_vm_gone_after_a_committed_save_releases_with_that_inventory(cloud):
    provider, fake, instance, patches = CLOUDS[cloud]()
    saved = {
        "vm": instance["id"],
        "files": [
            {
                "path": "r.csv",
                "uri": "u",
                "size": 1,
                "version": "v",
                "md5": "a" * 32,
                "method": "native_md5",
                "ident": "i",
            }
        ],
    }
    if cloud == "aws":
        fake.instances[instance["id"]]["State"] = {"Name": "terminated"}
    else:
        fake.instances.clear()
    result, saver, _ = await _release(provider, patches, _node(cloud, instance, metadata={"stop": {"save": saved}}))
    assert result.stop_failure is None and [f.path for f in result.files] == ["r.csv"]
    saver.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_lost_claim_stops_before_any_deletion(cloud):
    provider, fake, instance, patches = CLOUDS[cloud]()
    claim = Claim()
    claim.lost = True
    with pytest.raises(work_node_stop.ClaimLost):
        await _release(provider, patches, _node(cloud, instance), claim=claim)
    assert not _deletes(cloud, fake)


@pytest.mark.asyncio
async def test_partial_save_progress_is_kept_for_the_next_attempt():
    provider, fake, instance, patches = _ec2_cloud()
    partial = {"big.bin": {"ident": "1:2:3:4", "size": 10, "version": "v", "ranges": [[0, 5, "ab"]]}}
    result, _, claim = await _release(
        provider, patches, _node("aws", instance), save=work_node_stop.SaveResult(False, "save_failed", checks=partial)
    )
    assert result.stop_failure == "save_failed"
    assert claim.stored[-1]["checks"] == partial and not _deletes("aws", fake)


@pytest.mark.asyncio
async def test_a_taken_over_stop_never_reuses_the_usual_prefix_an_earlier_command_may_still_write():
    provider, fake, instance, patches = _ec2_cloud()
    claim = Claim()
    claim.takeover = True  # an interrupted Stop, from before the upgrade or not, with no operation recorded
    _, saver, _ = await _release(provider, patches, _node("aws", instance), claim=claim)
    assert saver.await_args.kwargs["operations"].usual_allowed is False
    provider, fake, instance, patches = _ec2_cloud()  # the first release deleted its VM
    _, saver, _ = await _release(provider, patches, _node("aws", instance), claim=Claim())
    assert saver.await_args.kwargs["operations"].usual_allowed is True


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_change_found_just_before_deletion_keeps_the_vm(cloud):
    provider, fake, instance, patches = CLOUDS[cloud]()
    result, _, _ = await _release(provider, patches, _node(cloud, instance), changed="files were added or removed")
    assert result.stop_failure == "save_failed"
    assert not _deletes(cloud, fake)


@pytest.mark.asyncio
async def test_an_ec2_not_found_before_any_accepted_termination_is_never_taken_for_gone():
    # DescribeInstances can answer NotFound for an instance that exists (it lags a create), so with no
    # termination of this VM accepted or observed, absence is unknown: nothing is recorded and nothing waits.
    provider, fake, instance, patches = _ec2_cloud()
    fake.hidden.add(instance["id"])
    result, saver, claim = await _release(provider, patches, _node("aws", instance))
    assert result.stop_failure == "state_unknown"
    assert result.evidence_gap is None
    saver.assert_not_awaited()
    assert not claim.stored and not _deletes("aws", fake)


@pytest.mark.asyncio
async def test_an_ec2_instance_that_vanishes_right_after_its_termination_is_accepted_is_not_confirmed_gone():
    provider, fake, instance, patches = _ec2_cloud()
    real = fake.terminate_instances

    def terminate_then_vanish(InstanceIds):
        out = real(InstanceIds)
        fake.hidden.update(InstanceIds)
        return out

    fake.terminate_instances = terminate_then_vanish
    result, _, claim = await _release(provider, patches, _node("aws", instance))
    # Review round 2: a NotFound this soon can answer for a running instance; the termination stays owed.
    assert result.stop_failure == "delete_unconfirmed"
    assert claim.stored[-1]["delete"] == "accepted"


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_refused_termination_is_never_polled_into_a_release(cloud):
    provider, fake, instance, patches = CLOUDS[cloud]()
    if cloud == "aws":
        fake.terminate_error = client_error("UnauthorizedOperation", 403, "TerminateInstances")  # a refusal
    else:
        fake.delete_error = Forbidden("denied")  # a refusal
    result, _, claim = await _release(provider, patches, _node(cloud, instance))
    assert result.stop_failure == "delete_unconfirmed"
    assert claim.stored[-1]["delete"] == "refused"  # answered: nothing deleted


# -- Review round 2: one complete target check before contact and deletion; EC2 termination evidence ---


def _retag(cloud, fake, instance, **labels):
    if cloud == "aws":
        tags = {t["Key"]: t["Value"] for t in fake.instances[instance["id"]].get("Tags", [])}
        tags.update(labels)
        fake.instances[instance["id"]]["Tags"] = [{"Key": k, "Value": v} for k, v in tags.items() if v is not None]
    else:
        vm = fake.instances[("us-central1-b", instance["name"])]
        merged = {**dict(vm.labels), **labels}
        vm.labels = {k: v for k, v in merged.items() if v is not None}


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize(
    "mismatch",
    ["owner", "unmanaged", "no_recorded_id", "image", "deployment"],
)
async def test_a_vm_failing_any_part_of_the_recorded_target_is_never_saved_or_deleted(cloud, mismatch):
    provider, fake, instance, patches = CLOUDS[cloud]()
    metadata: dict = {}
    node = _node(cloud, instance)
    node.provider_metadata = metadata
    if mismatch == "owner":
        _retag(cloud, fake, instance, **{"bioaf-user": "99"})
    elif mismatch == "unmanaged":
        _retag(cloud, fake, instance, **{"bioaf-managed": None})
    elif mismatch == "no_recorded_id":
        node.provider_instance_id = None
    elif mismatch == "image":
        metadata["launch_journal"] = {"version": 2, "requests": [], "target": {"image": {"id": "image-recorded"}}}
    else:
        if cloud == "aws":
            target = {"placements": [{"zone": "us-west-1c", "subnet_id": "subnet-other"}]}
        else:
            target = {"placements": [{"zone": "us-central1-b"}], "network": "another-network"}
        metadata["launch_journal"] = {"version": 2, "requests": [], "target": target}
    result, saver, claim = await _release(provider, patches, node)
    assert result.stop_failure == "state_unknown"
    saver.assert_not_awaited()
    assert not _deletes(cloud, fake)


@pytest.mark.asyncio
async def test_an_ec2_not_found_soon_after_its_termination_was_accepted_is_not_proof_it_is_gone():
    """AWS: NotFound can answer for an instance that is still running (eventual consistency)."""
    provider, fake, instance, patches = _ec2_cloud()
    fake.hidden.add(instance["id"])
    saved = {"vm": instance["id"], "files": [], "count": 0}
    accepted = datetime.now(timezone.utc).isoformat()
    node = _node(
        "aws", instance, metadata={"stop": {"save": saved, "delete": "accepted", "delete_accepted_at": accepted}}
    )
    result, saver, _ = await _release(provider, patches, node)
    assert result.stop_failure is not None
    saver.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_ec2_not_found_long_after_its_termination_was_accepted_is_still_not_proof():
    """Review round 3: no elapsed time turns a NotFound into proof; the VM may still be running."""
    provider, fake, instance, patches = _ec2_cloud()
    fake.hidden.add(instance["id"])
    saved = {"vm": instance["id"], "files": [], "count": 0}
    accepted = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat()
    node = _node(
        "aws", instance, metadata={"stop": {"save": saved, "delete": "accepted", "delete_accepted_at": accepted}}
    )
    result, saver, _ = await _release(provider, patches, node)
    assert result.stop_failure == "delete_unconfirmed"
    saver.assert_not_awaited()
    assert not _deletes("aws", fake)


@pytest.mark.asyncio
async def test_a_running_vm_after_an_accepted_deletion_is_reconciled_before_any_new_save_or_delete():
    provider, fake, instance, patches = _ec2_cloud()
    saved = {"vm": instance["id"], "files": [], "count": 0}
    accepted = (datetime.now(timezone.utc) - timedelta(seconds=30)).isoformat()
    node = _node(
        "aws", instance, metadata={"stop": {"save": saved, "delete": "accepted", "delete_accepted_at": accepted}}
    )
    result, saver, _ = await _release(provider, patches, node)
    assert result.stop_failure == "delete_unconfirmed"
    saver.assert_not_awaited()
    assert not _deletes("aws", fake)


@pytest.mark.asyncio
async def test_a_terminated_observation_of_another_vm_never_confirms_release():
    from app.platform.work_node_inventory import InstanceObservation, proves_released

    assert not proves_released(InstanceObservation(state="terminated", identity_matches=False))
    assert proves_released(InstanceObservation(state="terminated", identity_matches=True))
    assert not proves_released(InstanceObservation(state="absent", absence_proven=False))


@pytest.mark.asyncio
async def test_an_ec2_instance_seen_terminated_after_its_termination_is_accepted_is_confirmed_gone():
    provider, fake, instance, patches = _ec2_cloud()
    result, _, claim = await _release(provider, patches, _node("aws", instance))
    assert result.stop_failure is None
    assert claim.stored[-1]["delete"] == "accepted" and claim.stored[-1]["delete_accepted_at"]


@pytest.mark.asyncio
@pytest.mark.parametrize("conflict", ["account", "installation", "provider"])
async def test_an_ec2_vm_from_another_deployment_is_never_saved_or_deleted(conflict):
    """Review round 3: the recorded deployment (provider, account, Region, installation) is the target."""
    provider, fake, instance, patches = _ec2_cloud()
    target = {"provider": "ec2", "location": "111122223333", "region": "us-west-1"}
    if conflict == "account":
        fake.account = "999999999999"
    elif conflict == "provider":
        target["provider"] = "gce"
    node = _node("aws", instance)
    node.provider_metadata = {"launch_journal": {"version": 2, "requests": [], "target": target}}
    tags = {t["Key"]: t["Value"] for t in fake.instances[instance["id"]]["Tags"]}
    if conflict != "installation":
        tags["bioaf:installation"] = "111122223333-us-west-1"
    fake.instances[instance["id"]]["Tags"] = [{"Key": k, "Value": v} for k, v in tags.items()]
    result, saver, _ = await _release(provider, patches, node)
    assert result.stop_failure == "state_unknown"
    saver.assert_not_awaited()
    assert not _deletes("aws", fake)


@pytest.mark.asyncio
async def test_an_ec2_vm_reads_and_terminates_in_its_recorded_region():
    provider, fake, instance, patches = _ec2_cloud()
    regions: list = []

    def client(service, region=None):
        regions.append(region)
        return fake

    node = _node("aws", instance)
    node.gce_project_id = "111122223333"  # an EC2 row records its launch's account
    node.provider_metadata = {
        "launch_journal": {
            "version": 2,
            "requests": [],
            "target": {"provider": "ec2", "location": "111122223333", "region": "us-east-2"},
        }
    }
    tags = {t["Key"]: t["Value"] for t in fake.instances[instance["id"]]["Tags"]}
    tags["bioaf:installation"] = "111122223333-us-east-2"
    fake.instances[instance["id"]]["Tags"] = [{"Key": k, "Value": v} for k, v in tags.items()]
    with patch.object(provider, "_client", side_effect=client):
        result, _, _ = await _release(provider, [], node)
    assert result.stop_failure is None
    assert regions and set(regions) == {"us-east-2"}


@pytest.mark.asyncio
async def test_an_unproven_absence_after_the_settle_window_is_never_recorded_as_gone():
    """Review round 4: the lapsed-deletion path passes the same release judgment as every observation."""
    provider, fake, instance, patches = _ec2_cloud()
    fake.hidden.add(instance["id"])  # a NotFound that proves nothing
    saved = {"vm": instance["id"], "files": [], "count": 0}
    accepted = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    node = _node(
        "aws", instance, metadata={"stop": {"save": saved, "delete": "accepted", "delete_accepted_at": accepted}}
    )
    result, saver, claim = await _release(provider, patches, node)
    assert result.stop_failure == "delete_unconfirmed"
    assert not any("gone" in s for s in claim.stored)
    saver.assert_not_awaited()
    assert not _deletes("aws", fake)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_binding_whose_row_and_journal_disagree_is_never_observed_released_or_deleted(cloud):
    """Review round 5: an absence read against another project or zone than the launch recorded proves nothing."""
    provider, fake, instance, patches = CLOUDS[cloud]()
    node = _node(cloud, instance)
    node.provider_metadata = {
        "launch_journal": {"version": 2, "requests": [], "target": {"location": "the-launchs-own-project"}}
    }
    result, saver, claim = await _release(provider, patches, node)
    assert result.stop_failure == "state_unknown"
    saver.assert_not_awaited()
    assert not _deletes(cloud, fake) and not any("gone" in s for s in claim.stored)


def test_a_recorded_account_needs_the_reservation_owners_evidence():
    from app.platform.work_node_inventory import target_mismatch

    binding = {"provider_instance_id": "i-1", "session_id": 7, "user_id": 3, "account": "111122223333"}
    labels = {"bioaf-managed": "true", "bioaf-session": "7", "bioaf-user": "3"}
    assert target_mismatch(binding, instance_id="i-1", labels=labels, provider="ec2", account=None) == "deployment"
    assert target_mismatch(binding, instance_id="i-1", labels=labels, provider="ec2", account="111122223333") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_lost_deletion_reply_is_reconciled_never_saved_and_deleted_again(cloud):
    """Review round 5: an unanswered deletion may have happened; the next attempt reconciles it first."""
    provider, fake, instance, patches = CLOUDS[cloud]()
    if cloud == "aws":
        fake.terminate_error = RuntimeError("connection reset")  # no answer
    else:
        fake.delete_error = RuntimeError("connection reset")
    result, saver, claim = await _release(provider, patches, _node(cloud, instance))
    assert result.stop_failure == "delete_unconfirmed" and claim.stored[-1]["delete"] == "sent"
    deletes = len(_deletes(cloud, fake))
    node = _node(cloud, instance, metadata={"stop": claim.stored[-1]})
    again, saver2, _ = await _release(provider, patches, node)
    saver2.assert_not_awaited()
    assert len(_deletes(cloud, fake)) == deletes


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_vm_removed_before_its_save_keeps_both_the_release_proof_and_the_evidence_gap(cloud):
    """Review round 5: recording the gap never overwrites the proof that the VM is gone."""
    provider, fake, instance, patches = CLOUDS[cloud]()
    if cloud == "aws":
        fake.instances[instance["id"]]["State"] = {"Name": "terminated"}
    else:
        fake.instances.clear()
    result, _, claim = await _release(provider, patches, _node(cloud, instance))
    final = claim.stored[-1]
    assert final["gone"]["vm"] == instance["id"] and final["gone"]["evidence_gap"] == "vm_removed_before_save"


@pytest.mark.asyncio
async def test_a_row_moved_to_another_candidate_zone_than_its_created_request_is_never_released():
    """Review round 6: the zone must be the successful request's, not any candidate of the deployment."""
    provider, fake, instance, patches = _gce_cloud()
    node = _node("gcp", instance)
    node.gce_zone = "us-central1-f"  # a candidate, but not where the VM was created
    node.provider_metadata = {
        "launch_journal": {
            "version": 2,
            "target": {"placements": [{"zone": "us-central1-b"}, {"zone": "us-central1-f"}]},
            "requests": [{"key": "us-central1-b", "zone": "us-central1-b", "state": "created"}],
        }
    }
    result, saver, claim = await _release(provider, patches, node)
    assert result.stop_failure == "state_unknown"
    assert not any("gone" in s for s in claim.stored) and not _deletes("gcp", fake)


@pytest.mark.asyncio
async def test_a_newer_unanswered_deletion_is_judged_by_its_own_send_never_an_earlier_acceptance():
    """Review round 6: immediate retries after an unanswered deletion never save and delete again."""
    provider, fake, instance, patches = _ec2_cloud()
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    saved = {"vm": instance["id"], "files": [], "count": 0}
    state = {
        "save": saved,
        "delete": "sent",
        "delete_accepted_at": old,  # an earlier deletion's acceptance, hours before this send
        "delete_sent_at": datetime.now(timezone.utc).isoformat(),
    }
    result, saver, _ = await _release(provider, patches, _node("aws", instance, metadata={"stop": state}))
    assert result.stop_failure == "delete_unconfirmed"
    saver.assert_not_awaited()
    assert not _deletes("aws", fake)


async def _db_release(row, provider, patches, *, saver):
    """``release`` with the real Stop claim against the stored row: every state write is the database's."""
    import contextlib

    from app.database import async_session_factory
    from sqlalchemy import select

    from app.models.notebook_session import ComputeSession

    async with async_session_factory() as db:
        node = (await db.execute(select(ComputeSession).where(ComputeSession.id == row.id))).scalar_one()
    held = datetime.now(timezone.utc)
    async with async_session_factory() as db:
        await db.execute(
            __import__("sqlalchemy").text("UPDATE compute_sessions SET stop_claimed_at = :t WHERE id = :id"),
            {"t": held, "id": row.id},
        )
        await db.commit()
    attempt = ((node.provider_metadata or {}).get("stop") or {}).get("attempt", {}).get("id")
    from app.platform.work_node_inventory import binding_of
    from app.services.work_node_records import binding_doc

    claim = work_node_stop.StopClaim(
        async_session_factory,
        row.id,
        row.organization_id,
        held=held,
        attempt_id=attempt,
        vm=node.provider_instance_id,
        binding=binding_doc(binding_of(node)),  # as _finish_stop sets it
    )
    with contextlib.ExitStack() as stack:
        for p in [
            *patches,
            patch.object(work_node_stop, "save_with_recovery", saver),
            patch.object(work_node_stop, "revalidate_save", AsyncMock(return_value=None)),
            patch.object(work_node_stop, "DELETE_POLL_INTERVAL", 0),
            patch.object(work_node_stop, "DELETE_POLLS", 3),
        ]:
            stack.enter_context(p)
        result = await work_node_stop.release(
            node, adapter=provider, storage=Storage(), working_bucket="bioaf-working", claim=claim
        )
    async with async_session_factory() as db:
        stored = (await db.execute(select(ComputeSession).where(ComputeSession.id == row.id))).scalar_one()
    return result, stored


async def _stored_ec2_node(session, user, *, stop):
    from app.models.notebook_session import ComputeSession

    ec2 = FakeEc2()
    row = ComputeSession(
        user_id=user.id,
        organization_id=user.organization_id,
        session_type="ssh",
        resource_profile="custom",
        machine_type="m5.xlarge",
        cpu_cores=4,
        memory_gb=16,
        status="stopping",
        gce_zone="us-west-1a",
        launch_attempt_id="attempt-1",
        sync_route="public",
        sync_private_key="sync-private",
        host_public_key="ssh-ed25519 AAAAhost",
        provider_metadata={"stop": stop},
    )
    session.add(row)
    await session.commit()
    inst = ec2._make(
        {
            "TagSpecifications": [
                {
                    "ResourceType": "instance",
                    "Tags": [
                        {"Key": "bioaf-session", "Value": str(row.id)},
                        {"Key": "bioaf-launch", "Value": "attempt-1"},
                        {"Key": "bioaf-user", "Value": str(user.id)},
                        {"Key": "bioaf-managed", "Value": "true"},
                    ],
                }
            ],
            "InstanceType": "m5.xlarge",
        },
        "attempt-1-0",
        "subnet-a",
    )
    ec2.boot(inst["InstanceId"], "34.0.0.9")
    row.provider_instance_id = inst["InstanceId"]
    row.gce_instance_name = inst["InstanceId"]
    await session.commit()
    provider = build_mode_adapter(Ec2WorkNodeProvider, mode=ComputeMode.KUBERNETES)
    provider._aws_config = {"aws_region": "us-west-1", "aws_account_id": "111122223333"}
    return row, provider, ec2, [patch.object(provider, "_client", return_value=ec2)]


@pytest.mark.asyncio
async def test_range_proofs_of_an_earlier_version_of_a_file_never_prove_its_current_version(session, comp_bio_user):
    """Through release: proofs recorded for one version of a file (ident A) are never offered as proofs of the
    version that replaced it (ident B), whether the next write is a checkpoint or a full state write."""
    old = {"ident": "A", "size": 10, "uri": "s3://w/big.bin", "version": "v1", "ranges": [], "method": "sha256_ranges"}
    stop = {
        "attempt": {"id": "s1", "started_at": datetime.now(timezone.utc).isoformat()},
        "checks": {"big.bin": old},
        "ranges": {
            "big.bin": [
                {
                    "attempt": "s0",
                    "ident": "A",
                    "uri": "s3://w/big.bin",
                    "version": "v1",
                    "ranges": [[0, 5, "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"]],
                }
            ]
        },
    }
    row, provider, ec2, patches = await _stored_ec2_node(session, comp_bio_user, stop=stop)
    changed = {**old, "ident": "B", "ranges": []}

    async def first(**kwargs):
        # The file changed: its check starts over for ident B (a checkpoint), then the save ends unproven.
        await kwargs["progress"].save({"big.bin": changed}, force=True)
        return work_node_stop.SaveResult(False, "save_failed", checks={"big.bin": changed})

    result, stored = await _db_release(row, provider, patches, saver=AsyncMock(side_effect=first))
    assert result.stop_failure == "save_failed" and not _deletes("aws", ec2)
    assert work_node_stop.assembled_checks(stored.provider_metadata["stop"])["big.bin"]["ranges"] == []

    seen = {}

    async def second(**kwargs):
        seen["previous"] = kwargs["previous"]
        return work_node_stop.SaveResult(False, "save_failed", checks={})

    await _db_release(row, provider, patches, saver=AsyncMock(side_effect=second))
    assert seen["previous"]["big.bin"]["ident"] == "B" and seen["previous"]["big.bin"]["ranges"] == []


@pytest.mark.asyncio
async def test_a_full_state_write_keeps_the_range_pages_appended_since_it_was_read(session, comp_bio_user):
    stop = {"attempt": {"id": "s1", "started_at": datetime.now(timezone.utc).isoformat()}, "checks": {}}
    row, provider, ec2, patches = await _stored_ec2_node(session, comp_bio_user, stop=stop)
    check = {
        "ident": "B",
        "size": 10,
        "uri": "s3://w/big.bin",
        "version": "v1",
        "ranges": [],
        "method": "sha256_ranges",
    }

    async def save(**kwargs):
        await kwargs["progress"].save({"big.bin": check}, force=True)
        grown = {**check, "ranges": [[0, 5, "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"]]}
        await kwargs["progress"].save({"big.bin": grown}, force=True)
        # The failure's own checks lack the proofs (an earlier snapshot): the stored pages still stand.
        return work_node_stop.SaveResult(False, "save_failed", checks={"big.bin": check})

    await _db_release(row, provider, patches, saver=AsyncMock(side_effect=save))
    stored = (await _fresh_row(row.id)).provider_metadata["stop"]
    assert [r for p in stored["ranges"]["big.bin"] for r in p["ranges"]] == [
        [0, 5, "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"]
    ]
    assert work_node_stop.assembled_checks(stored)["big.bin"]["ranges"] == [
        [0, 5, "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"]
    ]


async def _store_reserved_journal(node_id, journal: dict) -> None:
    """Record ``journal`` on the stored row as a reservation of this release records it (``reserve``)."""
    from sqlalchemy import select

    from app.database import async_session_factory
    from app.models.notebook_session import ComputeSession

    async with async_session_factory() as db:
        row = (await db.execute(select(ComputeSession).where(ComputeSession.id == node_id))).scalar_one()
        row.provider_metadata = {**(row.provider_metadata or {}), "launch_journal": journal}
        reserve(row)
        await db.commit()


async def _fresh_row(node_id):
    from sqlalchemy import select

    from app.database import async_session_factory
    from app.models.notebook_session import ComputeSession

    async with async_session_factory() as db:
        return (await db.execute(select(ComputeSession).where(ComputeSession.id == node_id))).scalar_one()


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_row_naming_another_instance_than_its_launch_created_is_never_released(cloud):
    """The created request recorded one immutable ID; the row names another (a replacement under the same
    name, or a damaged row): nothing is observed as evidence, saved, deleted or recorded as gone."""
    provider, fake, instance, patches = CLOUDS[cloud]()
    zone = instance["zone"]
    journal = {
        "version": 2,
        "requests": [{"key": "r0", "state": "created", "zone": zone, "instance_id": "some-other-instance"}],
        "target": {"provider": "ec2" if cloud == "aws" else "gce", "placements": [{"zone": zone}]},
    }
    result, saver, claim = await _release(
        provider, patches, _node(cloud, instance, metadata={"launch_journal": journal})
    )
    assert result.stop_failure == work_node_stop.STOP_STATE_UNKNOWN
    assert not saver.await_args_list and not _deletes(cloud, fake)
    assert not any("gone" in s for s in claim.stored)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_vm_bound_by_another_backend_is_never_released_by_the_active_one(cloud):
    """The active backend changed since launch: the other cloud's adapter never reads the binding (an absent
    answer from the wrong cloud proves nothing) and never deletes or records it gone."""
    provider, fake, instance, patches = CLOUDS[cloud]()
    other = "gce" if cloud == "aws" else "ec2"
    journal = {"version": 2, "requests": [], "target": {"provider": other, "placements": [{"zone": instance["zone"]}]}}
    node = _node(cloud, instance, metadata={"launch_journal": journal})
    result, saver, claim = await _release(provider, patches, node)
    assert result.stop_failure == work_node_stop.STOP_STATE_UNKNOWN
    assert not saver.await_args_list and not _deletes(cloud, fake) and not claim.stored
    from app.platform.work_node_inventory import binding_of

    assert await provider.delete_instance(binding_of(node)) is False and not _deletes(cloud, fake)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_local_mode_never_releases_a_real_vm(cloud):
    """Switching the installation to local mode never turns a real VM's binding into a simulated release."""
    from app.platform.work_node_inventory import binding_of

    provider, fake, instance, patches = CLOUDS[cloud]()
    cls = type(provider)
    local = build_mode_adapter(cls, mode=ComputeMode.LOCAL)
    journal = {
        "version": 2,
        "target": {"provider": "ec2" if cloud == "aws" else "gce", "placements": [{"zone": instance["zone"]}]},
    }
    node = _node(cloud, instance, metadata={"launch_journal": journal})
    result, saver, claim = await _release(local, patches, node)
    assert result.stop_failure == work_node_stop.STOP_STATE_UNKNOWN and not claim.stored and not saver.await_args_list
    assert (await local.observe_instance(binding_of(node))).state == "unknown"
    assert await local.delete_instance(binding_of(node)) is False
    # A simulated node is still released in local mode, and never by a real backend.
    simulated = _node(
        cloud,
        instance,
        metadata={"launch_journal": {"version": 2, "requests": [], "target": {**journal["target"], "simulated": True}}},
    )
    result, _, claim = await _release(local, patches, simulated)
    assert result.stop_failure is None and claim.stored[-1]["gone"]["state"] == "simulated"
    result, _, claim = await _release(provider, patches, simulated)
    assert result.stop_failure == work_node_stop.STOP_STATE_UNKNOWN and not claim.stored and not _deletes(cloud, fake)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_local_mode_launch_records_its_binding_as_simulated(cloud):
    from app.platform.work_node_inventory import binding_of

    provider, _, instance, _ = CLOUDS[cloud]()
    local = build_mode_adapter(type(provider), mode=ComputeMode.LOCAL)
    target = (await local.launch_target({"machine_type": "n2-standard-4"})).to_dict()
    assert target["simulated"] is True
    node = _node(cloud, instance, metadata={"launch_journal": {"version": 2, "requests": [], "target": target}})
    assert binding_of(node)["simulated"] is True


def _outstanding_deletion(cloud, instance, *, ago=timedelta(hours=2), state="accepted", operation=None):
    sent = datetime.now(timezone.utc) - ago
    stop = {
        "save": {"vm": instance["id"], "files": [], "count": 0},
        "delete": state,
        "delete_sent_at": sent.isoformat(),
        **({"delete_accepted_at": sent.isoformat()} if state == "accepted" else {}),
        **({"delete_operation": operation} if operation else {}),
    }
    return sent, {"stop": stop}


def _gce_delete_operation(fake, instance, *, name, error=None, status="DONE", target_id=None):
    fake.operations.append(
        {
            "zone": instance["zone"],
            "name": instance["name"],
            "type": "delete",
            "status": status,
            "error": error,
            "target_id": int(instance["id"]) if target_id is None else target_id,
            "op_name": name,
        }
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("state", ["accepted", "sent"])
async def test_an_outstanding_deletion_is_never_repeated_on_elapsed_time(cloud, state):
    """Hours after a deletion that may have been accepted, the same verified VM still running is never saved
    or deleted again without that deletion's own record settling it (addendum rule 4)."""
    provider, fake, instance, patches = CLOUDS[cloud]()
    _, metadata = _outstanding_deletion(cloud, instance, state=state)
    result, saver, claim = await _release(provider, patches, _node(cloud, instance, metadata=metadata))
    assert result.stop_failure == "delete_unconfirmed"
    saver.assert_not_awaited()
    assert not _deletes(cloud, fake) and not any(s.get("delete") == "refused" for s in claim.stored)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize("stamp", ["missing", "unreadable"])
async def test_an_outstanding_deletion_without_a_readable_time_stays_outstanding(cloud, stamp):
    """Round 8 item 6: a missing or unreadable timestamp never makes an outstanding deletion settled."""
    provider, fake, instance, patches = CLOUDS[cloud]()
    _, metadata = _outstanding_deletion(cloud, instance)
    if stamp == "missing":
        metadata["stop"].pop("delete_accepted_at")
    else:
        metadata["stop"]["delete_accepted_at"] = "not a time"
    result, saver, _ = await _release(provider, patches, _node(cloud, instance, metadata=metadata))
    assert result.stop_failure == "delete_unconfirmed"
    saver.assert_not_awaited()
    assert not _deletes(cloud, fake)


@pytest.mark.asyncio
@pytest.mark.parametrize("evidence", ["no_recorded_operation", "another_operation", "another_vm", "still_running"])
async def test_only_the_deletions_own_finished_failed_operation_settles_it_on_gce(evidence):
    """Round 8 item 6: an unrelated failed operation against the same VM, under the same caller, is never
    evidence about the outstanding deletion: it stays delete_unconfirmed, nothing saved or deleted again."""
    provider, fake, instance, patches = _gce_cloud()
    own = "operation-own-delete"
    _, metadata = _outstanding_deletion("gcp", instance, operation=None if evidence == "no_recorded_operation" else own)
    if evidence == "another_operation":
        _gce_delete_operation(fake, instance, name="operation-unrelated", error="PERMISSION_DENIED")
    elif evidence == "another_vm":
        _gce_delete_operation(fake, instance, name=own, error="PERMISSION_DENIED", target_id=999)
    elif evidence == "still_running":
        _gce_delete_operation(fake, instance, name=own, error=None, status="RUNNING")
    else:
        _gce_delete_operation(fake, instance, name="operation-unrelated", error="PERMISSION_DENIED")
    result, saver, _ = await _release(provider, patches, _node("gcp", instance, metadata=metadata))
    assert result.stop_failure == "delete_unconfirmed"
    saver.assert_not_awaited()
    assert not _deletes("gcp", fake)


@pytest.mark.asyncio
async def test_an_ec2_deletion_is_never_settled_without_its_own_record():
    """Owner decision (round 8): no CloudTrail; EC2 never settles an outstanding termination by itself."""
    provider, fake, instance, patches = _ec2_cloud()
    _, metadata = _outstanding_deletion("aws", instance)
    result, saver, _ = await _release(provider, patches, _node("aws", instance, metadata=metadata))
    assert result.stop_failure == "delete_unconfirmed"
    saver.assert_not_awaited()
    assert not any(c[0] == "lookup_events" for c in fake.calls) and not _deletes("aws", fake)


@pytest.mark.asyncio
async def test_a_gce_deletion_its_own_operation_records_as_refused_is_saved_and_deleted_again():
    """The positive control: the deletion's own recorded operation finished with an error."""
    provider, fake, instance, patches = _gce_cloud()
    _, metadata = _outstanding_deletion("gcp", instance, operation="operation-own-delete")
    _gce_delete_operation(fake, instance, name="operation-own-delete", error="PERMISSION_DENIED")
    result, saver, claim = await _release(provider, patches, _node("gcp", instance, metadata=metadata))
    saver.assert_awaited_once()
    assert _deletes("gcp", fake)
    assert any(s.get("delete") == "refused" for s in claim.stored)


@pytest.mark.asyncio
async def test_a_gce_deletion_its_own_operation_records_as_succeeded_is_never_repeated():
    provider, fake, instance, patches = _gce_cloud()
    _, metadata = _outstanding_deletion("gcp", instance, operation="operation-own-delete")
    _gce_delete_operation(fake, instance, name="operation-own-delete", error=None)
    result, saver, _ = await _release(provider, patches, _node("gcp", instance, metadata=metadata))
    assert result.stop_failure == "delete_unconfirmed"
    saver.assert_not_awaited()
    assert not _deletes("gcp", fake)


# -- Round 8, VM identity (D3): every caller judges the same complete evidence ---------------------------


@pytest.mark.asyncio
async def test_a_renamed_gce_row_is_never_proven_released_while_its_vm_runs():
    """Round 8 item 1: the row's name no longer finds the VM, but a VM with the recorded immutable ID still
    runs in the recorded project and zone. Not found by name is never proof: nothing is recorded gone."""
    provider, fake, instance, patches = _gce_cloud()
    node = _node("gcp", instance)
    node.gce_instance_name = "bioaf-worknode-renamed"
    result, saver, claim = await _release(provider, patches, node)
    assert result.stop_failure == work_node_stop.STOP_STATE_UNKNOWN
    assert not any("gone" in s for s in claim.stored) and not saver.await_args_list and not _deletes("gcp", fake)


def _ec2_deployed_cloud(*, groups=("sg-1",), profile="bioaf-work-node", subnet="subnet-a"):
    provider, ec2, instance, patches = _ec2_cloud()
    inst = ec2.instances[instance["id"]]
    inst["SecurityGroups"] = [{"GroupId": g} for g in groups]
    inst["IamInstanceProfile"] = {"Arn": f"arn:aws:iam::111122223333:instance-profile/{profile}"}
    inst["SubnetId"] = subnet
    inst["Tags"].append({"Key": "bioaf:installation", "Value": "111122223333-us-west-1"})
    journal = {
        "version": 2,
        "target": {
            "provider": "ec2",
            "location": "111122223333",
            "region": "us-west-1",
            "network": "vpc-1",
            "placements": [
                {"zone": "us-west-1a", "subnet_id": "subnet-a"},
                {"zone": "us-west-1c", "subnet_id": "subnet-b"},
            ],
            "deployment": {"security_group_ids": "sg-1", "instance_profile": "bioaf-work-node"},
        },
        "requests": [{"key": "subnet-a", "state": "created", "zone": "us-west-1a", "subnet": "subnet-a"}],
    }
    return provider, ec2, instance, patches, {"launch_journal": journal}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "drift",
    [
        {"groups": ("sg-other",)},
        {"groups": ()},
        {"profile": "someone-elses-profile"},
        {"subnet": "subnet-b"},  # another candidate zone's subnet: not where the request was sent
    ],
    ids=["security_group", "no_security_group", "instance_profile", "subnet"],
)
async def test_an_ec2_vm_with_other_deployment_evidence_is_never_saved_or_deleted(drift):
    """Round 8 item 5: the exact requested placement and the deployment snapshot are part of identity."""
    provider, fake, instance, patches, metadata = _ec2_deployed_cloud(**drift)
    node = _node("aws", instance, metadata=metadata)
    node.gce_project_id = None
    result, saver, claim = await _release(provider, patches, node)
    assert result.stop_failure == work_node_stop.STOP_STATE_UNKNOWN
    assert not saver.await_args_list and not _deletes("aws", fake) and not any("gone" in s for s in claim.stored)


@pytest.mark.asyncio
async def test_an_ec2_vm_with_its_exact_deployment_evidence_is_released():
    """The positive control for the cases above: the same flow saves and deletes the verified VM."""
    provider, fake, instance, patches, metadata = _ec2_deployed_cloud()
    node = _node("aws", instance, metadata=metadata)
    node.gce_project_id = None
    result, saver, _ = await _release(provider, patches, node)
    assert saver.await_args_list and _deletes("aws", fake)


# -- Round 8, release evidence (D6): one validated proof for every reader -------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize(
    "gone",
    [
        {"state": None},
        {"state": "running"},
        {"state": "simulated"},
        {"state": "terminated"},  # no identity evidence recorded with it
        {"state": "absent"},  # no proof of absence recorded with it
    ],
    ids=["no_state", "running", "simulated", "terminated_unverified", "absent_unproven"],
)
async def test_an_invalid_recorded_release_is_never_trusted_by_a_stop(cloud, gone):
    """Round 8 item 2: a recorded `gone` naming the VM is trusted only when it is valid terminal evidence for
    the recorded deployment; otherwise the provider is asked and the running VM is saved first."""
    provider, fake, instance, patches = CLOUDS[cloud]()
    record = {"vm": instance["id"], "at": datetime.now(timezone.utc).isoformat(), **gone}
    result, saver, claim = await _release(
        provider, patches, _node(cloud, instance, metadata={"stop": {"gone": record}})
    )
    saver.assert_awaited_once()  # observed running, saved again before anything is released
    assert _deletes(cloud, fake)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
async def test_a_valid_recorded_release_finishes_the_stop_without_asking_the_provider(cloud):
    """The positive control: the proof exactly as a Stop records it."""
    from app.platform.work_node_inventory import InstanceObservation, binding_of, release_proof

    provider, fake, instance, patches = CLOUDS[cloud]()
    node = _node(cloud, instance)
    proof = release_proof(
        binding_of(node), InstanceObservation(state="terminated", identity_matches=True), at="2026-12-23T00:00:00+00:00"
    )
    node.provider_metadata = {"stop": {"gone": proof, "evidence_gap": "vm_removed_before_save"}}
    calls = len(fake.calls)
    result, saver, _ = await _release(provider, patches, node)
    assert result.stop_failure is None and result.evidence_gap == "vm_removed_before_save"
    saver.assert_not_awaited()
    assert len(fake.calls) == calls  # no provider call at all


@pytest.mark.asyncio
async def test_a_baseline_simulated_node_is_released_in_local_mode():
    """Round 8 item 15: a simulated node recorded before launches marked their target is still recognized
    (only the local adapter names a node `bioaf-worknode-local-...`); a real VM's row never is."""
    provider, fake, instance, patches = _gce_cloud()
    local = build_mode_adapter(GCEWorkNodeProvider, mode=ComputeMode.LOCAL)
    legacy = _node(
        "gcp", {"name": "bioaf-worknode-local-ab12cd34", "zone": "us-central1-a", "id": "bioaf-worknode-local-ab12cd34"}
    )
    result, _, claim = await _release(local, patches, legacy)
    assert result.stop_failure is None and claim.stored[-1]["gone"]["state"] == "simulated"
    real = _node("gcp", instance)  # a real VM's row with no journal: never simulated
    result, _, claim = await _release(local, patches, real)
    assert result.stop_failure == work_node_stop.STOP_STATE_UNKNOWN and not claim.stored


@pytest.mark.asyncio
async def test_an_ec2_refusal_after_sdk_retries_is_never_taken_as_nothing_deleted():
    """Round 9 item 11: a 400 answer after the SDK retried may follow an attempt that terminated the VM; it
    stays outstanding, so the next Stop never saves or deletes again (the RunInstances rule)."""
    provider, fake, instance, patches = _ec2_cloud()
    exc = client_error("IncorrectInstanceState", 400)
    exc.response["ResponseMetadata"]["RetryAttempts"] = 1
    fake.terminate_error = exc
    result, saver, claim = await _release(provider, patches, _node("aws", instance))
    assert result.stop_failure == "delete_unconfirmed"
    assert claim.stored[-1]["delete"] == "sent"  # never "refused"
    node = _node("aws", instance, metadata={"stop": claim.stored[-1]})
    result, saver, _ = await _release(provider, patches, node)
    saver.assert_not_awaited()
    assert len(_deletes("aws", fake)) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("drift", ["vm", "launch_attempt_id"])
async def test_a_release_proof_contradicting_the_row_is_never_trusted(drift):
    """Round 9 item 10: a recorded proof naming another `vm`, or recorded for another launch attempt, is not
    this VM's release: the provider is asked again and the running VM is saved first."""
    from app.platform.work_node_inventory import InstanceObservation, binding_of, release_proof

    provider, fake, instance, patches = _ec2_cloud()
    node = _node("aws", instance)
    proof = release_proof(binding_of(node), InstanceObservation(state="terminated", identity_matches=True), at="t")
    assert proof is not None
    proof[drift] = "something-else"
    node.provider_metadata = {"stop": {"gone": proof}}
    result, saver, _ = await _release(provider, patches, node)
    saver.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_missing_save_obligation_is_recorded_in_the_same_write_as_the_release_proof():
    """Round 9 item 10: a VM removed before a proven save: the proof and the evidence gap are one write, so a
    restart right after it still finishes the release with the missing-save warning."""
    provider, fake, instance, patches = _ec2_cloud()
    fake.instances[instance["id"]]["State"] = {"Name": "terminated"}
    result, saver, claim = await _release(provider, patches, _node("aws", instance))
    (write,) = [s for s in claim.stored if "gone" in s]
    assert write["gone"]["evidence_gap"] == "vm_removed_before_save"
    # A successor reading only that write (a crash right after it):
    restarted = _node("aws", instance, metadata={"stop": {"gone": write["gone"]}})
    again, saver, _ = await _release(provider, patches, restarted)
    assert again.stop_failure is None and again.evidence_gap == "vm_removed_before_save"
    saver.assert_not_awaited()


@pytest.mark.asyncio
async def test_launch_evidence_changed_during_a_save_stops_the_release_before_deletion(session, comp_bio_user):
    """Round 9 item 8: the journal's recorded instance changes while the save runs; every later Stop write is
    guarded by the complete binding, so nothing is deleted and no release is recorded."""
    from sqlalchemy import text

    from app.database import async_session_factory

    stop = {"attempt": {"id": "s1", "started_at": datetime.now(timezone.utc).isoformat()}}
    row, provider, ec2, patches = await _stored_ec2_node(session, comp_bio_user, stop=stop)
    await _store_reserved_journal(
        row.id,
        {
            "version": 2,
            "requests": [
                {"key": "subnet-a", "state": "created", "zone": "us-west-1a", "instance_id": row.provider_instance_id}
            ],
        },
    )

    async def save_while_rebound(**kwargs):
        async with async_session_factory() as db:
            await db.execute(
                text(
                    "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
                    "'{launch_journal,requests,0,instance_id}', '\"i-someone-else\"') WHERE id = :id"
                ),
                {"id": row.id},
            )
            await db.commit()
        return work_node_stop.SaveResult(True)

    with pytest.raises(work_node_stop.ClaimLost):
        await _db_release(row, provider, patches, saver=AsyncMock(side_effect=save_while_rebound))
    assert not _deletes("aws", ec2)
    stored = (await _fresh_row(row.id)).provider_metadata["stop"]
    assert "gone" not in stored and stored.get("delete") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize(
    "journal",
    [
        {"version": 99},
        "not a document",
        {"version": 2, "requests": [], "discovery": {"rounds": "many"}},
        {"version": 2, "requests": ["x"]},
    ],
    ids=["unsupported_version", "string", "malformed_count", "malformed_request"],
)
async def test_a_bound_vm_whose_journal_cannot_be_read_is_never_saved_or_deleted(cloud, journal):
    """Round 10 item 3: unreadable launch evidence is unresolved for every consumer: nothing is observed as
    evidence, saved or deleted."""
    provider, fake, instance, patches = CLOUDS[cloud]()
    result, saver, claim = await _release(
        provider, patches, _node(cloud, instance, metadata={"launch_journal": journal})
    )
    assert result.stop_failure == work_node_stop.STOP_STATE_UNKNOWN
    saver.assert_not_awaited()
    assert not _deletes(cloud, fake) and not any("gone" in s for s in claim.stored)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "UPDATE compute_sessions SET launch_attempt_id = 'another-attempt' WHERE id = :id",
        "UPDATE compute_sessions SET sync_route = 'private-v1' WHERE id = :id",
        "UPDATE compute_sessions SET gce_zone = 'us-west-1c' WHERE id = :id",
    ],
    ids=["launch_attempt", "route", "zone"],
)
async def test_any_binding_fact_changed_during_a_save_stops_the_release_before_deletion(session, comp_bio_user, change):
    """Round 10 item 2: each protected fact, changed independently while the save runs, stops every later Stop
    write: nothing deleted, no release recorded for the old binding."""
    from sqlalchemy import text

    from app.database import async_session_factory

    stop = {"attempt": {"id": "s1", "started_at": datetime.now(timezone.utc).isoformat()}}
    row, provider, ec2, patches = await _stored_ec2_node(session, comp_bio_user, stop=stop)

    async def save_while_changed(**kwargs):
        async with async_session_factory() as db:
            await db.execute(text(change), {"id": row.id})
            await db.commit()
        return work_node_stop.SaveResult(True)

    with pytest.raises(work_node_stop.ClaimLost):
        await _db_release(row, provider, patches, saver=AsyncMock(side_effect=save_while_changed))
    assert not _deletes("aws", ec2)
    assert "gone" not in (await _fresh_row(row.id)).provider_metadata["stop"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["", "insert"])
async def test_a_gce_operation_that_is_not_this_vms_delete_never_settles_its_deletion(kind):
    """Round 10 item 4: an operation with a missing or other type is no evidence about the deletion."""
    provider, fake, instance, patches = _gce_cloud()
    _, metadata = _outstanding_deletion("gcp", instance, operation="operation-own-delete")
    _gce_delete_operation(fake, instance, name="operation-own-delete", error="PERMISSION_DENIED")
    fake.operations[-1]["type"] = kind
    result, saver, _ = await _release(provider, patches, _node("gcp", instance, metadata=metadata))
    assert result.stop_failure == "delete_unconfirmed"
    saver.assert_not_awaited()
    assert not _deletes("gcp", fake)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "jsonb_set(provider_metadata, '{launch_journal,version}', '99')",
        "jsonb_set(provider_metadata, '{launch_journal,discovery}', '{\"rounds\": \"many\"}')",
    ],
    ids=["unsupported_version", "malformed_discovery"],
)
async def test_launch_evidence_made_unreadable_during_a_save_stops_the_release_before_deletion(
    session, comp_bio_user, change
):
    """Round 11 item 2: authoritative evidence is revalidated before every destructive effect: launch
    evidence that becomes unreadable while the save runs means no deletion and no release recorded."""
    from sqlalchemy import text

    from app.database import async_session_factory

    stop = {"attempt": {"id": "s1", "started_at": datetime.now(timezone.utc).isoformat()}}
    row, provider, ec2, patches = await _stored_ec2_node(session, comp_bio_user, stop=stop)
    await _store_reserved_journal(row.id, {"version": 2, "requests": []})

    async def save_while_corrupted(**kwargs):
        async with async_session_factory() as db:
            await db.execute(
                text(f"UPDATE compute_sessions SET provider_metadata = {change} WHERE id = :id"), {"id": row.id}
            )
            await db.commit()
        return work_node_stop.SaveResult(True)

    with pytest.raises(work_node_stop.ClaimLost):
        await _db_release(row, provider, patches, saver=AsyncMock(side_effect=save_while_corrupted))
    assert not _deletes("aws", ec2)
    assert "gone" not in (await _fresh_row(row.id)).provider_metadata["stop"]


@pytest.mark.asyncio
async def test_a_failed_delete_of_the_same_vm_name_in_another_project_never_settles_a_deletion():
    """Round 11 item 5: deletion evidence must target this project, zone and VM, not only the zone and name."""
    provider, fake, instance, patches = _gce_cloud()
    _, metadata = _outstanding_deletion("gcp", instance, operation="operation-own-delete")
    _gce_delete_operation(fake, instance, name="operation-own-delete", error="PERMISSION_DENIED")
    fake.operations[-1]["project"] = "another-project"
    result, saver, _ = await _release(provider, patches, _node("gcp", instance, metadata=metadata))
    assert result.stop_failure == "delete_unconfirmed"
    saver.assert_not_awaited()
    assert not _deletes("gcp", fake)


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["after_begin", "during_save", "after_release"])
@pytest.mark.parametrize("change", ["replacement_vm", "storage"])
async def test_a_binding_changed_after_the_stop_attempt_began_is_never_released(session, comp_bio_user, change, when):
    """Round 12 item 1: through stop_work_node with the real EC2 adapter: the bound instance (or the recorded
    storage) changes after the attempt began. The replacement is never saved to or terminated, nothing is
    recorded released, and the Stop ends stop_failed/state_unknown. Round 13 item 1: the same when the change
    lands while the save runs (never left `stopping`)."""
    from sqlalchemy import text

    from app.database import async_session_factory
    from app.services.work_node_service import WorkNodeService

    row, provider, ec2, patches = await _stored_ec2_node(session, comp_bio_user, stop={})
    for key, value in (("working_bucket_name", "bioaf-working"), ("storage_stack_uid", "g1")):
        await session.execute(
            text(
                "INSERT INTO platform_config (key, value) VALUES (:k, :v) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
            ),
            {"k": key, "v": value},
        )
    await session.execute(
        text("UPDATE compute_sessions SET status = 'running', provider_metadata = CAST(:md AS jsonb) WHERE id = :id"),
        {
            "md": json.dumps(
                {
                    "launch_journal": {
                        "version": 2,
                        "requests": [],
                        "target": {"storage": {"generation": "g1", "working_bucket": "bioaf-working"}},
                    }
                }
            ),
            "id": row.id,
        },
    )
    await session.commit()
    replacement = ec2._make(
        {
            "TagSpecifications": [
                {"ResourceType": "instance", "Tags": ec2.instances[row.provider_instance_id]["Tags"]}
            ],
            "InstanceType": "m5.xlarge",
        },
        "other-token",
        "subnet-a",
    )
    ec2.boot(replacement["InstanceId"], "34.0.0.10")
    sql = {
        "replacement_vm": "UPDATE compute_sessions SET provider_instance_id = :iid, gce_instance_name = :iid WHERE id = :id",
        "storage": "UPDATE compute_sessions SET provider_metadata = jsonb_set(provider_metadata, "
        '\'{launch_journal,target,storage}\', \'{"generation": "g1", "working_bucket": "elsewhere"}\') '
        "WHERE id = :id",
    }[change]
    real_claim = WorkNodeService._claim_stop

    async def apply_change():
        async with async_session_factory() as db:
            await db.execute(text(sql), {"iid": replacement["InstanceId"], "id": row.id})
            await db.commit()

    async def claim_then_change(db, n):
        # The attempt is begun by the claim's own write: "after_begin" is right after the claim.
        prior = await real_claim(db, n)
        if when == "after_begin":
            await apply_change()
        return prior

    async def save(*args, **kwargs):
        if when == "during_save":
            await apply_change()
        return work_node_stop.SaveResult(True)

    saver = AsyncMock(side_effect=save)
    real_release = work_node_stop.release

    async def release_then_change(*args, **kwargs):
        result = await real_release(*args, **kwargs)
        if when == "after_release":
            await apply_change()
        return result

    import contextlib

    with contextlib.ExitStack() as stack:
        for p in [
            *patches,
            patch("app.services.work_node_service.get_work_node_adapter", return_value=provider),
            patch.object(WorkNodeService, "_claim_stop", side_effect=claim_then_change),
            patch.object(work_node_stop, "release", side_effect=release_then_change),
            patch.object(work_node_stop, "save_with_recovery", saver),
            patch.object(work_node_stop, "revalidate_save", AsyncMock(return_value=None)),
            patch.object(work_node_stop, "DELETE_POLL_INTERVAL", 0),
        ]:
            stack.enter_context(p)
        async with async_session_factory() as db:
            await WorkNodeService.stop_work_node(db, row.id, comp_bio_user.id, org_id=comp_bio_user.organization_id)
    stored = await _fresh_row(row.id)
    # Whenever the change lands, the claim is still this Stop's: it records the recoverable failure, never
    # leaves the node `stopping` and never records it stopped on a binding it did not release.
    assert (stored.status, stored.stop_failure) == ("stop_failed", "state_unknown")
    assert stored.sync_private_key
    if when != "after_release":
        assert not _deletes("aws", ec2)
        assert when == "during_save" or not saver.await_args_list
        assert "gone" not in ((stored.provider_metadata or {}).get("stop") or {})


@pytest.mark.asyncio
async def test_a_legacy_journal_project_contradicting_the_row_is_never_observed_or_released():
    """Round 12 item 3: a version 1 journal recorded project A; the row says project B. Neither is guessed:
    nothing is observed as evidence, saved, deleted or recorded released."""
    provider, fake, instance, patches = _gce_cloud()
    legacy = {
        "requests": [{"key": instance["zone"], "zone": instance["zone"], "project": "project-a", "state": "created"}]
    }
    node = _node("gcp", instance, metadata={"launch_journal": legacy})
    node.gce_project_id = "proj"
    result, saver, claim = await _release(provider, patches, node)
    assert result.stop_failure == work_node_stop.STOP_STATE_UNKNOWN
    assert not saver.await_args_list and not _deletes("gcp", fake) and not any("gone" in s for s in claim.stored)


@pytest.mark.asyncio
@pytest.mark.parametrize("cloud", ["aws", "gcp"])
@pytest.mark.parametrize(
    "journal",
    [
        {
            "version": 2,
            "requests": [
                {"key": "a", "state": "refused", "reason": "capacity", "answered_at": "2026-12-24T00:00:00+00:00"}
            ],
        },
        {"version": 2, "requests": [], "target": {"image": {"id": 12345}}},
        {"version": 2, "requests": [{"key": "a", "state": "created", "location": 7}]},
        # Round 13 item 3: a present field of the wrong type is unreadable, never read as empty or absent.
        {"version": 2, "requests": {}},
        {"version": 2, "requests": "a"},
        {"version": 2, "requests": [], "target": {"provider": "gce", "storage": {"working_bucket": 7}}},
        {"version": 2, "requests": [], "target": {"provider": "gce", "storage": {"generation": ["g"]}}},
        {"version": 2, "requests": [], "target": {"provider": "gce", "image": {"id": ""}}},
        {"version": 2, "requests": [], "discovery": []},
        {"version": 2, "requests": [], "runner": "gone"},
    ],
    ids=[
        "only_refused_requests",
        "numeric_image_id",
        "numeric_request_location",
        "requests_document",
        "requests_text",
        "numeric_storage_bucket",
        "list_storage_generation",
        "empty_image_id",
        "discovery_list",
        "runner_text",
    ],
)
async def test_contradictory_or_malformed_request_evidence_never_permits_termination(cloud, journal):
    """Round 12 item 4: the versioned reader rejects inconsistent evidence centrally: no save, no deletion."""
    provider, fake, instance, patches = CLOUDS[cloud]()
    result, saver, claim = await _release(
        provider, patches, _node(cloud, instance, metadata={"launch_journal": journal})
    )
    assert result.stop_failure == work_node_stop.STOP_STATE_UNKNOWN
    assert not saver.await_args_list and not _deletes(cloud, fake) and not any("gone" in s for s in claim.stored)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "requests",
    [
        [
            {"key": "a", "zone": "us-central1-b", "state": "created", "location": "proj"},
            {"key": "b", "zone": "us-central1-c", "state": "requested", "location": "project-b"},
        ],
        [
            {"key": "a", "zone": "us-central1-b", "state": "created", "location": "proj"},
            {
                "key": "b",
                "zone": "us-central1-c",
                "state": "refused",
                "location": "project-b",
                "reason": "capacity",
                "answered_at": "2026-12-24T00:00:00+00:00",
            },
        ],
    ],
    ids=["outstanding_in_another_project", "refused_in_another_project"],
)
async def test_requests_recorded_in_two_projects_are_never_observed_or_released(requests):
    """Round 13 item 4: one launch is sent in one project. A created request in A and another request in B
    is contradictory project evidence, even though the row's project matches one of them: nothing is
    observed as evidence, saved, deleted or recorded released."""
    provider, fake, instance, patches = _gce_cloud()
    node = _node("gcp", instance, metadata={"launch_journal": {"version": 2, "requests": requests}})
    result, saver, claim = await _release(provider, patches, node)
    assert result.stop_failure == work_node_stop.STOP_STATE_UNKNOWN
    assert not saver.await_args_list and not _deletes("gcp", fake) and not any("gone" in s for s in claim.stored)


@pytest.mark.asyncio
async def test_a_binding_without_a_recorded_project_is_never_read_or_deleted_in_the_configured_one():
    """Round 13 item 4: no project on the row and none recorded by the launch: the configured project is
    never taken as the VM's. Nothing is read from it, saved, deleted or recorded released."""
    provider, fake, instance, patches = _gce_cloud()
    node = _node("gcp", instance, metadata={"launch_journal": {"version": 2, "requests": []}})
    node.gce_project_id = None
    result, saver, claim = await _release(provider, patches, node)
    assert result.stop_failure == work_node_stop.STOP_STATE_UNKNOWN
    assert not [c for c in fake.calls if c[0] in ("get", "delete", "list")]
    assert not saver.await_args_list and not any("gone" in s for s in claim.stored)


def test_every_gce_binding_action_uses_only_the_recorded_project():
    """Round 13 item 4: no Work Node binding read or action in the GCE adapter falls back to the configured
    project."""
    import inspect

    from app.adapters.work_nodes import gce

    source = inspect.getsource(gce)
    assert 'binding.get("location") or (self._gcp_config' not in source


@pytest.mark.asyncio
@pytest.mark.parametrize("interference", ["successor_claim", "replacement_vm"])
async def test_a_stop_works_only_from_the_claim_and_binding_its_own_claim_write_won(
    session, comp_bio_user, interference
):
    """Round 14 item 1: right after this Stop's claim commits, another worker takes the claim over (or the VM is
    replaced). The Stop never adopts the successor's claim or the replacement binding: nothing is saved to or
    terminated, and only the successor may record an outcome."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.database import async_session_factory
    from app.exceptions import ConflictError
    from app.services.work_node_service import WorkNodeService

    row, provider, ec2, patches = await _stored_ec2_node(session, comp_bio_user, stop={})
    await session.execute(
        text("UPDATE compute_sessions SET status = 'running', stop_claimed_at = NULL WHERE id = :id"), {"id": row.id}
    )
    await session.commit()
    replacement = ec2._make(
        {
            "TagSpecifications": [
                {"ResourceType": "instance", "Tags": ec2.instances[row.provider_instance_id]["Tags"]}
            ],
            "InstanceType": "m5.xlarge",
        },
        "other-token",
        "subnet-a",
    )
    ec2.boot(replacement["InstanceId"], "34.0.0.10")
    sql = {
        "successor_claim": "UPDATE compute_sessions SET stop_claimed_at = now() + interval '1 second' WHERE id = :id",
        "replacement_vm": "UPDATE compute_sessions SET provider_instance_id = :iid, gce_instance_name = :iid WHERE id = :id",
    }[interference]
    real_commit = AsyncSession.commit
    done: list = []

    async def commit(self):
        await real_commit(self)
        if done:
            return
        async with async_session_factory() as db:
            claimed = (
                await db.execute(
                    text("SELECT status, stop_claimed_at FROM compute_sessions WHERE id = :id"), {"id": row.id}
                )
            ).first()
            if claimed.status == "stopping" and claimed.stop_claimed_at is not None:
                done.append(True)
                await db.execute(text(sql), {"iid": replacement["InstanceId"], "id": row.id})
                await db.commit()

    saver = AsyncMock(return_value=work_node_stop.SaveResult(True))
    import contextlib

    with contextlib.ExitStack() as stack:
        for p in [
            *patches,
            patch("app.services.work_node_service.get_work_node_adapter", return_value=provider),
            patch.object(work_node_stop, "save_with_recovery", saver),
            patch.object(work_node_stop, "revalidate_save", AsyncMock(return_value=None)),
            patch.object(work_node_stop, "DELETE_POLL_INTERVAL", 0),
            patch.object(AsyncSession, "commit", commit),
        ]:
            stack.enter_context(p)
        async with async_session_factory() as db:
            if interference == "successor_claim":
                with pytest.raises(ConflictError):
                    await WorkNodeService.stop_work_node(
                        db, row.id, comp_bio_user.id, org_id=comp_bio_user.organization_id
                    )
            else:
                await WorkNodeService.stop_work_node(db, row.id, comp_bio_user.id, org_id=comp_bio_user.organization_id)
    stored = await _fresh_row(row.id)
    assert done
    assert not _deletes("aws", ec2) and not saver.await_args_list
    assert stored.sync_private_key
    if interference == "successor_claim":
        assert stored.status == "stopping"  # the successor's to finish
    else:
        assert (stored.status, stored.stop_failure) == ("stop_failed", "state_unknown")


@pytest.mark.asyncio
async def test_a_version_1_ec2_launch_is_read_and_terminated_in_the_region_its_request_recorded():
    """Round 14 item 5: a version 1 EC2 journal recorded the Region on its request (no target). The Stop reads
    and terminates there, never in the Region configured now."""
    provider, fake, instance, patches = _ec2_cloud()
    provider._aws_config = {**provider._aws_config, "aws_region": "us-west-1"}
    regions: list = []

    def client(service, region=None):
        regions.append(region)
        return fake

    legacy = {
        "runner": {"process": "gone"},
        "requests": [{"key": "attempt-1-0", "client_token": "attempt-1-0", "region": "us-east-2", "state": "created"}],
    }
    node = _node("aws", instance, metadata={"launch_journal": legacy})
    node.gce_project_id = None
    with patch.object(provider, "_client", side_effect=client):
        result, _, _ = await _release(provider, [], node)
    assert regions and set(regions) == {"us-east-2"}
    assert result.stop_failure is None


@pytest.mark.asyncio
async def test_a_gce_vm_whose_project_only_its_launch_recorded_is_released_and_its_deletion_settles():
    """Round 14 item 5: no project on the row, the launch's target records it. Absence verification and
    deletion settlement use the recorded project: the release completes, and a repeated Stop finds it settled
    (never delete_unconfirmed for want of the row's project)."""
    provider, fake, instance, patches = _gce_cloud()
    target = {"provider": "gce", "location": "proj", "region": "us-central1"}
    node = _node("gcp", instance, metadata={"launch_journal": {"version": 2, "requests": [], "target": target}})
    node.gce_project_id = None
    result, _, claim = await _release(provider, patches, node)
    assert result.stop_failure is None, result
    assert _deletes("gcp", fake)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "journal",
    [
        {
            "runner": {"process": "gone"},
            "requests": [{"key": "t", "client_token": "t", "region": "", "state": "created"}],
        },
        {
            "runner": {"process": "gone"},
            "requests": [
                {"key": "t", "client_token": "t", "region": "us-east-2", "state": "created"},
                {"key": "u", "client_token": "u", "region": "us-west-1", "state": "refused"},
            ],
        },
    ],
    ids=["no_recorded_region", "two_regions"],
)
async def test_an_ec2_vm_without_one_recorded_region_is_never_read_or_terminated(journal):
    """Round 14 item 5 (parity with GCP's recorded project): no Region recorded, or requests naming two, and the
    configured Region is never assumed: nothing is read, saved or terminated."""
    provider, fake, instance, patches = _ec2_cloud()
    node = _node("aws", instance, metadata={"launch_journal": journal})
    node.gce_project_id = None
    node.gce_zone = None  # no Availability Zone recorded either, so no Region can be read from it
    result, saver, claim = await _release(provider, patches, node)
    assert result.stop_failure == work_node_stop.STOP_STATE_UNKNOWN
    assert not saver.await_args_list and not _deletes("aws", fake)
    assert not [c for c in fake.calls if c[0] == "describe_instances"]


@pytest.mark.parametrize(
    ("zone", "region"),
    [
        ("us-west-1a", "us-west-1"),
        ("us-gov-west-1a", "us-gov-west-1"),
        ("us-west-2-lax-1a", "us-west-2"),
        ("us-east-1-wl1-bos-wlz-1", "us-east-1"),
        ("", ""),
        ("not-a-zone", ""),
    ],
)
def test_an_ec2_vms_region_comes_only_from_recorded_evidence(zone, region):
    from app.adapters.work_nodes.ec2 import bound_region

    assert bound_region({"zone": zone}) == region
    assert bound_region({"zone": zone, "region": "eu-west-1"}) == "eu-west-1"
